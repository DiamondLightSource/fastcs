import json
import os
from dataclasses import dataclass
from typing import ClassVar, Literal

import pytest
from pydantic import ValidationError, create_model
from pytest_mock import MockerFixture
from ruamel.yaml import YAML
from typer.testing import CliRunner

from fastcs import __version__
from fastcs.attributes import AttrR
from fastcs.connections import Connection, IPConnection
from fastcs.control_system import FastCS
from fastcs.controllers import Controller
from fastcs.exceptions import LaunchError
from fastcs.launch import (
    _build_options_model,
    _connection_settings_model,
    _controller_specs,
    _launch,
    get_controller_schema,
    launch,
)
from fastcs.transports import Transport


@dataclass
class SomeConfig:
    name: str


@dataclass
class OtherConfig:
    address: str


class SingleArg(Controller):
    def __init__(self):
        super().__init__()


class NotHinted(Controller):
    def __init__(self, arg):
        super().__init__()


class IsHinted(Controller):
    read = AttrR(int)

    def __init__(self, arg: SomeConfig) -> None:
        super().__init__()


class ManyArgs(Controller):
    def __init__(self, arg: SomeConfig, too_many):
        super().__init__()


class WithConnection(Controller):
    def __init__(self, connection: IPConnection, arg: SomeConfig) -> None:
        super().__init__()


class KeywordOnlyConnection(Controller):
    def __init__(self, *, connection: IPConnection) -> None:
        super().__init__()


class NoSettingsConnection(Connection):
    async def connect(self) -> None: ...

    async def close(self) -> None: ...


class WithGenericConnections(Controller):
    def __init__(
        self, sensor: IPConnection[SomeConfig], link: NoSettingsConnection
    ) -> None:
        super().__init__()


class WithOptionalConnection(Controller):
    def __init__(self, odin: IPConnection, aux: IPConnection | None = None) -> None:
        super().__init__()


class OtherHinted(Controller):
    def __init__(self, arg: OtherConfig) -> None:
        super().__init__()


class Aliased(Controller):
    type_name: ClassVar[str] = "aliased-controller"

    def __init__(self, arg: SomeConfig) -> None:
        super().__init__()


class Jinja(Controller):
    def __init__(self, arg: OtherConfig) -> None:
        super().__init__()
        self.config = arg


runner = CliRunner()


def test_single_arg_schema():
    entry_model = create_model(
        "SingleArgEntry",
        __config__={"extra": "forbid"},
        id=(str, ...),
        type=(Literal["tests.SingleArg"], ...),
    )
    target_model = create_model(
        "SingleArg",
        __config__={"extra": "forbid"},
        controllers=(list[entry_model], ...),
        transport=(list[Transport.union()], ...),
    )
    target_dict = target_model.model_json_schema()

    app = _launch(SingleArg)
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0
    result_dict = json.loads(result.stdout)

    assert result_dict == target_dict


def test_is_hinted_schema(data):
    entry_model = create_model(
        "IsHintedEntry",
        __config__={"extra": "forbid"},
        id=(str, ...),
        type=(Literal["tests.IsHinted"], ...),
        name=(str, ...),
    )
    target_model = create_model(
        "IsHinted",
        __config__={"extra": "forbid"},
        controllers=(list[entry_model], ...),
        transport=(list[Transport.union()], ...),
    )
    target_dict = target_model.model_json_schema()

    app = _launch(IsHinted)
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0
    result_dict = json.loads(result.stdout)

    assert result_dict == target_dict


def test_not_hinted_schema():
    error = (
        "Expected typehinting in 'NotHinted.__init__' but received "
        "(self, arg). Add a typehint for `arg`."
    )

    with pytest.raises(LaunchError) as exc_info:
        launch(NotHinted)
    assert str(exc_info.value) == error


def test_over_defined_schema():
    error = (
        ""
        "Expected no more than 1 argument besides connections for "
        "'ManyArgs.__init__' but received 2 as "
        "`(self, arg: tests.test_launch.SomeConfig, too_many)`"
    )

    with pytest.raises(LaunchError) as exc_info:
        launch(ManyArgs)
    assert str(exc_info.value) == error


def test_version():
    impl_version = "0.0.1"
    expected = f"SingleArg: {impl_version}\nFastCS: {__version__}\n"
    app = _launch(SingleArg, version=impl_version)
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == expected


def test_no_version():
    expected = f"FastCS: {__version__}\n"
    app = _launch(SingleArg)
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == expected


def test_launch(mocker: MockerFixture, data):
    run = mocker.patch("fastcs.launch.FastCS.run")

    app = _launch(IsHinted)
    result = runner.invoke(app, ["run", str(data / "config.yaml")])
    assert result.exit_code == 0

    run.assert_called_once()


def test_get_schema(data):
    target_schema = get_controller_schema(IsHinted)
    if os.environ.get("FASTCS_REGENERATE_OUTPUT", None):
        with open(data / "schema.json", "w") as f:
            json.dump(target_schema, f, indent=2)

    ref_schema = YAML(typ="safe").load(data / "schema.json")
    assert target_schema == ref_schema


def test_error_if_identical_context_in_transports(mocker: MockerFixture, data):
    mocker.patch(
        "fastcs.transports.Transport.context",
        new_callable=mocker.PropertyMock,
        return_value={"controllers": "test"},
    )
    mocker.patch(
        "fastcs.transports.epics.pva.transport.EpicsPVATransport.serve",
        new_callable=mocker.PropertyMock,
    )
    mocker.patch(
        "fastcs.transports.epics.ca.transport.EpicsCATransport.serve",
        new_callable=mocker.PropertyMock,
    )
    app = _launch(IsHinted)
    result = runner.invoke(app, ["run", str(data / "config.yaml")])
    assert isinstance(result.exception, RuntimeError)
    assert "Duplicate context keys found" in result.exception.args[0]


def _controllers(instance) -> list:
    """Read the dynamically-defined `controllers` list off a validated model."""
    return instance.controllers  # type: ignore[attr-defined]


def test_single_class_requires_type():
    """`type:` is mandatory on every controllers entry, even when only one
    Controller class is registered."""
    options_model = _build_options_model([IsHinted])
    with pytest.raises(ValidationError):
        options_model.model_validate(
            {
                "controllers": [{"id": "my-id", "name": "x"}],
                "transport": [{"rest": {}}],
            }
        )

    instance = options_model.model_validate(
        {
            "controllers": [{"id": "my-id", "type": "tests.IsHinted", "name": "x"}],
            "transport": [{"rest": {}}],
        }
    )
    entry = _controllers(instance)[0]
    assert entry.id == "my-id"
    assert entry.type == "tests.IsHinted"
    assert entry.name == "x"


def test_multi_class_discriminator():
    """Multi-class registration uses `type:` to pick the matching entry."""
    options_model = _build_options_model([IsHinted, OtherHinted])
    instance = options_model.model_validate(
        {
            "controllers": [
                {"id": "first", "type": "tests.IsHinted", "name": "a"},
                {"id": "second", "type": "tests.OtherHinted", "address": "b"},
            ],
            "transport": [{"rest": {}}],
        }
    )

    first, second = _controllers(instance)
    assert first.id == "first"
    assert first.type == "tests.IsHinted"
    assert first.name == "a"
    assert second.id == "second"
    assert second.type == "tests.OtherHinted"
    assert second.address == "b"


def test_multi_class_unknown_type_rejected():
    options_model = _build_options_model([IsHinted, OtherHinted])
    with pytest.raises(ValidationError):
        options_model.model_validate(
            {
                "controllers": [{"id": "x", "type": "Unknown", "name": "a"}],
                "transport": [{"rest": {}}],
            }
        )


def test_type_name_override():
    """`type_name: ClassVar[str]` overrides the default `<pkg>.<ClassName>`
    discriminator (and is used verbatim — no package prefix is added)."""
    options_model = _build_options_model([Aliased, OtherHinted])
    instance = options_model.model_validate(
        {
            "controllers": [
                {"id": "x", "type": "aliased-controller", "name": "n"},
            ],
            "transport": [{"rest": {}}],
        }
    )
    assert _controllers(instance)[0].type == "aliased-controller"


def test_duplicate_id_rejected_at_run(mocker: MockerFixture, tmp_path):
    """Two entries with the same `id` are rejected when FastCS is created."""
    mocker.patch("fastcs.launch.FastCS.run")
    cfg = tmp_path / "dup.yaml"
    cfg.write_text(
        "controllers:\n"
        "  - id: same\n"
        "    type: tests.IsHinted\n"
        "    name: a\n"
        "  - id: same\n"
        "    type: tests.IsHinted\n"
        "    name: b\n"
        "transport:\n"
        "  - rest: {}\n"
    )
    app = _launch(IsHinted)
    result = runner.invoke(app, ["run", str(cfg)])
    assert isinstance(result.exception, ValueError)
    assert "duplicate ids ['same']" in str(result.exception)


def test_multi_controller_run_reaches_fastcs(mocker: MockerFixture, tmp_path):
    """Multi-entry config is wired through FastCS, which receives both
    controllers in the order they appear under `controllers:`."""
    init_spy = mocker.spy(FastCS, "__init__")
    mocker.patch("fastcs.launch.FastCS.run")
    cfg = tmp_path / "multi.yaml"
    cfg.write_text(
        "controllers:\n"
        "  - id: one\n"
        "    type: tests.IsHinted\n"
        "    name: a\n"
        "  - id: two\n"
        "    type: tests.OtherHinted\n"
        "    address: b\n"
        "transport:\n"
        "  - rest: {}\n"
    )
    app = _launch([IsHinted, OtherHinted])
    result = runner.invoke(app, ["run", str(cfg)])
    assert result.exit_code == 0, result.output
    init_spy.assert_called_once()
    specs_arg = init_spy.call_args.args[1]
    assert [s.id for s in specs_arg] == ["one", "two"]
    assert [s.controller_class for s in specs_arg] == [IsHinted, OtherHinted]


def test_connections_built_from_config(mocker: MockerFixture, tmp_path):
    init_spy = mocker.spy(FastCS, "__init__")
    mocker.patch("fastcs.launch.FastCS.run")
    cfg = tmp_path / "connected.yaml"
    cfg.write_text(
        "controllers:\n"
        "  - id: one\n"
        "    type: tests.WithConnection\n"
        "    connections:\n"
        "      connection:\n"
        "        ip: localhost\n"
        "        port: 8000\n"
        "        reconnect_attempts: 0\n"
        "        reconnect_period: 2.0\n"
        "    name: a\n"
        "transport:\n"
        "  - rest: {}\n"
    )
    result = runner.invoke(_launch(WithConnection), ["run", str(cfg)])
    assert result.exit_code == 0, result.output

    [spec] = init_spy.call_args.args[1]
    connection = spec.kwargs["connection"]
    assert isinstance(connection, IPConnection)
    assert (connection.ip, connection.port) == ("localhost", 8000)
    assert (connection.reconnect_attempts, connection.reconnect_period) == (0, 2.0)
    assert spec.kwargs["arg"] == SomeConfig(name="a")


def test_reconnect_setting_defaults_come_from_the_connection_class():
    fields = _connection_settings_model(IPConnection).model_fields
    assert fields["reconnect_attempts"].default == IPConnection.reconnect_attempts
    assert fields["reconnect_period"].default == IPConnection.reconnect_period
    assert fields["disconnect_after_timeouts"].default is None


def test_reconnect_attempts_without_period_rejected_by_settings_and_schema():
    model = _connection_settings_model(NoSettingsConnection)
    with pytest.raises(ValidationError, match="reconnect_period is needed"):
        model.model_validate({"reconnect_attempts": 3})

    assert model.model_json_schema()["then"] == {"required": ["reconnect_period"]}
    assert "then" not in _connection_settings_model(IPConnection).model_json_schema()


def test_parametrised_and_no_settings_connections():
    options_model = _build_options_model([WithGenericConnections])
    options_model.model_validate(
        {
            "controllers": [
                {
                    "id": "one",
                    "type": "tests.WithGenericConnections",
                    "connections": {
                        "sensor": {"ip": "localhost", "port": 8000},
                        "link": {},
                    },
                }
            ],
            "transport": [{"rest": {}}],
        }
    )


def test_keyword_only_connection_in_schema():
    options_model = _build_options_model([KeywordOnlyConnection])
    options_model.model_validate(
        {
            "controllers": [
                {
                    "id": "one",
                    "type": "tests.KeywordOnlyConnection",
                    "connections": {"connection": {"ip": "localhost", "port": 8000}},
                }
            ],
            "transport": [{"rest": {}}],
        }
    )


@pytest.mark.parametrize("given", [False, True])
def test_optional_connection_block_can_be_left_out(given: bool):
    connections = {"odin": {"ip": "localhost", "port": 8000}}
    if given:
        connections["aux"] = {"ip": "localhost", "port": 8001}
    options = _build_options_model([WithOptionalConnection]).model_validate(
        {
            "controllers": [
                {
                    "id": "one",
                    "type": "tests.WithOptionalConnection",
                    "connections": connections,
                }
            ],
            "transport": [{"rest": {}}],
        }
    )

    [spec] = _controller_specs(options.controllers)  # type: ignore[attr-defined]
    assert ("aux" in spec.kwargs) is given


def test_config_rendered_as_jinja_template(
    mocker: MockerFixture, tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Environment variables referenced as `{{ env.VAR }}` in the config are
    substituted before the YAML is parsed and passed to the controller."""
    init_spy = mocker.spy(FastCS, "__init__")
    mocker.patch("fastcs.launch.FastCS.run")
    monkeypatch.setenv("IOC_NAME", "ioc-name-env")
    monkeypatch.setenv("IP", "ip-env")
    cfg = tmp_path / "templated.yaml"
    cfg.write_text(
        "controllers:\n"
        "  - id: {{ env.IOC_NAME }}\n"
        "    type: tests.Jinja\n"
        "    address: {{ env.IP }}\n"
        "transport:\n"
        "  - rest: {}\n"
    )
    app = _launch(Jinja)
    result = runner.invoke(app, ["run", str(cfg)])
    assert result.exit_code == 0, result.output
    (spec,) = init_spy.call_args.args[1]
    assert spec.id == "ioc-name-env"
    assert spec.kwargs["arg"] == OtherConfig(address="ip-env")


def test_config_with_undefined_env_var_raises(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("IOC_NAME", "ioc-name-env")
    monkeypatch.delenv("IP", raising=False)
    cfg = tmp_path / "templated.yaml"
    cfg.write_text(
        "controllers:\n"
        "  - id: {{ env.IOC_NAME }}\n"
        "    type: tests.Jinja\n"
        "    address: {{ env.IP }}\n"
        "transport:\n"
        "  - rest: {}\n"
    )
    app = _launch(Jinja)
    result = runner.invoke(app, ["run", str(cfg)])
    assert isinstance(result.exception, LaunchError)
    assert "'dict object' has no attribute 'IP'" in str(result.exception)


def test_config_with_invalid_jinja_syntax_raises(tmp_path):
    cfg = tmp_path / "templated.yaml"
    cfg.write_text(
        "controllers:\n"
        "  - id: {{ env.IOC_NAME\n"
        "    type: tests.Jinja\n"
        "transport:\n"
        "  - rest: {}\n"
    )
    app = _launch(Jinja)
    result = runner.invoke(app, ["run", str(cfg)])
    assert isinstance(result.exception, LaunchError)
    assert "line 3 as a Jinja template" in str(result.exception)
