import asyncio


class DisconnectedError(Exception):
    """Raised when using a connection whose link is down or closed"""


class ConnectionState:
    """Whether a connection's link is up, changed by ``@disconnect_on`` and the
    framework."""

    def __init__(self) -> None:
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._up = asyncio.Event()
        self._up.set()
        self._down = asyncio.Event()
        self._timeouts = 0
        self._downs = 0

    @property
    def up(self) -> bool:
        """Whether the link is up"""
        return self._up.is_set()

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """The loop it was made on, which ``link_lost`` reports to from other
        threads"""
        return self._loop

    @property
    def downs(self) -> int:
        """How many times it has been marked down, so a reconnect can tell if the
        link went again"""
        return self._downs

    def mark_down(self) -> None:
        """Mark the link down, waking anything waiting for that"""
        self._downs += 1
        self._up.clear()
        self._down.set()

    def mark_up(self) -> None:
        """Mark the link up, waking anything waiting for that"""
        self._timeouts = 0
        self._down.clear()
        self._up.set()

    def count_timeout(self) -> int:
        """Count a timeout from a ``@disconnect_on`` method.

        Returns:
            How many timeouts there have been in a row

        """
        self._timeouts += 1
        return self._timeouts

    def reset_timeouts(self) -> None:
        """Start counting timeouts again, after a ``@disconnect_on`` method works"""
        self._timeouts = 0

    async def wait_down(self) -> None:
        """Wait until the link is marked down"""
        await self._down.wait()

    async def wait_up(self) -> None:
        """Wait until the link is marked up"""
        await self._up.wait()


class _InertConnectionState(ConnectionState):
    """The state of a connection the framework hasn't opened, which is always up"""

    def mark_down(self) -> None:
        pass

    def count_timeout(self) -> int:
        return 0  # Shared by every unopened connection, so it doesn't count
