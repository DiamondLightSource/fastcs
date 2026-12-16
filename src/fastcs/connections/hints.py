import inspect
import sys
from types import UnionType
from typing import Any, Union, get_args, get_origin

from fastcs.connections.connection import Connection


def _connection_hint(hint: Any) -> tuple[type[Connection] | None, bool]:
    """The connection class a controller argument's hint names, if any, and whether
    it's optional, as in ``MetaConnection | None``"""
    optional = False
    if get_origin(hint) in (Union, UnionType):
        members = [member for member in get_args(hint) if member is not type(None)]
        if len(members) != 1:
            return None, False

        hint, optional = members[0], True

    # A parametrised hint like IPConnection[Introspection] is checked by its class
    hint = get_origin(hint) or hint
    if isinstance(hint, type) and issubclass(hint, Connection):
        return hint, optional

    return None, False


def _declared_subconnections(
    connection_class: type[Connection],
) -> dict[str, tuple[type[Connection], bool]]:
    """The subconnections a connection class declares, as annotations hinted with a
    connection class, by name, with that class and whether it's optional"""
    declared: dict[str, tuple[type[Connection], bool]] = {}
    for klass in reversed(connection_class.__mro__):
        module = vars(sys.modules[klass.__module__])
        for name, annotation in inspect.get_annotations(klass).items():
            if isinstance(annotation, str):
                try:
                    annotation = eval(annotation, module, dict(vars(klass)))
                except NameError:
                    # Only imported for type checking, so not a subconnection
                    continue
            hinted, optional = _connection_hint(annotation)
            if hinted is not None:
                declared[name] = (hinted, optional)
            else:
                declared.pop(name, None)

    return declared
