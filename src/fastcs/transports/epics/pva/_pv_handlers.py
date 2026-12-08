from typing import Any

import numpy as np
from p4p import Value
from p4p.nt import NTEnum, NTNDArray, NTScalar, NTTable
from p4p.nt.enum import ntenum
from p4p.nt.ndarray import ntndarray
from p4p.server import ServerOperation
from p4p.server.asyncio import SharedPV

from fastcs.attributes import Attribute, AttrR, AttrRW, AttrW
from fastcs.datatypes import DType, is_array_datatype
from fastcs.methods import CommandCallback
from fastcs.tracer import Tracer

from .types import (
    P4PAlarmState,
    Severity,
    Status,
    cast_from_p4p_value,
    cast_to_p4p_value,
    make_p4p_type,
    p4p_alarm_states,
    p4p_timestamp_now,
)

tracer = Tracer()


class WritePvHandler:
    def __init__(self, attr_w: AttrW | AttrRW):
        self._attr_w = attr_w
        self._in_alarm = False

    async def put(self, pv: SharedPV, op: ServerOperation):
        value = op.value()
        structured_dtype = self._attr_w.meta.get("structured_dtype")
        if structured_dtype is not None:
            assert isinstance(value, list)
            raw_value = np.array(
                [tuple(labelled_row.values()) for labelled_row in value],
                dtype=structured_dtype,
            )
        elif isinstance(value, Value):
            raw_value = value.todict()["value"]
        else:
            # Unfortunately these types don't have a `todict`,
            # while our `buildType` fields don't have a `.raw`.
            assert isinstance(value, ntenum | ntndarray)
            raw_value = value.raw.value  # type:ignore

        cast_value = cast_from_p4p_value(self._attr_w, raw_value)

        tracer.log_event("PV put", topic=self._attr_w, pv=pv, value=cast_value)

        # The value is not posted here: ``set`` publishes the setpoint, and the
        # setpoint callback posts it with the alarm cleared. See ADR 0020.
        try:
            await self._attr_w.set(cast_value)
        except Exception as e:
            error_msg = f"Exception raised during put operation: {e!r}"
            op.done(error=error_msg)
            alarm_states = p4p_alarm_states(Severity.MAJOR, Status.RECORD, error_msg)
            # Raise alarm on failed put, showing the value that was put, as a CA
            # record does
            _post_with_alarm_states(pv, self._attr_w.dtype, raw_value, alarm_states)
            self._in_alarm = True

        else:
            if self._in_alarm:
                # An unchanged setpoint is not published again, so clear the alarm
                # from the failed put here. The setpoint callback clears it when the
                # setpoint changes instead, including from another transport
                _post_setpoint(pv, self._attr_w, self._attr_w.setpoint)
                self._in_alarm = False
            op.done()


class CommandPvHandler:
    def __init__(self, command: CommandCallback):
        self._command = command
        self._task_in_progress = False

    async def _run_command(self) -> P4PAlarmState:
        self._task_in_progress = True

        try:
            await self._command()
        except Exception as e:
            error_msg = f"Exception raised during command put: {e!r}"
            alarm_states = p4p_alarm_states(Severity.MAJOR, Status.RECORD, error_msg)
        else:
            alarm_states = p4p_alarm_states()

        self._task_in_progress = False
        return alarm_states

    async def put(self, pv: SharedPV, op: ServerOperation):
        value = op.value()
        raw_value = value["value"]

        if raw_value is True:
            if self._task_in_progress:
                raise RuntimeError(
                    "Received request to run command but it is already in progress. "
                    "Maybe the command should spawn an asyncio task?"
                )

            # Check if record block request recieved
            match op.pvRequest().todict():
                case {"record": {"_options": {"block": "true"}}}:
                    blocking = True
                case _:
                    blocking = False

            # Flip to true once command task starts
            pv.post(
                {
                    "value": True,
                    **p4p_timestamp_now(),
                    **p4p_alarm_states().model_dump(),
                }
            )
            if not blocking:
                op.done()
            alarm_states = await self._run_command()
            pv.post(
                {"value": False, **p4p_timestamp_now(), **alarm_states.model_dump()}
            )
            if blocking:
                # Check if we are in alarm
                if msg := alarm_states.model_dump()["alarm"]["message"]:
                    op.done(error=msg)
                else:
                    op.done()
        else:
            raise RuntimeError("Commands should only take the value `True`.")


def _make_shared_pv_arguments(attribute: Attribute) -> dict[str, object]:
    type_ = make_p4p_type(attribute)
    if isinstance(type_, (NTEnum | NTNDArray | NTTable)):
        return {"nt": type_}
    else:

        def _wrap(value: dict):
            return Value(type_, value)

        return {"wrap": _wrap}


def make_shared_read_pv(attribute: AttrR) -> SharedPV:
    shared_pv = SharedPV(
        initial=cast_to_p4p_value(attribute, attribute.readback),
        **_make_shared_pv_arguments(attribute),
    )

    async def set_readback(value):
        tracer.log_event("PV set readback", topic=attribute, value=value)
        shared_pv.post(cast_to_p4p_value(attribute, value))

    attribute.add_readback_callback(set_readback)

    return shared_pv


def make_shared_write_pv(attribute: AttrW) -> SharedPV:
    shared_pv = SharedPV(
        handler=WritePvHandler(attribute),
        initial=cast_to_p4p_value(attribute, attribute.setpoint),
        **_make_shared_pv_arguments(attribute),
    )

    async def set_setpoint(value):
        tracer.log_event("PV set setpoint", topic=attribute, value=value)
        _post_setpoint(shared_pv, attribute, value)

    # Mirror the attribute's setpoint whenever it changes, however it changed - a
    # put on this PV, a put on another transport, or the device reporting its own
    # setpoint. See ADR 0020.
    attribute.add_setpoint_callback(set_setpoint)

    return shared_pv


def make_command_pv(command: CommandCallback) -> SharedPV:
    type_ = NTScalar.buildType("?", display=True, control=True)

    initial = Value(type_, {"value": False, **p4p_alarm_states().model_dump()})

    def _wrap(value: dict):
        return Value(type_, value)

    shared_pv = SharedPV(
        initial=initial,
        handler=CommandPvHandler(command),
        wrap=_wrap,
    )

    return shared_pv


def _post_setpoint(pv: SharedPV, attribute: AttrW, value: Any) -> None:
    p4p_value = cast_to_p4p_value(attribute, value)
    if isinstance(p4p_value, Value):
        pv.post(p4p_value)
    else:
        # Enum and array values carry no alarm fields, so clear any alarm left by a
        # failed put explicitly
        _post_with_alarm_states(pv, attribute.dtype, p4p_value, p4p_alarm_states())


def _post_with_alarm_states(
    pv: SharedPV, dtype: type[DType], value: Any, alarm_states: P4PAlarmState
):
    sub_states = alarm_states.model_dump()["alarm"]
    if is_array_datatype(dtype):
        # NTTable and NTNDArray don't accept 'status'
        sub_states.pop("status", None)
        pv.post(value=value, **sub_states)
    else:
        pv.post({"value": value, **alarm_states.model_dump()})
