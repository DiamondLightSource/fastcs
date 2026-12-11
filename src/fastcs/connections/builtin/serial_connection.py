from typing import Literal

import aioserial
import serial

from fastcs.connections.builtin.stream_connection import StreamConnection
from fastcs.connections.introspection import IntrospectionT


class SerialConnection(StreamConnection[IntrospectionT]):
    """A serial link to a device that exchanges terminated messages.

    Disconnects on:
        ConnectionError: If the port fails, such as an unplugged adapter, or a write
            is held up by flow control for longer than ``timeout``. A query that
            times out waiting for its reply only fails that query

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

    # Reopening a local port is quick, and one gone for longer needs a person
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
        self._serial: aioserial.AioSerial | None = None

    @property
    def address(self) -> str:
        return self.port

    async def _open(self) -> None:
        """Open the serial port.

        Raises:
            serial.SerialException: If the port can't be opened, or another process
                holds it

        """
        self._serial = aioserial.AioSerial(
            port=self.port,
            baudrate=self.baud,
            bytesize=self.bytesize,
            parity=self.parity,
            stopbits=self.stopbits,
            rtscts=self.rtscts,
            xonxoff=self.xonxoff,
            # So a write held up by flow control can't block its thread for ever
            write_timeout=self.timeout,
            exclusive=True,
        )

    async def _read(self) -> bytes:
        assert self._serial is not None
        try:
            # Wait for one byte, then take whatever else has arrived with it
            data = await self._serial.read_async(1)
            return data + self._serial.read(self._serial.in_waiting)
        except serial.SerialException as e:
            raise ConnectionError(f"{self.port} failed") from e

    async def _write(self, data: bytes) -> None:
        assert self._serial is not None
        try:
            await self._serial.write_async(data)
        except serial.SerialException as e:
            raise ConnectionError(f"{self.port} failed") from e

    async def _close(self) -> None:
        port, self._serial = self._serial, None
        if port is not None:
            # Also ends a read waiting in its thread
            port.close()
