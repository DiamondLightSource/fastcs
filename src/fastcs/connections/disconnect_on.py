from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast, overload

from typing_extensions import TypeVar

from fastcs.connections.state import DisconnectedError

if TYPE_CHECKING:
    from fastcs.connections.connection import Connection

_MethodT = TypeVar("_MethodT", bound=Callable[..., Coroutine[Any, Any, Any]])

# The connection the framework is reconnecting in this task, which may use its own IO
_reconnecting: ContextVar[Connection | None] = ContextVar("_reconnecting", default=None)


@overload
def disconnect_on(method: _MethodT, /) -> _MethodT: ...


@overload
def disconnect_on(
    *errors: type[BaseException],
) -> Callable[[_MethodT], _MethodT]: ...


def disconnect_on(*errors: Any) -> Any:
    """Mark a connection IO method whose failure means the link has gone.

    If the method raises a `DisconnectedError` or one of ``errors``, the
    connection's ``state`` is marked down and the exception is re-raised. If it is
    called while the state is down, it raises `DisconnectedError` without calling the
    method. Used bare, as ``@disconnect_on``, only `DisconnectedError` marks it down.

    If ``errors`` includes `TimeoutError`, directly or through a base class like
    `OSError`, a timeout only marks it down once there have been the connection's
    ``disconnect_after_timeouts`` in a row, or never if that is None. A call that
    returns starts the count again.

    Example::

        class EigerConnection(Connection):
            disconnect_after_timeouts = 3

            @disconnect_on(ConnectionError, TimeoutError)
            async def get(self, key: str) -> Any: ...

    Args:
        errors: The exceptions, besides `DisconnectedError`, that mean the link has
            gone

    Raises:
        TypeError: If the method isn't async, or an error isn't an exception class

    """
    if len(errors) == 1 and not isinstance(errors[0], type):
        # Used bare, as @disconnect_on, so the only argument is the method itself
        return disconnect_on()(errors[0])

    link_errors = (DisconnectedError, *errors)
    counts_timeouts = issubclass(TimeoutError, link_errors)

    def decorator(method: _MethodT) -> _MethodT:
        name = getattr(method, "__qualname__", repr(method))
        if not inspect.iscoroutinefunction(method):
            raise TypeError(f"@disconnect_on needs an async method, but {name} isn't")
        for error in errors:
            if not (isinstance(error, type) and issubclass(error, BaseException)):
                raise TypeError(
                    f"@disconnect_on on {name} takes exception classes, not {error!r}"
                )

        @functools.wraps(method)
        async def wrapper(self: Connection, *args: Any, **kwargs: Any) -> Any:
            _check_up(self)

            try:
                result = await method(self, *args, **kwargs)
            except TimeoutError:
                # Before link_errors, which may include it through a base class
                limit = self.disconnect_after_timeouts
                if counts_timeouts and limit is not None:
                    if self.state.count_timeout() >= limit:
                        self.state.mark_down()
                raise
            except link_errors:
                # Unless already down, so one outage only counts once
                if self.state.up or _reconnecting.get() is self:
                    self.state.mark_down()
                raise

            self.state.reset_timeouts()
            return result

        return cast(_MethodT, wrapper)

    return decorator


def _check_up(connection: Connection[Any]) -> None:
    """Raise unless the connection is up, or the framework is reconnecting it here

    Raises:
        DisconnectedError: If the connection is down

    """
    if not connection.state.up and _reconnecting.get() is not connection:
        raise DisconnectedError(f"{type(connection).__name__} is disconnected")
