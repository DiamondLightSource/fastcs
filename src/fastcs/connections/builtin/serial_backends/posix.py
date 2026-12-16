import asyncio
import contextlib
import fcntl
import os
import termios
import tty

_BYTESIZES = {5: termios.CS5, 6: termios.CS6, 7: termios.CS7, 8: termios.CS8}
_PARITIES = ("N", "E", "O", "M", "S")
# Linux's mark/space parity flag, which the termios module doesn't define
_CMSPAR = 0o10000000000


async def open_serial_connection(
    *,
    url: str,
    baudrate: int = 9600,
    bytesize: int = 8,
    parity: str = "N",
    stopbits: int = 1,
    rtscts: bool = False,
    xonxoff: bool = False,
    exclusive: bool = False,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open a serial port as an asyncio stream pair, with the signature of
    ``oxiserial.aio.open_serial_connection``. Closing the writer closes the port.

    Args:
        url: The serial port's device, e.g. ``/dev/ttyUSB0``
        baudrate: The baud rate, one of the standard rates
        bytesize: The number of data bits in each byte, 5 to 8
        parity: The parity check: ``N``, ``E``, ``O``, ``M`` or ``S`` for none, even,
            odd, mark or space
        stopbits: The number of stop bits, 1 or 2
        rtscts: Whether to use RTS/CTS hardware flow control
        xonxoff: Whether to use XON/XOFF software flow control
        exclusive: Whether to lock the port, so no other process can open it

    Returns:
        A reader and writer for the port

    Raises:
        OSError: If the port can't be opened or configured, or another process has
            locked it
        ValueError: If a setting isn't supported

    """
    try:
        fd = os.open(url, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as e:
        raise OSError(e.errno, f"could not open port {url}: {e.strerror}") from e

    try:
        if exclusive:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise OSError(e.errno, f"could not exclusively lock {url}") from e
            fcntl.ioctl(fd, termios.TIOCEXCL)  # Later opens fail, as with oxiserial
        _configure(fd, baudrate, bytesize, parity, stopbits, rtscts, xonxoff)
        return await _streams(fd)
    except BaseException:
        os.close(fd)
        raise


def _configure(
    fd: int,
    baudrate: int,
    bytesize: int,
    parity: str,
    stopbits: int,
    rtscts: bool,
    xonxoff: bool,
) -> None:
    tty.setraw(fd)
    attrs = termios.tcgetattr(fd)
    attrs = _attrs(attrs, baudrate, bytesize, parity, stopbits, rtscts, xonxoff)
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)


def _attrs(
    attrs: list,
    baudrate: int,
    bytesize: int,
    parity: str,
    stopbits: int,
    rtscts: bool,
    xonxoff: bool,
) -> list:
    """The termios attributes for the settings, changing only the flags they own"""
    speed = getattr(termios, f"B{baudrate}", None)
    if speed is None:
        raise ValueError(f"Baud rate {baudrate} isn't a standard rate")
    if bytesize not in _BYTESIZES or parity not in _PARITIES or stopbits not in (1, 2):
        raise ValueError(
            f"Unsupported bytesize {bytesize}, parity {parity!r} or stopbits {stopbits}"
        )

    iflag, oflag, cflag, lflag, _, _, cc = attrs
    cflag &= ~(
        termios.CSIZE | termios.PARENB | termios.PARODD | termios.CSTOPB | _CMSPAR
    )
    cflag |= _BYTESIZES[bytesize] | termios.CLOCAL | termios.CREAD
    if parity != "N":
        cflag |= termios.PARENB
    if parity in ("O", "M"):
        cflag |= termios.PARODD
    if parity in ("M", "S"):
        cflag |= _CMSPAR
    if stopbits == 2:
        cflag |= termios.CSTOPB
    cflag = cflag | termios.CRTSCTS if rtscts else cflag & ~termios.CRTSCTS
    flow = termios.IXON | termios.IXOFF
    iflag = iflag | flow if xonxoff else iflag & ~(flow | termios.IXANY)
    return [iflag, oflag, cflag, lflag, speed, speed, cc]


async def _streams(fd: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Watch the port with the event loop, reading and writing on their own copies
    of its file descriptor so each can close its own"""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    read_transport, read_protocol = await loop.connect_read_pipe(
        lambda: _ReadProtocol(reader, fd), os.fdopen(fd, "rb", buffering=0)
    )
    write_file = os.fdopen(os.dup(fd), "wb", buffering=0)
    transport, protocol = await loop.connect_write_pipe(
        lambda: _WriteProtocol(read_transport, read_protocol), write_file
    )
    return reader, asyncio.StreamWriter(transport, protocol, reader, loop)


class _ReadProtocol(asyncio.StreamReaderProtocol):
    """Feeds the reader, and says when reading has stopped and its copy is closed"""

    def __init__(self, reader: asyncio.StreamReader, fd: int) -> None:
        super().__init__(reader)
        self.closed = asyncio.get_running_loop().create_future()
        self._fd = fd

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        with contextlib.suppress(OSError):  # Before the transport closes its copy
            fcntl.ioctl(self._fd, termios.TIOCNXCL)
        if not self.closed.done():
            self.closed.set_result(None)


class _WriteProtocol(asyncio.streams.FlowControlMixin):
    """Closes the reading side when the writer closes, and has ``wait_closed`` wait
    for it, so the writer owns the port"""

    def __init__(
        self,
        read_transport: asyncio.BaseTransport,
        read_protocol: _ReadProtocol,
    ) -> None:
        super().__init__()
        self._read_transport = read_transport
        self._read_protocol = read_protocol

    def connection_lost(self, exc: Exception | None) -> None:
        super().connection_lost(exc)
        self._read_transport.close()

    def _get_close_waiter(self, stream: asyncio.StreamWriter) -> asyncio.Future:
        # What StreamWriter.wait_closed awaits: the port is closed once reading is
        return self._read_protocol.closed
