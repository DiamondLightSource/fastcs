import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping
from enum import IntEnum
from typing import Any, TypeVar

import numpy as np
from softioc import alarm, builder, softioc
from softioc.asyncio_dispatcher import AsyncioDispatcher
from softioc.pythonSoftIoc import RecordWrapper

from fastcs.attributes import Attribute, AttrR, AttrRW, AttrW
from fastcs.controllers import ControllerAPI
from fastcs.datatypes import DEFAULT_ARRAY_SHAPE, DType_T, is_table
from fastcs.logging import logger
from fastcs.methods import Command
from fastcs.tracer import Tracer
from fastcs.transports.epics.ca.util import (
    _make_in_record,
    _make_out_record,
    cast_from_epics_type,
    cast_to_epics_type,
)
from fastcs.transports.epics.options import CommandAlias, EnumMapping
from fastcs.transports.epics.util import EPICS_MAX_NAME_LENGTH, pv_prefix_from_path
from fastcs.util import snake_to_pascal

tracer = Tracer()
EnumT = TypeVar("EnumT", bound=IntEnum)
RBV_SUFFIX = "_RBV"
Alias = str | list[str] | EnumMapping | CommandAlias
# Callbacks to trigger commands from an enum label, keyed by command alias PV name
CommandTriggers = list[Callable[[str], Awaitable[None]]]
CommandAliases = dict[str, CommandTriggers]


class EpicsCAIOC:
    """A softioc which handles one or more controllers."""

    def __init__(
        self,
        controller_apis: list[ControllerAPI],
        aliases: Mapping[str, Alias],
    ):
        # This creates a mapping of alias PV -> list of aliases
        # A str, list[str], or EnumMapping alias should not share an alias PV,
        # but a CommandAlias may
        alias_groups: defaultdict[str, list[Alias]] = defaultdict(list)
        for value in aliases.values():
            if isinstance(value, list):
                for listed_alias in value:
                    alias_groups[listed_alias].append(listed_alias)
            else:
                alias_groups[value if isinstance(value, str) else value.pv].append(
                    value
                )

        # Only allow duplicates of CommandAlias
        if duplicate_aliases := [
            alias
            for alias, group in alias_groups.items()
            if len(group) > 1 and not _is_shared_command_alias(group)
        ]:
            raise RuntimeError(
                "Failed to create EPICS CA IOC, as duplicate aliases were provided:"
                f" {duplicate_aliases}"
            )

        # Collect command aliases as we loop
        command_aliases: CommandAliases = {}
        self._controller_apis = controller_apis
        for controller_api in controller_apis:
            _create_and_link_attribute_pvs(controller_api, aliases)
            _create_and_link_command_pvs(controller_api, aliases, command_aliases)

    def run(
        self,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        dispatcher = AsyncioDispatcher(loop)  # Needs running loop
        builder.LoadDatabase()
        softioc.iocInit(dispatcher, enable_pva=False)


def _is_shared_command_alias(group: list[Alias]) -> bool:
    """Whether the aliases can share one PV, as command aliases with equal labels.

    Returns:
        True if every alias in the group is a CommandAlias and they all have the
        same trigger labels in the same order, as the shared enum PV has one set
        of labels. False if any alias is a str or EnumMapping, or the labels or
        their order differ.

    """
    # Create a set of CommandAlias trigger labels
    labels = {
        tuple(alias.triggers) if isinstance(alias, CommandAlias) else None
        for alias in group
    }
    # Only return true if all shared command aliases agree on label ordering,
    # as each label's index on the shared PV must be the same for every command
    return None not in labels and len(labels) == 1


def _create_and_link_attribute_pvs(
    root_controller_api: ControllerAPI, aliases: Mapping[str, Alias]
) -> None:
    for controller_api in root_controller_api.walk_api():
        pv_prefix = pv_prefix_from_path(controller_api.path)

        for attr_name, attribute in controller_api.attributes.items():
            if is_table(attribute.meta):
                logger.warning(
                    "Table attributes are not supported in EPICS CA transport",
                    attribute=attribute,
                )
                continue

            if (
                issubclass(attribute.dtype, np.ndarray)
                and len(attribute.meta.get("shape", DEFAULT_ARRAY_SHAPE)) != 1
            ):
                logger.warning(
                    "Only 1D array attributes are supported in EPICS CA transport",
                    attribute=attribute,
                )
                continue

            pv_name = snake_to_pascal(attr_name)
            if not _validate_pv_length(attr_name, f"{pv_prefix}:{pv_name}"):
                attribute.enabled = False
                continue

            alias = aliases.get(f"{pv_prefix}:{pv_name}", None)
            match attribute:
                case AttrRW():
                    rbv_pv = f"{pv_prefix}:{pv_name}{RBV_SUFFIX}"
                    if not _validate_pv_length(attr_name, rbv_pv):
                        attribute.enabled = False
                    else:
                        alias_rbv = aliases.get(rbv_pv, None)
                        _create_and_link_read_pv(
                            pv_prefix,
                            f"{pv_name}{RBV_SUFFIX}",
                            alias_rbv,
                            attribute,
                        )
                        _create_and_link_write_pv(
                            pv_prefix,
                            pv_name,
                            alias,
                            attribute,
                        )
                case AttrR():
                    _create_and_link_read_pv(
                        pv_prefix,
                        pv_name,
                        alias,
                        attribute,
                    )
                case AttrW():
                    _create_and_link_write_pv(
                        pv_prefix,
                        pv_name,
                        alias,
                        attribute,
                    )


def _create_and_link_read_pv(
    pv_prefix: str,
    pv_name: str,
    alias: Alias | None,
    attribute: AttrR[DType_T],
) -> None:
    pv = f"{pv_prefix}:{pv_name}"

    async def async_record_set(value: DType_T):
        tracer.log_event(
            "PV set from attribute", topic=attribute, pv=pv, value=repr(value)
        )

        record.set(cast_to_epics_type(attribute, value))

    record = _make_in_record(pv, attribute)

    if isinstance(alias, str):
        _add_alias(record, alias)
    elif isinstance(alias, list):
        for listed_alias in alias:
            _add_alias(record, listed_alias)
    elif isinstance(alias, EnumMapping):
        enum_attr = _get_read_enum_attr_from_type(alias)
        _add_read_enum_alias(alias, attribute, enum_attr)
    elif isinstance(alias, CommandAlias):
        _warn_command_alias_on_attribute(alias, attribute)

    attribute.add_readback_callback(async_record_set)


def _sync_setpoint(pv: str, attribute: AttrW[DType_T], record: RecordWrapper) -> None:
    async def set_setpoint_without_process(value: DType_T):
        tracer.log_event(
            "PV setpoint set from attribute", topic=attribute, pv=pv, value=repr(value)
        )

        record.set(cast_to_epics_type(attribute, value), process=False)

    # Mirror the attribute's setpoint whenever it changes, however it changed -
    # a put on this PV, a put on another transport, or the device reporting its
    # own setpoint. See ADR 0020.
    attribute.add_setpoint_callback(set_setpoint_without_process)


def _create_and_link_write_pv(
    pv_prefix: str,
    pv_name: str,
    alias: Alias | None,
    attribute: AttrW[DType_T],
):
    pv = f"{pv_prefix}:{pv_name}"

    async def on_update(value):
        logger.info("PV put: {pv} = {value}", pv=pv, value=repr(value))
        cast_value = _cast_put(record, attribute, pv, value)
        if cast_value is None:
            return
        await _run_and_set_alarm(record, attribute.set(cast_value))

    record = _make_out_record(pv, attribute, on_update=on_update)

    if isinstance(alias, str):
        _add_alias(record, alias)
    elif isinstance(alias, list):
        for listed_alias in alias:
            _add_alias(record, listed_alias)
    elif isinstance(alias, EnumMapping):
        enum_attr = _get_write_enum_attr_from_type(alias)
        _add_write_enum_alias(alias, attribute, enum_attr)
    elif isinstance(alias, CommandAlias):
        _warn_command_alias_on_attribute(alias, attribute)

    _sync_setpoint(pv, attribute, record)


def _create_and_link_command_pvs(
    root_controller_api: ControllerAPI,
    aliases: Mapping[str, Alias],
    command_aliases: CommandAliases,
) -> None:
    for controller_api in root_controller_api.walk_api():
        pv_prefix = pv_prefix_from_path(controller_api.path)

        for attr_name, method in controller_api.command_methods.items():
            pv_name = snake_to_pascal(attr_name)
            alias = aliases.get(f"{pv_prefix}:{pv_name}", None)

            if not _validate_pv_length(attr_name, f"{pv_prefix}:{pv_name}"):
                method.enabled = False
            else:
                _create_and_link_command_pv(
                    pv_prefix,
                    pv_name,
                    alias,
                    method,
                    command_aliases,
                )


def _create_and_link_command_pv(
    pv_prefix: str,
    pv_name: str,
    alias: Alias | None,
    method: Command,
    command_aliases: CommandAliases,
) -> None:
    pv = f"{pv_prefix}:{pv_name}"

    async def wrapped_method(_: Any):
        tracer.log_event("Command PV put", topic=method, pv=pv)
        await _run_and_set_alarm(record, method.fn())

    record = builder.Action(
        f"{pv_prefix}:{pv_name}",
        on_update=wrapped_method,
        blocking=True,
        initial_value=0,
        ZNAM="Idle",
        ONAM="Active",
    )

    if isinstance(alias, str):
        _add_alias(record, alias)
    elif isinstance(alias, list):
        for listed_alias in alias:
            _add_alias(record, listed_alias)
    elif isinstance(alias, CommandAlias):
        _add_command_enum_alias(alias, method, command_aliases)
    elif isinstance(alias, EnumMapping):
        logger.warning(
            "Not creating enum alias PV {pv} for command {command}, use CommandAlias "
            "for command aliases",
            pv=alias.pv,
            command=pv,
        )


def _warn_command_alias_on_attribute(alias: CommandAlias, attribute: AttrR | AttrW):
    logger.warning(
        "Not creating command alias PV {pv} for attribute {attribute}, use EnumMapping "
        "for attribute aliases",
        pv=alias.pv,
        attribute=attribute,
    )


def _validate_pv_length(attribute_name: str, pv: str):
    if len(pv) > EPICS_MAX_NAME_LENGTH:
        logger.warning(
            f"Not creating PV '{pv}' for {attribute_name}, as full name would exceed"
            f" {EPICS_MAX_NAME_LENGTH} characters"
        )
        return False
    return True


def _add_alias(record: RecordWrapper, alias: str | None):
    if alias is not None:
        if len(alias) > EPICS_MAX_NAME_LENGTH:
            logger.warning(
                f"Not creating alias {alias}, as full name would exceed"
                f" {EPICS_MAX_NAME_LENGTH} characters"
            )
        else:
            record.add_alias(alias)


def _cast_put(
    record: RecordWrapper, attribute: Attribute[DType_T], pv: str, value
) -> DType_T | None:
    """Cast an EPICS put value, or log and raise a MAJOR_ALARM if it is invalid."""
    try:
        return cast_from_epics_type(attribute, value)
    except (IndexError, ValueError) as e:
        logger.warning(
            "Ignoring put {value} to {pv} as it is invalid for {dtype}: {error}",
            value=value,
            pv=pv,
            dtype=attribute.dtype,
            error=e,
        )
        _set_alarm(record, alarm.MAJOR_ALARM)
        return None


def _set_alarm(record: RecordWrapper, alarm_state: int):
    record.set(
        record.get(),
        process=False,
        severity=alarm_state,
        alarm=alarm_state,
    )


async def _run_and_set_alarm(record: RecordWrapper, coro: Awaitable):
    """Await `coro` and update `record`'s alarm state based on the outcome.

    On success, clears the alarm (NO_ALARM). On any exception, raises the
    record into MAJOR_ALARM. The exception itself is not re-raised or
    logged here, since `AttrW.set` already logs it; this function's only
    job is to reflect the outcome in the record's alarm status.
    """
    try:
        await coro
        _set_alarm(record, alarm.NO_ALARM)
    except Exception:
        _set_alarm(record, alarm.MAJOR_ALARM)


def _get_enum_from_alias(
    alias: EnumMapping | CommandAlias,
) -> type[IntEnum]:
    labels = alias.mapping if isinstance(alias, EnumMapping) else alias.triggers
    # Labels become the PV states by position, so clients can put/get label or index
    members = {name: i for i, name in enumerate(labels)}
    return IntEnum("enum", members)


def _get_read_enum_attr_from_type(alias: EnumMapping) -> AttrR[IntEnum]:
    enum = _get_enum_from_alias(alias)
    return AttrR(enum)


def _get_write_enum_attr_from_type(
    alias: EnumMapping | CommandAlias,
) -> AttrW[IntEnum]:
    enum = _get_enum_from_alias(alias)
    return AttrW(enum)


def _resolve_mapping(
    alias: EnumMapping, attribute: Attribute[DType_T]
) -> dict[str, DType_T] | None:
    """Convert the mapping values into values of the attribute's datatype.

    Logs a warning and returns None if the mapping is invalid for the datatype.
    """
    # Resolved once at creation, so datatype updates on aliased attributes are
    # not supported
    try:
        # validate casts loosely (e.g. bool("false") is True), this is accepted
        resolved = {
            name: attribute.validate(value) for name, value in alias.mapping.items()
        }
        names = _reverse_mapping(resolved)
    except (ValueError, TypeError) as e:
        logger.warning(
            "Not creating enum alias PV {pv}, as mapping is invalid for {dtype}: "
            "{error}",
            pv=alias.pv,
            dtype=attribute.dtype,
            error=e,
        )
        return None
    if len(names) != len(resolved):
        logger.warning(
            "Not creating enum alias PV {pv}, as mapping maps multiple names to the "
            "same value",
            pv=alias.pv,
            mapping=alias.mapping,
        )
        return None
    return resolved


def _reverse_mapping(resolved: dict[str, DType_T]) -> dict[DType_T, str]:
    return {value: name for name, value in resolved.items()}


def _add_command_enum_alias(
    alias: CommandAlias,
    method: Command,
    command_aliases: CommandAliases,
):
    if not _validate_pv_length(str(method), alias.pv):
        return

    async def trigger_command(name: str) -> None:
        # Check if this trigger maps to True
        if alias.triggers[name]:
            logger.info("Calling aliased command")
            await method.fn()

    # Commands sharing an alias PV are all triggered from one record
    if alias.pv not in command_aliases:
        # First time seeing this command alias, so make an entry
        # with value being an empty list
        command_aliases[alias.pv] = _make_command_alias_pv(alias)
    command_aliases[alias.pv].append(trigger_command)


def _make_command_alias_pv(alias: CommandAlias) -> CommandTriggers:
    """Create the alias PV, returning the list of triggers it calls on a put."""
    enum_attr = _get_write_enum_attr_from_type(alias)
    triggers: CommandTriggers = []

    async def trigger_commands(value) -> None:
        logger.info("PV put: {pv} = {value}", pv=alias.pv, value=repr(value))
        cast_value = _cast_put(record, enum_attr, alias.pv, value)
        if cast_value is None:
            return
        await enum_attr.set(cast_value)
        # At this point, `triggers` is populated with all shared CommandAlias's
        await _run_and_set_alarm(
            record, asyncio.gather(*(trigger(cast_value.name) for trigger in triggers))
        )

    record = _make_out_record(alias.pv, enum_attr, on_update=trigger_commands)
    _sync_setpoint(alias.pv, enum_attr, record)
    # Return empty list to be filled later
    return triggers


def _add_read_enum_alias(
    alias: EnumMapping, attribute: AttrR[DType_T], enum_attr: AttrR[EnumT]
):
    if not _validate_pv_length(attribute.name, alias.pv):
        return

    enum = enum_attr.dtype
    resolved = _resolve_mapping(alias, attribute)
    if resolved is None:
        return
    names = _reverse_mapping(resolved)

    async def convert_from_value(value) -> None:
        converted_value = names.get(value)

        if converted_value is not None:
            validated_value = enum[converted_value]
            tracer.log_event(
                "PV set from attribute", topic=attribute, pv=alias.pv, value=repr(value)
            )
            record.set(cast_to_epics_type(enum_attr, validated_value))
            logger.info(
                "Converting to enum value {enum_value} from fastcs value {value}",
                enum_value=validated_value,
                value=value,
            )
            await enum_attr.update(validated_value)
        else:
            logger.warning(
                "Ignoring enum update as fastcs value {value} has no "
                "corresponding value in enum mapping",
                value=value,
                mapping=alias.mapping,
            )

    record = _make_in_record(alias.pv, enum_attr)
    initial_name = names.get(attribute.readback)
    if initial_name is not None:
        record.set(cast_to_epics_type(enum_attr, enum[initial_name]))
    attribute.add_readback_callback(convert_from_value)


def _add_write_enum_alias(
    alias: EnumMapping,
    attribute: AttrW[DType_T],
    enum_attr: AttrW[EnumT],
):
    if not _validate_pv_length(attribute.name, alias.pv):
        return

    resolved = _resolve_mapping(alias, attribute)
    if resolved is None:
        return
    names = _reverse_mapping(resolved)

    async def convert_to_value(value) -> None:
        logger.info("PV put: {pv} = {value}", pv=alias.pv, value=repr(value))
        cast_value = _cast_put(record, enum_attr, alias.pv, value)
        if cast_value is None:
            return
        await enum_attr.set(cast_value)
        converted_value = resolved[cast_value.name]
        logger.info(
            "Converting enum value {enum_value} to fastcs value {converted_value}",
            enum_value=value,
            converted_value=converted_value,
        )
        await _run_and_set_alarm(record, attribute.set(converted_value))

    record = _make_out_record(alias.pv, enum_attr, on_update=convert_to_value)
    _sync_setpoint(alias.pv, enum_attr, record)

    async def update_enum_alias(value: DType_T) -> None:
        converted_value = names.get(value)

        if converted_value is not None:
            enum_value = enum_attr.dtype[converted_value]
            record.set(
                cast_to_epics_type(enum_attr, enum_value),
                process=False,
            )
        else:
            logger.warning(
                "Ignoring enum setpoint sync as fastcs value {value} has no "
                "corresponding value in enum mapping",
                value=value,
                mapping=alias.mapping,
            )

    initial_name = names.get(attribute.setpoint)
    if initial_name is not None:
        record.set(
            cast_to_epics_type(enum_attr, enum_attr.dtype[initial_name]),
            process=False,
        )
    # Mirror the attribute's setpoint, as the plain write PV does. See ADR 0020.
    attribute.add_setpoint_callback(update_enum_alias)
