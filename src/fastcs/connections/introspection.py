from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Generic

from pydantic import BaseModel
from typing_extensions import TypeVar

if TYPE_CHECKING:
    from fastcs.connections.connection_spec import ConnectionSpec

IntrospectionT = TypeVar("IntrospectionT", default=None)
"""What a `Connection`'s ``introspect`` returns, or ``None`` if it doesn't introspect"""


@dataclasses.dataclass
class Introspection(Generic[IntrospectionT]):
    """What a `Connection`'s ``introspect`` returns.

    Example::

        async def introspect(self) -> Introspection[OdinIntrospection]:
            info = OdinIntrospection(...)
            meta = ConnectionSpec("meta", MetaConnection, port=info.meta_port)
            return Introspection(info, subconnections=[meta])

    Args:
        value: The description of the device, available as
            ``connection.introspection``
        subconnections: Other connections found on the device. Each is opened and set
            as the attribute of the connection that discovered it of the same name,
            which its class declares.

    """

    value: IntrospectionT
    subconnections: list[ConnectionSpec] = dataclasses.field(default_factory=list)


def _structure(value: Any) -> Any:
    """The shape of a value: the fields, keys and lengths it's made of, but not its
    leaf values or their types"""
    if isinstance(value, BaseModel):
        fields = type(value).model_fields
        return {name: _structure(getattr(value, name)) for name in fields}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _structure(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
    if isinstance(value, Mapping):
        return {key: _structure(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_structure(item) for item in value]
    return None
