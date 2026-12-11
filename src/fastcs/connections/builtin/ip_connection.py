import asyncio

from fastcs.connections.builtin.stream_connection import StreamConnection
from fastcs.connections.introspection import IntrospectionT


class IPConnection(StreamConnection[IntrospectionT]):
    """A TCP link to a device that exchanges terminated messages.

    Disconnects on:
        ConnectionError: If the link fails or the device closes it. A query that
            times out only fails that query

    Args:
        ip: The address to connect to
        port: The port to connect to
        terminator: Added to the end of each message, and marks the end of each reply
        encoding: The text encoding of messages and replies
        timeout: Seconds to wait to connect, or for each reply
        limit: Most bytes a reply can have, not counting its terminator
        ping_query: Sent once the link is open, to check the device answers, or
            None to use the class's ``ping_query``

    Raises:
        ValueError: If ``terminator`` is empty

    """

    # Long enough to ride out a device being power cycled
    reconnect_attempts = 30
    reconnect_period = 2.0

    def __init__(
        self,
        ip: str,
        port: int,
        terminator: str = "\r\n",
        encoding: str = "utf-8",
        timeout: float = 5.0,
        limit: int = 2**16,
        ping_query: str | None = None,
    ):
        super().__init__(terminator, encoding, timeout, limit, ping_query)
        self.ip = ip
        self.port = port
        self._streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None

    @property
    def address(self) -> str:
        return f"{self.ip}:{self.port}"

    async def _open(self) -> None:
        """Open the TCP link.

        Raises:
            OSError: If the device can't be reached
            TimeoutError: If opening takes longer than ``timeout``

        """
        async with asyncio.timeout(self.timeout):
            self._streams = await asyncio.open_connection(self.ip, self.port)

    async def _read(self) -> bytes:
        assert self._streams is not None
        reader, _ = self._streams
        try:
            return await reader.read(self.limit)
        except OSError as e:
            raise ConnectionError(f"{self.address} failed") from e

    async def _write(self, data: bytes) -> None:
        assert self._streams is not None
        _, writer = self._streams
        try:
            writer.write(data)
            await writer.drain()
        except OSError as e:
            raise ConnectionError(f"{self.address} failed") from e

    async def _close(self) -> None:
        streams, self._streams = self._streams, None
        if streams is not None:
            streams[1].close()
