import asyncio
import contextlib
from typing import Literal

from fastcs.connections.builtin.serial_backends import open_serial_connection
from fastcs.connections.builtin.stream_connection import StreamConnection
from fastcs.connections.introspection import IntrospectionT


class SerialConnection(StreamConnection[IntrospectionT]):
    """A serial link to a device that exchanges terminated messages.

    Disconnects on:
        OSError: If the port fails, such as an unplugged adapter
        TimeoutError: Once there have been ``disconnect_after_timeouts`` in a row.
            None by default, so a query that times out only fails that query

    Args:
        port: The serial port to open
        baud: The baud rate
        bytesize: The number of data bits in each byte
        parity: The parity check: none, even, odd, mark or space
        stopbits: The number of stop bits
        rtscts: Whether to use RTS/CTS hardware flow control
        xonxoff: Whether to use XON/XOFF software flow control
        terminator: Added to the end of each message, and marks the end of each reply
        encoding: The text encoding of messages and replies
        timeout: Seconds to wait for each exchange, including a write held up by
            flow control
        limit: Most bytes a reply can have, not counting its terminator
        ping_query: Sent once the port is open, to check the device answers, or
            None to use the class's ``ping_query``

    Raises:
        ValueError: If ``terminator`` is empty

    """

    reconnect_attempts = 10
    reconnect_period = 1.0

    def __init__(
        self,
        port: str,
        baud: int = 115200,
        bytesize: Literal[5, 6, 7, 8] = 8,
        parity: Literal["N", "E", "O", "M", "S"] = "N",
        stopbits: Literal[1, 2] = 1,
        rtscts: bool = False,
        xonxoff: bool = False,
        terminator: str = "\r\n",
        encoding: str = "utf-8",
        timeout: float = 5.0,
        limit: int = 2**16,
        ping_query: str | None = None,
    ):
        super().__init__(terminator, encoding, timeout, limit, ping_query)
        self.port = port
        self.baud = baud
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self.rtscts = rtscts
        self.xonxoff = xonxoff
        self._streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None

    @property
    def address(self) -> str:
        return self.port

    async def _open(self) -> None:
        """Open the serial port.

        Raises:
            OSError: If the port can't be opened, or another process holds it
            ValueError: If a setting isn't supported, such as a non-standard baud rate

        """
        self._streams = await open_serial_connection(
            url=self.port,
            baudrate=self.baud,
            bytesize=self.bytesize,
            parity=self.parity,
            stopbits=self.stopbits,
            rtscts=self.rtscts,
            xonxoff=self.xonxoff,
            exclusive=True,
        )

    async def _read(self) -> bytes:
        assert self._streams is not None
        reader, _ = self._streams
        return await reader.read(self.limit)

    async def _write(self, data: bytes) -> None:
        assert self._streams is not None
        _, writer = self._streams
        writer.write(data)
        await writer.drain()

    async def _close(self) -> None:
        streams, self._streams = self._streams, None
        if streams is not None:
            streams[1].close()
            with contextlib.suppress(OSError):  # Already reported if the port failed
                await streams[1].wait_closed()
