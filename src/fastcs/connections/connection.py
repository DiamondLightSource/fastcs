from __future__ import annotations

import asyncio
import contextvars
import inspect
import sys
from abc import ABC, abstractmethod
from collections.abc import Coroutine, Sequence
from types import EllipsisType, UnionType
from typing import Any, ClassVar, Generic, Self, Union, cast, get_args, get_origin

from fastcs.connections.disconnect_on import _reconnecting, disconnect_on
from fastcs.connections.introspection import Introspection, IntrospectionT, _structure
from fastcs.connections.state import (
    ConnectionState,
    DisconnectedError,
    _InertConnectionState,
)
from fastcs.logging import logger


class Connection(ABC, Generic[IntrospectionT]):
    """A link to a device, which can optionally introspect it.

    Example::

        class EigerConnection(Connection[EigerIntrospection]):
            async def introspect(self) -> Introspection[EigerIntrospection]: ...
    """

    # Connection type(s) in the same ControllerSpec to open before this one
    depends_on: ClassVar[type[Connection[Any]] | Sequence[type[Connection[Any]]]] = ()

    # Replaced with a live state by the framework when it opens this connection
    state: ConnectionState = _InertConnectionState()

    # Set by the framework when it opens this connection, such as "DEMO.connection"
    _name: str | None = None

    # How many times, and how many seconds apart, the framework tries to reconnect
    # None or 0 means don't reconnect and stop FastCS when the link goes down
    reconnect_attempts: int | None = None
    reconnect_period: float | None = None

    # How many timeouts in a row mean the link has gone, from @disconnect_on methods
    # that list TimeoutError. None means timeouts never mark it down
    disconnect_after_timeouts: int | None = 1

    _introspection: IntrospectionT
    _introspection_structure: Any
    # Set by start_task, as subclasses needn't call Connection.__init__
    _tasks: set[asyncio.Task]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Check the reconnect settings of a connection class.

        Raises:
            TypeError: If ``reconnect_attempts`` is set without ``reconnect_period``,
                or ``disconnect_after_timeouts`` isn't None or an integer of at least 1

        """
        super().__init_subclass__(**kwargs)
        if cls.reconnect_attempts and cls.reconnect_period is None:
            raise TypeError(
                f"{cls.__name__} sets reconnect_attempts but not reconnect_period"
            )
        timeouts = cls.disconnect_after_timeouts
        if timeouts is not None and (not isinstance(timeouts, int) or timeouts < 1):
            raise TypeError(
                f"{cls.__name__} sets disconnect_after_timeouts to {timeouts!r}, but "
                "it must be None or an integer of at least 1"
            )

    def set_reconnect(
        self,
        *,
        attempts: int | None,
        period: float | None,
        disconnect_after_timeouts: int | None | EllipsisType = ...,
    ) -> Self:
        """Set this connection's ``reconnect_attempts`` and ``reconnect_period``, and
        optionally its ``disconnect_after_timeouts``, instead of using its class's.

        Example::

            odin = OdinConnection(url).set_reconnect(
                attempts=10, period=2.0, disconnect_after_timeouts=3
            )

        Args:
            attempts: How many times to try to reconnect. None or 0 means don't
            period: How many seconds apart to try
            disconnect_after_timeouts: How many timeouts in a row mean the link has
                gone, or None for timeouts to never mark it down. Left out, it keeps
                the class's

        Returns:
            This connection

        Raises:
            ValueError: If ``attempts`` is set without ``period``, or
                ``disconnect_after_timeouts`` is less than 1

        """
        if attempts and period is None:
            raise ValueError(
                f"{type(self).__name__} sets reconnect attempts but not reconnect "
                "period"
            )
        timeouts = disconnect_after_timeouts
        if isinstance(timeouts, int) and timeouts < 1:
            raise ValueError(
                f"{type(self).__name__} sets disconnect_after_timeouts to "
                f"{disconnect_after_timeouts}, but it must be at least 1"
            )

        self.reconnect_attempts = attempts
        self.reconnect_period = period
        if not isinstance(timeouts, EllipsisType):
            self.disconnect_after_timeouts = timeouts

        return self

    def __repr__(self) -> str:
        return self._name or type(self).__name__

    @property
    def introspection(self) -> IntrospectionT:
        """The value of the `Introspection` that ``introspect`` returned when the
        framework opened this connection.

        Raises:
            RuntimeError: If the framework hasn't opened this connection yet

        """
        try:
            return self._introspection
        except AttributeError:
            raise RuntimeError(
                f"{type(self).__name__} has no introspection until the framework "
                "has opened it"
            ) from None

    @introspection.setter
    def introspection(self, value: IntrospectionT) -> None:
        if hasattr(self, "_introspection"):
            raise RuntimeError(f"{type(self).__name__} introspection is already set")

        self._introspection = value
        self._introspection_structure = _structure(value)

    def introspection_changed(self, introspection: IntrospectionT) -> bool:
        """Whether an introspection differs from the one this connection was opened
        with, so the controllers built from it are out of date. Called after each
        reconnect.

        By default only fields, keys and list lengths are compared, not values.
        Override it to compare more, e.g. types the device reports as strings.

        Example::

            def introspection_changed(self, introspection: OdinIntrospection) -> bool:
                return introspection.parameters != self.introspection.parameters

        Args:
            introspection: The value from ``introspect`` after the reconnect

        Returns:
            True if the controllers need to be built again

        """
        return _structure(introspection) != self._introspection_structure

    @abstractmethod
    async def connect(self) -> None:
        """Open the link, or raise. Called by the framework before construction."""

    async def introspect(self) -> Introspection[IntrospectionT]:
        """Describe the device. Called by the framework after ``connect``.

        Returns:
            The introspection, whose value is ``None`` if this connection doesn't
            introspect

        """
        return Introspection(cast(IntrospectionT, None))

    @abstractmethod
    async def close(self) -> None:
        """Close the link. Called by the framework on stop, or if build fails."""

    def start_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Run a coroutine for as long as the link is open, such as a loop reading
        what the device sends. The framework cancels it before ``close``. Call
        ``link_lost`` if it finds the link has gone.

        Example::

            async def connect(self) -> None:
                self._stream = await open_stream(...)
                self.start_task(self._read_forever())

        Args:
            coro: The coroutine to run

        Returns:
            The task running it

        """
        # Not as part of a reconnect, even if started by one, so it can't use the
        # link while it's down
        return self._start_task(coro, reconnecting=None)

    def _start_task(
        self, coro: Coroutine[Any, Any, Any], reconnecting: Connection[Any] | None
    ) -> asyncio.Task:
        context = contextvars.copy_context()
        context.run(_reconnecting.set, reconnecting)
        task = asyncio.create_task(coro, context=context)
        try:
            tasks = self._tasks
        except AttributeError:
            tasks = self._tasks = set()
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        task.add_done_callback(_log_task_error)
        return task

    async def stop_tasks(self) -> None:
        """Cancel the tasks from ``start_task`` and wait for them to finish"""
        tasks: set[asyncio.Task] = getattr(self, "_tasks", set())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def link_lost(self, error: BaseException | None = None) -> None:
        """Report that the link has gone, from a callback a library calls, such as
        a subscription's on-disconnect. Safe to call from any thread.

        Example::

            client.on_disconnect = connection.link_lost

        Args:
            error: What went wrong, if known

        Raises:
            RuntimeError: If called from another thread before the framework has
                opened this connection

        """
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = self.state.loop or running
        if loop is None:
            raise RuntimeError(
                f"{type(self).__name__} can't report a lost link before the "
                "framework has opened it"
            )

        if running is not loop:
            # Another thread, which may be running a loop of its own
            loop.call_soon_threadsafe(self.link_lost, error)
        else:
            # Allowed while down, so a loss part way through a reconnect counts
            self._start_task(self._report_link_lost(error), reconnecting=self)

    @disconnect_on(ConnectionError)
    async def _report_link_lost(self, error: BaseException | None) -> None:
        """Raise, so that ``@disconnect_on`` marks this connection down"""
        raise ConnectionError(f"{type(self).__name__} lost its link") from error


def _log_task_error(task: asyncio.Task) -> None:
    """Log a connection task's error, unless it's the link going, which
    ``@disconnect_on`` has already handled"""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None and not isinstance(error, ConnectionError | DisconnectedError):
        logger.opt(exception=error).error("Exception in connection task")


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
