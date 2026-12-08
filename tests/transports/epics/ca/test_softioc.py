import enum
import math
import re
from typing import Any

import numpy as np
import pytest
from pytest_mock import MockerFixture
from softioc import alarm, softioc
from tests.assertable_controller import (
    AssertableControllerAPI,
    MyTestController,
)
from tests.util import ColourEnum

from fastcs.attributes import AttrR, AttrRW, AttrW, Update
from fastcs.controllers import Controller, ControllerAPI
from fastcs.datatypes import (
    DEFAULT_PRECISION,
    Array1D,
    Limits,
    Meta,
    NumericLimits,
    Table,
)
from fastcs.exceptions import FastCSError
from fastcs.methods import Command
from fastcs.transports.epics.ca import EpicsCATransport
from fastcs.transports.epics.ca.ioc import (
    EpicsCAIOC,
    _add_alias,
    _add_command_enum_alias,
    _add_read_enum_alias,
    _add_write_enum_alias,
    _create_and_link_command_pv,
    _create_and_link_read_pv,
    _create_and_link_write_pv,
    _get_read_enum_attr_from_type,
    _get_write_enum_attr_from_type,
    _resolve_mapping,
)
from fastcs.transports.epics.ca.util import (
    _make_in_record,
    _make_out_record,
)
from fastcs.transports.epics.options import CommandAlias, EnumMapping
from fastcs.transports.epics.util import EPICS_MAX_NAME_LENGTH

DEVICE = "DEVICE"

SEVENTEEN_VALUES = [str(i) for i in range(1, 18)]


class OnOffStates(enum.IntEnum):
    DISABLED = 0
    ENABLED = 1


ALARM_FIELDS = {
    "HIHI": 100,
    "HHSV": "MAJOR",
    "LOLO": 0,
    "LLSV": "MAJOR",
    "HIGH": 90,
    "HSV": "MINOR",
    "LOW": 10,
    "LSV": "MINOR",
}
INT_ALARMS = NumericLimits(alarm=Limits(0, 100), warning=Limits(10, 90))
FLOAT_ALARMS = NumericLimits(alarm=Limits(0.0, 100.0), warning=Limits(10.0, 90.0))


class GapEnum(enum.IntEnum):
    LOW = 1
    HIGH = 5


class PlainEnum(enum.Enum):
    LOW = "low"
    HIGH = "high"


async def do_nothing(): ...


@pytest.mark.asyncio
async def test_create_and_link_read_pv(mocker: MockerFixture):
    make_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_in_record")
    record = make_record.return_value

    attribute = AttrR(int)
    attribute.add_readback_callback = mocker.MagicMock()

    _create_and_link_read_pv("PREFIX", "PV", None, attribute)

    make_record.assert_called_once_with("PREFIX:PV", attribute)

    # Extract the callback generated and set in the function and call it
    attribute.add_readback_callback.assert_called_once_with(mocker.ANY)
    record_set_callback = attribute.add_readback_callback.call_args[0][0]
    await record_set_callback(1)

    record.set.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_create_and_link_write_pv_adds_alias(mocker: MockerFixture):
    make_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    record = make_record.return_value
    record.add_alias = mocker.MagicMock()
    attribute = mocker.MagicMock()

    _create_and_link_write_pv("PREFIX", "PV", "alias", attribute)

    make_record.assert_called_once_with("PREFIX:PV", attribute, on_update=mocker.ANY)
    record.add_alias.assert_called_once_with("alias")


@pytest.mark.asyncio
async def test_create_and_link_read_pv_adds_alias(mocker: MockerFixture):
    make_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_in_record")
    record = make_record.return_value
    record.add_alias = mocker.MagicMock()
    attribute = mocker.MagicMock()

    _create_and_link_read_pv("PREFIX", "PV_RBV", "alias", attribute)

    make_record.assert_called_once_with("PREFIX:PV_RBV", attribute)
    record.add_alias.assert_called_once_with("alias")


@pytest.mark.asyncio
async def test_create_and_link_command_pv_adds_alias(mocker: MockerFixture):
    make_action = mocker.patch("fastcs.transports.epics.ca.ioc.builder.Action")
    record = make_action.return_value
    record.add_alias = mocker.MagicMock()
    command = mocker.MagicMock()

    _create_and_link_command_pv("PREFIX", "Command", "alias", command, {})

    make_action.assert_called_once_with(
        "PREFIX:Command",
        on_update=mocker.ANY,
        blocking=True,
        initial_value=0,
        ZNAM="Idle",
        ONAM="Active",
    )
    record.add_alias.assert_called_once_with("alias")


@pytest.mark.asyncio
async def test_add_alias_skips_alias_if_too_long(mocker: MockerFixture):
    alias_name = "alias"

    # mock EPICS_MAX_NAME_LENGTH such that length of alias is at this maximum
    mocker.patch(
        "fastcs.transports.epics.ca.ioc.EPICS_MAX_NAME_LENGTH",
        len(alias_name),
    )

    # lengthen alias name beyond maximum
    too_long_alias_name = f"long_{alias_name}"

    record = mocker.MagicMock()
    _add_alias(record, alias_name)
    record.add_alias.assert_called_once_with(alias_name)

    _add_alias(record, too_long_alias_name)

    with pytest.raises(AssertionError):
        # assert alias that is too long is not added
        record.add_alias.assert_called_once_with(too_long_alias_name)


@pytest.mark.parametrize("alias_type", ("read", "write", "command"))
@pytest.mark.asyncio
async def test_enum_alias_skips_pv_if_too_long(mocker: MockerFixture, alias_type: str):
    alias = EnumMapping(pv="alias", mapping={"One": 1})
    mocker.patch(
        "fastcs.transports.epics.ca.ioc.EPICS_MAX_NAME_LENGTH", len(alias.pv) - 1
    )
    make_in_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_in_record")
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")

    if alias_type == "read":
        _add_read_enum_alias(alias, AttrR(int), AttrR(OnOffStates))
    elif alias_type == "write":
        _add_write_enum_alias(alias, AttrW(int), AttrW(OnOffStates))
    else:
        command_alias = CommandAlias(pv=alias.pv, triggers={"One": True})
        _add_command_enum_alias(command_alias, Command(do_nothing), {})

    make_in_record.assert_not_called()
    make_out_record.assert_not_called()


@pytest.mark.parametrize(
    "datatype,mapping,expected",
    [
        (GapEnum, {"Off": 1, "On": 5}, {"Off": GapEnum.LOW, "On": GapEnum.HIGH}),
        (
            PlainEnum,
            {"Off": "low", "On": "high"},
            {"Off": PlainEnum.LOW, "On": PlainEnum.HIGH},
        ),
        (int, {"Off": 0, "On": 10}, {"Off": 0, "On": 10}),
    ],
)
def test_resolve_mapping_converts_to_attribute_datatype(datatype, mapping, expected):
    resolved = _resolve_mapping(EnumMapping(pv="A", mapping=mapping), AttrR(datatype))

    assert resolved is not None
    assert resolved == expected
    assert all(type(value) is type(expected[key]) for key, value in resolved.items())


@pytest.mark.parametrize("alias_type", ("read", "write"))
@pytest.mark.parametrize(
    "datatype,meta,mapping,message",
    [
        # 7 has no member in GapEnum
        (GapEnum, {}, {"On": 7}, "mapping is invalid"),
        # many-to-one mapping
        (int, {}, {"a": 1, "b": 1}, "multiple names to the same value"),
        (Array1D[np.int32], {"shape": (2,)}, {"a": [1, 2]}, "mapping is invalid"),
    ],
)
def test_enum_alias_skips_pv_if_mapping_invalid(
    mocker: MockerFixture, alias_type, datatype, meta, mapping, message, loguru_caplog
):
    make_in_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_in_record")
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    alias = EnumMapping(pv="A", mapping=mapping)

    if alias_type == "read":
        attribute = AttrR(datatype, **meta)
        _add_read_enum_alias(alias, attribute, _get_read_enum_attr_from_type(alias))
    else:
        attribute = AttrRW(datatype, **meta)
        _add_write_enum_alias(alias, attribute, _get_write_enum_attr_from_type(alias))

    make_in_record.assert_not_called()
    make_out_record.assert_not_called()
    assert message in loguru_caplog.text


@pytest.mark.asyncio
async def test_write_enum_alias_warns_on_unmapped_value(
    mocker: MockerFixture, loguru_caplog
):
    record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")()
    alias = EnumMapping(pv="A", mapping={"Off": 1, "On": 5})
    attribute = AttrRW(int)

    _add_write_enum_alias(alias, attribute, _get_write_enum_attr_from_type(alias))
    await attribute.update(3)

    record.set.assert_not_called()

    # Ignored as we only have 1 and 5 mapped
    assert "Ignoring enum setpoint sync" in loguru_caplog.text


@pytest.mark.asyncio
async def test_write_enum_alias_mirrors_setpoint_not_readback(mocker: MockerFixture):
    record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")()
    alias = EnumMapping(pv="A", mapping={"Off": 1, "On": 5})
    attribute = AttrRW(int)

    _add_write_enum_alias(alias, attribute, _get_write_enum_attr_from_type(alias))
    await attribute.update(1)  # the first readback establishes the setpoint
    record.set.reset_mock()

    await attribute.update(5)
    record.set.assert_not_called()

    await attribute.update(Update(5, setpoint=5))
    record.set.assert_called_once_with(1, process=False)


@pytest.mark.asyncio
async def test_read_enum_alias_warns_on_unmapped_value(
    mocker: MockerFixture, loguru_caplog
):
    record = mocker.patch("fastcs.transports.epics.ca.ioc._make_in_record")()
    alias = EnumMapping(pv="A", mapping={"Off": 1, "On": 5})
    attribute = AttrR(int, initial_value=1)

    _add_read_enum_alias(alias, attribute, _get_read_enum_attr_from_type(alias))
    record.set.reset_mock()
    await attribute.update(3)

    record.set.assert_not_called()
    assert "Ignoring enum update" in loguru_caplog.text


def test_read_enum_alias_skips_unmapped_initial_value(mocker: MockerFixture):
    record = mocker.patch("fastcs.transports.epics.ca.ioc._make_in_record")()
    alias = EnumMapping(pv="A", mapping={"Off": 1, "On": 5})
    attribute = AttrR(int, initial_value=3)

    _add_read_enum_alias(alias, attribute, _get_read_enum_attr_from_type(alias))

    record.set.assert_not_called()


def test_write_enum_alias_skips_unmapped_initial_value(mocker: MockerFixture):
    record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")()
    alias = EnumMapping(pv="A", mapping={"Off": 1, "On": 5})
    attribute = AttrRW(int, initial_value=3)

    _add_write_enum_alias(alias, attribute, _get_write_enum_attr_from_type(alias))

    record.set.assert_not_called()


@pytest.mark.parametrize(
    "create_pv,make_record,attribute",
    [
        (_create_and_link_read_pv, "_make_in_record", AttrR(int)),
        (_create_and_link_write_pv, "_make_out_record", AttrW(int)),
    ],
)
def test_command_alias_on_attribute_warns(
    mocker: MockerFixture, create_pv, make_record, attribute, loguru_caplog
):
    make_record = mocker.patch(f"fastcs.transports.epics.ca.ioc.{make_record}")
    alias = CommandAlias(pv="A", triggers={"Off": False, "On": True})

    create_pv("PREFIX", "PV", alias, attribute)

    # Only the attribute PV is created
    make_record.assert_called_once()
    assert make_record.call_args.args[0] == "PREFIX:PV"
    assert "use EnumMapping for attribute aliases" in loguru_caplog.text


def test_enum_mapping_on_command_warns(mocker: MockerFixture, loguru_caplog):
    mocker.patch("fastcs.transports.epics.ca.ioc.builder.Action")
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    alias = EnumMapping(pv="A", mapping={"Off": 0, "On": 1})

    _create_and_link_command_pv("PREFIX", "Command", alias, Command(do_nothing), {})

    make_out_record.assert_not_called()
    assert "use CommandAlias for command aliases" in loguru_caplog.text


@pytest.mark.asyncio
async def test_command_alias_sets_alarm_if_command_raises(mocker: MockerFixture):
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    set_alarm = mocker.patch("fastcs.transports.epics.ca.ioc._set_alarm")
    failing = mocker.AsyncMock()
    failing.fn = mocker.AsyncMock(side_effect=RuntimeError)
    succeeding = mocker.AsyncMock()
    succeeding.fn = mocker.AsyncMock()

    # Commands sharing an alias PV must share the dict that collects their triggers
    command_aliases = {}
    for command in (failing, succeeding):
        alias = CommandAlias(pv="A", triggers={"Off": False, "On": True})
        _add_command_enum_alias(alias, command, command_aliases)
    await make_out_record.call_args.kwargs["on_update"](1)

    # A failing command does not stop the others sharing the PV
    succeeding.fn.assert_awaited_once()
    set_alarm.assert_called_once_with(make_out_record.return_value, alarm.MAJOR_ALARM)


@pytest.mark.asyncio
async def test_ioc_raises_if_duplicate_aliases_provided(mocker: MockerFixture):
    aliases = {"A": "Alias", "B": "Alias"}
    with pytest.raises(
        RuntimeError, match=re.escape("duplicate aliases were provided: ['Alias']")
    ):
        EpicsCAIOC(mocker.MagicMock(), aliases)


@pytest.mark.parametrize(
    "aliases",
    [
        # Labels in a different order
        {
            "A": CommandAlias(pv="X", triggers={"Off": False, "On": True}),
            "B": CommandAlias(pv="X", triggers={"On": False, "Off": True}),
        },
        # CommandAlias mixed with EnumMapping
        {
            "A": CommandAlias(pv="X", triggers={"On": True}),
            "B": EnumMapping(pv="X", mapping={"On": 1}),
        },
        # EnumMappings cannot share a PV
        {
            "A": EnumMapping(pv="X", mapping={"On": 1}),
            "B": EnumMapping(pv="X", mapping={"On": 1}),
        },
    ],
)
def test_ioc_duplicate_alias_raises(aliases):
    with pytest.raises(RuntimeError, match="duplicate aliases were provided"):
        EpicsCAIOC([], aliases)


@pytest.mark.parametrize(
    "attribute,record_type,kwargs",
    (
        (
            AttrR(str),
            "longStringIn",
            {"length": 257, "DESC": None, "initial_value": ""},
        ),
        (
            AttrR(str, length=10),
            "longStringIn",
            {"length": 11, "DESC": None, "initial_value": ""},
        ),
        (
            AttrR(ColourEnum),
            "mbbIn",
            {
                "ZRST": "RED",
                "ONST": "GREEN",
                "TWST": "BLUE",
                "DESC": None,
                "initial_value": 0,
            },
        ),
        (
            AttrR(
                enum.IntEnum(
                    "ONOFF_STATES",
                    {"DISABLED": 0, "ENABLED": 1},
                )
            ),
            "mbbIn",
            {"ZRST": "DISABLED", "ONST": "ENABLED", "DESC": None, "initial_value": 0},
        ),
        (
            AttrR(Array1D[np.int32], shape=(10,)),
            "WaveformIn",
            {
                "DESC": None,
                "length": 10,
            },
        ),
        (
            AttrR(int, limits=INT_ALARMS),
            "longIn",
            {
                **ALARM_FIELDS,
                "EGU": None,
                "LOPR": None,
                "HOPR": None,
                "DESC": None,
                "initial_value": 0,
            },
        ),
        (
            AttrR(float, limits=FLOAT_ALARMS),
            "aIn",
            {
                **ALARM_FIELDS,
                "EGU": None,
                "PREC": 2,
                "LOPR": None,
                "HOPR": None,
                "DESC": None,
                "initial_value": 0.0,
            },
        ),
    ),
)
def test_make_input_record(
    attribute: AttrR,
    record_type: str,
    kwargs: dict[str, Any],
    mocker: MockerFixture,
):
    builder = mocker.patch("fastcs.transports.epics.ca.util.builder")

    pv = "PV"
    _make_in_record(pv, attribute)

    if record_type == "WaveformIn":
        kwargs["initial_value"] = mocker.ANY
    getattr(builder, record_type).assert_called_once_with(
        pv,
        **kwargs,
    )


def _attribute_of_unsupported_datatype(mocker: MockerFixture):
    attribute = mocker.MagicMock()
    attribute.dtype = object
    return attribute


def test_make_record_raises(mocker: MockerFixture):
    mocker.patch("fastcs.transports.epics.ca.util.cast_to_epics_type")
    # An attribute of a datatype EPICS cannot serve, to provoke the fallback
    with pytest.raises(FastCSError):
        _make_in_record("PV", _attribute_of_unsupported_datatype(mocker))


@pytest.mark.asyncio
async def test_create_and_link_write_pv(mocker: MockerFixture):
    make_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    record = make_record.return_value

    attribute = AttrRW(int)
    attribute.set = mocker.AsyncMock()
    attribute.add_setpoint_callback = mocker.MagicMock()

    _create_and_link_write_pv("PREFIX", "PV", None, attribute)

    make_record.assert_called_once_with("PREFIX:PV", attribute, on_update=mocker.ANY)

    # Extract the setpoint callback generated and set in the function
    attribute.add_setpoint_callback.assert_called_once_with(mocker.ANY)
    set_setpoint_callback = attribute.add_setpoint_callback.call_args[0][0]
    await set_setpoint_callback(1)

    record.set.assert_called_once_with(1, process=False)

    # Unlike the old one-shot seeding, every setpoint change is mirrored.
    record.set.reset_mock()
    await set_setpoint_callback(2)
    record.set.assert_called_once_with(2, process=False)

    # Extract the on update callback generated and set in the function and call it
    on_update_callback = make_record.call_args[1]["on_update"]
    await on_update_callback(1)

    attribute.set.assert_called_once_with(1)


@pytest.mark.asyncio
async def test_write_pv_invalid_enum_index_put_sets_alarm(
    mocker: MockerFixture, loguru_caplog
):
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    set_alarm = mocker.patch("fastcs.transports.epics.ca.ioc._set_alarm")
    attribute = AttrW(GapEnum)
    attribute.set = mocker.AsyncMock()

    _create_and_link_write_pv("PREFIX", "PV", None, attribute)
    # GapEnum only has 2 members
    await make_out_record.call_args.kwargs["on_update"](4)

    attribute.set.assert_not_called()
    set_alarm.assert_called_once_with(make_out_record.return_value, alarm.MAJOR_ALARM)
    assert "Ignoring put 4" in loguru_caplog.text


@pytest.mark.asyncio
async def test_write_enum_alias_invalid_index_put_sets_alarm(
    mocker: MockerFixture, loguru_caplog
):
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    set_alarm = mocker.patch("fastcs.transports.epics.ca.ioc._set_alarm")
    alias = EnumMapping(pv="A", mapping={"Off": 1, "On": 5})
    attribute = AttrW(GapEnum)
    attribute.set = mocker.AsyncMock()

    _add_write_enum_alias(alias, attribute, _get_write_enum_attr_from_type(alias))
    # The alias enum only has 2 members
    await make_out_record.call_args.kwargs["on_update"](4)

    attribute.set.assert_not_called()
    set_alarm.assert_called_once_with(make_out_record.return_value, alarm.MAJOR_ALARM)
    assert "Ignoring put 4" in loguru_caplog.text


@pytest.mark.asyncio
async def test_command_alias_invalid_index_put_sets_alarm(
    mocker: MockerFixture, loguru_caplog
):
    make_out_record = mocker.patch("fastcs.transports.epics.ca.ioc._make_out_record")
    set_alarm = mocker.patch("fastcs.transports.epics.ca.ioc._set_alarm")
    command = mocker.AsyncMock()
    command.fn = mocker.AsyncMock()
    alias = CommandAlias(pv="A", triggers={"Off": False, "On": True})

    _add_command_enum_alias(alias, command, {})
    # The alias enum only has 2 members
    await make_out_record.call_args.kwargs["on_update"](4)

    command.fn.assert_not_awaited()
    set_alarm.assert_called_once_with(make_out_record.return_value, alarm.MAJOR_ALARM)
    assert "Ignoring put 4" in loguru_caplog.text


class LongEnum(enum.Enum):
    THIS = 0
    IS = 1
    AN = 2
    ENUM = 3
    WITH = 4
    ALTOGETHER = 5
    TOO = 6
    MANY = 7
    VALUES = 8
    TO = 9
    BE = 10
    DESCRIBED = 11
    BY = 12
    MBB = 14
    TYPE = 15
    EPICS = 16
    RECORDS = 17


@pytest.mark.parametrize(
    "attribute,record_type,kwargs",
    (
        (
            AttrW(enum.IntEnum("ONOFF_STATES", {"DISABLED": 0, "ENABLED": 1})),
            "mbbOut",
            {
                "ZRST": "DISABLED",
                "ONST": "ENABLED",
                "DESC": None,
                "initial_value": 0,
            },
        ),
        (
            AttrW(str),
            "longStringOut",
            {"length": 257, "DESC": None, "initial_value": ""},
        ),
        (
            AttrW(str, length=10),
            "longStringOut",
            {"length": 11, "DESC": None, "initial_value": ""},
        ),
        (
            AttrW(int, limits=INT_ALARMS),
            "longOut",
            {
                **ALARM_FIELDS,
                "EGU": None,
                "LOPR": None,
                "HOPR": None,
                "DRVL": None,
                "DRVH": None,
                "DESC": None,
                "initial_value": 0,
            },
        ),
        (
            AttrW(float, limits=FLOAT_ALARMS),
            "aOut",
            {
                **ALARM_FIELDS,
                "EGU": None,
                "PREC": 2,
                "LOPR": None,
                "HOPR": None,
                "DRVL": None,
                "DRVH": None,
                "DESC": None,
                "initial_value": 0.0,
            },
        ),
    ),
)
def test_make_output_record(
    attribute: AttrW,
    record_type: str,
    kwargs: dict[str, Any],
    mocker: MockerFixture,
):
    builder = mocker.patch("fastcs.transports.epics.ca.util.builder")
    update = mocker.MagicMock()

    pv = "PV"
    _make_out_record(pv, attribute, on_update=update)

    kwargs.update({"always_update": True, "on_update": update, "blocking": True})

    getattr(builder, record_type).assert_called_once_with(
        pv,
        **kwargs,
    )


def test_long_enum_validator(mocker: MockerFixture):
    builder = mocker.patch("fastcs.transports.epics.ca.util.builder")
    update = mocker.MagicMock()
    attribute = AttrRW(LongEnum)
    pv = "PV"
    record = _make_out_record(pv, attribute, on_update=update)
    validator = builder.longStringOut.call_args.kwargs["validate"]
    assert validator(record, "THIS")  # value is one of the Enum names
    assert not validator(record, "an invalid string value")


def test_long_enum_in_creation(mocker: MockerFixture):
    builder = mocker.patch("fastcs.transports.epics.ca.util.builder")
    attribute = AttrR(LongEnum)
    pv = "PV"
    _make_in_record(pv, attribute)
    assert builder.longStringIn.call_args.kwargs["initial_value"] == "THIS"


def test_get_output_record_raises(mocker: MockerFixture):
    mocker.patch("fastcs.transports.epics.ca.util.cast_to_epics_type")
    # An attribute of a datatype EPICS cannot serve, to provoke the fallback
    with pytest.raises(FastCSError):
        _make_out_record(
            "PV",
            _attribute_of_unsupported_datatype(mocker),
            on_update=mocker.MagicMock(),
        )


class EpicsController(MyTestController):
    read_int = AttrR(int)
    read_write_int = AttrRW(int)
    read_write_float = AttrRW(float)
    read_bool = AttrR(bool)
    write_bool = AttrW(bool)
    read_string = AttrRW(str)
    enum = AttrRW(enum.IntEnum("Enum", {"RED": 0, "GREEN": 1, "BLUE": 2}))
    one_d_waveform = AttrRW(Array1D[np.int32], shape=(10,))


@pytest.fixture()
def epics_controller_api(class_mocker: MockerFixture):
    return AssertableControllerAPI(EpicsController(), class_mocker, path=[DEVICE])


def test_ioc(mocker: MockerFixture, epics_controller_api: ControllerAPI):
    util_builder = mocker.patch("fastcs.transports.epics.ca.util.builder")
    ioc_builder = mocker.patch("fastcs.transports.epics.ca.ioc.builder")

    EpicsCAIOC([epics_controller_api], {})

    # Check records are created
    util_builder.boolIn.assert_called_once_with(
        f"{DEVICE}:ReadBool",
        DESC=None,
        ZNAM="False",
        ONAM="True",
        initial_value=False,
    )
    util_builder.longIn.assert_any_call(
        f"{DEVICE}:ReadInt",
        DESC=None,
        EGU=None,
        LOPR=None,
        HOPR=None,
        initial_value=0,
    )
    util_builder.aIn.assert_called_once_with(
        f"{DEVICE}:ReadWriteFloat_RBV",
        DESC=None,
        LOPR=None,
        HOPR=None,
        EGU=None,
        PREC=2,
        initial_value=0.0,
    )
    util_builder.aOut.assert_called_once_with(
        f"{DEVICE}:ReadWriteFloat",
        DESC=None,
        LOPR=None,
        HOPR=None,
        EGU=None,
        PREC=2,
        DRVL=None,
        DRVH=None,
        initial_value=0.0,
        always_update=True,
        blocking=True,
        on_update=mocker.ANY,
    )
    util_builder.longIn.assert_any_call(
        f"{DEVICE}:ReadWriteInt_RBV",
        DESC=None,
        LOPR=None,
        HOPR=None,
        EGU=None,
        initial_value=0,
    )
    util_builder.longOut.assert_called_with(
        f"{DEVICE}:ReadWriteInt",
        LOPR=None,
        HOPR=None,
        EGU=None,
        DRVL=None,
        DRVH=None,
        DESC=None,
        initial_value=0,
        always_update=True,
        blocking=True,
        on_update=mocker.ANY,
    )
    util_builder.mbbIn.assert_called_once_with(
        f"{DEVICE}:Enum_RBV",
        DESC=None,
        initial_value=0,
        ZRST="RED",
        ONST="GREEN",
        TWST="BLUE",
    )
    util_builder.mbbOut.assert_called_once_with(
        f"{DEVICE}:Enum",
        DESC=None,
        initial_value=0,
        ZRST="RED",
        ONST="GREEN",
        TWST="BLUE",
        always_update=True,
        blocking=True,
        on_update=mocker.ANY,
    )
    util_builder.boolOut.assert_called_once_with(
        f"{DEVICE}:WriteBool",
        always_update=True,
        blocking=True,
        on_update=mocker.ANY,
        DESC=None,
        ZNAM="False",
        ONAM="True",
        initial_value=False,
    )
    ioc_builder.Action.assert_any_call(
        f"{DEVICE}:Go",
        on_update=mocker.ANY,
        blocking=True,
        initial_value=0,
        ZNAM="Idle",
        ONAM="Active",
    )


class ControllerLongNames(Controller):
    attr_r_with_reallyreallyreallyreallyreallyreallyreally_long_name = AttrR(int)
    attr_rw_with_a_reallyreally_long_name_that_is_too_long_for_rbv = AttrRW(int)
    attr_rw_short_name = AttrRW(int)
    command_with_reallyreallyreallyreallyreallyreallyreally_long_name = Command(
        do_nothing
    )
    command_short_name = Command(do_nothing)


def test_long_pv_names_discarded(mocker: MockerFixture):
    util_builder = mocker.patch("fastcs.transports.epics.ca.util.builder")
    ioc_builder = mocker.patch("fastcs.transports.epics.ca.ioc.builder")
    long_name_controller_api = AssertableControllerAPI(
        ControllerLongNames(), mocker, path=[DEVICE]
    )
    long_attr_name = "attr_r_with_reallyreallyreallyreallyreallyreallyreally_long_name"
    long_rw_name = "attr_rw_with_a_reallyreally_long_name_that_is_too_long_for_RBV"
    assert long_name_controller_api.attributes["attr_rw_short_name"].enabled
    assert long_name_controller_api.attributes[long_attr_name].enabled
    EpicsCAIOC([long_name_controller_api], {})
    assert long_name_controller_api.attributes["attr_rw_short_name"].enabled
    assert not long_name_controller_api.attributes[long_attr_name].enabled

    short_pv_name = "attr_rw_short_name".title().replace("_", "")
    util_builder.longOut.assert_called_once_with(
        f"{DEVICE}:{short_pv_name}",
        always_update=True,
        LOPR=None,
        HOPR=None,
        EGU=None,
        DRVL=None,
        DRVH=None,
        blocking=True,
        on_update=mocker.ANY,
        DESC=None,
        initial_value=0,
    )
    util_builder.longIn.assert_called_once_with(
        f"{DEVICE}:{short_pv_name}_RBV",
        DESC=None,
        initial_value=0,
        LOPR=None,
        HOPR=None,
        EGU=None,
    )

    long_pv_name = long_attr_name.title().replace("_", "")
    with pytest.raises(AssertionError):
        util_builder.longIn.assert_called_once_with(f"{DEVICE}:{long_pv_name}")

    long_rw_pv_name = long_rw_name.title().replace("_", "")
    # neither the readback nor setpoint PV gets made if the full pv name with _RBV
    # suffix is too long
    assert (
        EPICS_MAX_NAME_LENGTH - 4
        < len(f"{DEVICE}:{long_rw_pv_name}")
        < EPICS_MAX_NAME_LENGTH
    )

    with pytest.raises(AssertionError):
        util_builder.longOut.assert_called_once_with(
            f"{DEVICE}:{long_rw_pv_name}",
            always_update=True,
            blocking=True,
            on_update=mocker.ANY,
        )
    with pytest.raises(AssertionError):
        util_builder.longIn.assert_called_once_with(f"{DEVICE}:{long_rw_pv_name}_RBV")

    assert long_name_controller_api.command_methods["command_short_name"].enabled
    long_command_name = (
        "command_with_reallyreallyreallyreallyreallyreallyreally_long_name"
    )
    assert not long_name_controller_api.command_methods[long_command_name].enabled

    short_command_pv_name = "command_short_name".title().replace("_", "")
    ioc_builder.Action.assert_called_once_with(
        f"{DEVICE}:{short_command_pv_name}",
        on_update=mocker.ANY,
        blocking=True,
        initial_value=0,
        ZNAM="Idle",
        ONAM="Active",
    )
    with pytest.raises(AssertionError):
        long_command_pv_name = long_command_name.title().replace("_", "")
        util_builder.aOut.assert_called_once_with(
            f"{DEVICE}:{long_command_pv_name}",
            initial_value=0,
            always_update=True,
            on_update=mocker.ANY,
        )


def test_non_1d_waveforms_discarded(mocker: MockerFixture):
    api = ControllerAPI(
        path=[DEVICE],
        attributes={
            "waveform_0d": AttrR(Array1D[np.int32], shape=()),
            "waveform_1d": AttrR(Array1D[np.int32], shape=(10,)),
            "waveform_2d": AttrR(Array1D[np.int32], shape=(10, 2)),
            "waveform_3d": AttrR(Array1D[np.int32], shape=(10, 2, 3)),
        },
    )

    create_mock = mocker.patch(
        "fastcs.transports.epics.ca.ioc._create_and_link_read_pv"
    )
    EpicsCAIOC([api], {})

    create_mock.assert_called_once_with(
        DEVICE, "Waveform1d", None, api.attributes["waveform_1d"]
    )


def test_table_attribute_is_not_given_a_pv(mocker: MockerFixture):
    api = ControllerAPI(
        path=[DEVICE],
        attributes={"table": AttrR(Table, structured_dtype=[("a", np.int32)])},
    )

    create_mock = mocker.patch(
        "fastcs.transports.epics.ca.ioc._create_and_link_read_pv"
    )
    EpicsCAIOC([api], {})

    create_mock.assert_not_called()


def test_no_alarm_fields_without_limits(mocker: MockerFixture):
    builder = mocker.patch("fastcs.transports.epics.ca.util.builder")

    _make_in_record(f"{DEVICE}:Attr", AttrR(int))

    assert ALARM_FIELDS.keys().isdisjoint(builder.longIn.call_args.kwargs)


def test_alarm_limits_follow_update_meta(mocker: MockerFixture):
    mocker.patch("fastcs.transports.epics.ca.util.builder")
    attr = AttrR(int)
    record = _make_in_record(f"{DEVICE}:Attr", attr)

    attr.update_meta(Meta(limits=NumericLimits(alarm=Limits(high=40))))

    record.set_field.assert_any_call("HIHI", 40)
    record.set_field.assert_any_call("HHSV", "MAJOR")


@pytest.mark.parametrize(
    "make_record, attribute, meta, expected",
    [
        pytest.param(
            _make_out_record,
            AttrW(float, units="mm", precision=3, limits=FLOAT_ALARMS),
            Meta(),
            {
                "EGU": "",
                "PREC": DEFAULT_PRECISION,
                "LOPR": 0,
                "HOPR": 0,
                "DRVL": 0,
                "DRVH": 0,
                "HHSV": "NO_ALARM",
                "LLSV": "NO_ALARM",
                "HSV": "NO_ALARM",
                "LSV": "NO_ALARM",
            },
            id="float-out-all-removed",
        ),
        pytest.param(
            _make_in_record,
            AttrR(int, units="mm", limits=INT_ALARMS),
            Meta(limits=NumericLimits(alarm=Limits(high=40))),
            {
                "EGU": "",
                "LOPR": 0,
                "HOPR": 0,
                "HIHI": 40,
                "HHSV": "MAJOR",
                "HIGH": 40,
                "HSV": "MINOR",
                "LLSV": "NO_ALARM",
                "LSV": "NO_ALARM",
            },
            id="int-in-low-limits-removed",
        ),
        # An open drive limit puts no bound on writes, rather than a zero one
        pytest.param(
            _make_out_record,
            AttrW(float),
            Meta(limits=NumericLimits(control=Limits(high=10.0))),
            {
                "EGU": "",
                "PREC": DEFAULT_PRECISION,
                "LOPR": 0,
                "HOPR": 0,
                "DRVL": -math.inf,
                "DRVH": 10.0,
                "HHSV": "NO_ALARM",
                "LLSV": "NO_ALARM",
                "HSV": "NO_ALARM",
                "LSV": "NO_ALARM",
            },
            id="float-out-high-only-control",
        ),
        pytest.param(
            _make_out_record,
            AttrW(int),
            Meta(limits=NumericLimits(control=Limits(low=-10))),
            {
                "EGU": "",
                "LOPR": 0,
                "HOPR": 0,
                "DRVL": -10,
                "DRVH": 2**31 - 1,
                "HHSV": "NO_ALARM",
                "LLSV": "NO_ALARM",
                "HSV": "NO_ALARM",
                "LSV": "NO_ALARM",
            },
            id="int-out-low-only-control",
        ),
        pytest.param(_make_in_record, AttrR(bool), Meta(), {}, id="bool-in"),
    ],
)
def test_update_meta_unsets_removed_fields(
    mocker: MockerFixture, make_record, attribute, meta, expected
):
    mocker.patch("fastcs.transports.epics.ca.util.builder")
    kwargs = {"on_update": mocker.MagicMock()} if isinstance(attribute, AttrW) else {}
    record = make_record(f"{DEVICE}:Attr", attribute, **kwargs)

    attribute.update_meta(meta)

    writes = {call.args[0]: call.args[1] for call in record.set_field.call_args_list}
    assert writes == expected


def test_update_meta(mocker: MockerFixture):
    builder = mocker.patch("fastcs.transports.epics.ca.util.builder")

    pv_name = f"{DEVICE}:Attr"

    attr_r = AttrR(int)
    record_r = _make_in_record(pv_name, attr_r)

    builder.longIn.assert_called_once_with(
        pv_name,
        LOPR=None,
        HOPR=None,
        EGU=None,
        DESC=None,
        initial_value=0,
    )
    record_r.set_field.assert_not_called()
    attr_r.update_meta(Meta(units="m", limits=NumericLimits(display=Limits(low=-3))))
    record_r.set_field.assert_any_call("EGU", "m")
    record_r.set_field.assert_any_call("LOPR", -3)

    with pytest.raises(
        TypeError,
        match="'precision' is not valid metadata for int",
    ):
        attr_r.update_meta(Meta(precision=3))

    attr_w = AttrW(int)
    record_w = _make_out_record(pv_name, attr_w, on_update=mocker.ANY)

    builder.longOut.assert_called_once_with(
        pv_name,
        DESC=None,
        LOPR=None,
        HOPR=None,
        EGU=None,
        initial_value=0,
        DRVL=None,
        DRVH=None,
        on_update=mocker.ANY,
        always_update=True,
        blocking=True,
    )
    record_w.set_field.assert_not_called()
    attr_w.update_meta(
        Meta(
            units="m",
            limits=NumericLimits(display=Limits(low=-1), control=Limits(low=-3)),
        )
    )
    record_w.set_field.assert_any_call("EGU", "m")
    record_w.set_field.assert_any_call("LOPR", -1)
    record_w.set_field.assert_any_call("DRVL", -3)

    with pytest.raises(
        TypeError,
        match="'precision' is not valid metadata for int",
    ):
        attr_w.update_meta(Meta(precision=3))


def test_ca_context_contains_softioc_commands(mocker: MockerFixture):
    transport = EpicsCATransport(mocker.MagicMock())

    softioc_commands = {
        command: getattr(softioc, command) for command in softioc.command_names
    }
    # We exclude "exit" from the context
    softioc_commands.pop("exit")

    assert transport.context == softioc_commands
