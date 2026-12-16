import asyncio
import os
import termios

import pytest

from fastcs.connections.builtin.serial_backends.posix import (
    _CMSPAR,
    _attrs,
    open_serial_connection,
)


@pytest.fixture
def pty():
    device, port = os.openpty()
    yield device, os.ttyname(port)
    os.close(port)
    os.close(device)


@pytest.mark.asyncio
async def test_posix_backend(pty: tuple[int, str]):
    device, port = pty
    reader, writer = await open_serial_connection(url=port, exclusive=True)

    writer.write(b"R?\r\n")
    await writer.drain()
    assert os.read(device, 64) == b"R?\r\n"
    os.write(device, b"5\r\n")
    assert await asyncio.wait_for(reader.readuntil(b"\r\n"), timeout=1) == b"5\r\n"

    writer.close()
    await writer.wait_closed()
    _, writer = await open_serial_connection(url=port, exclusive=True)  # Unlocked
    writer.close()
    await writer.wait_closed()


def test_settings_set_their_termios_flags():
    iflag, _, cflag, _, ispeed, ospeed, _ = _attrs(
        [termios.IXANY, 0, termios.CS8, 0, 0, 0, []],
        baudrate=9600,
        bytesize=7,
        parity="M",
        stopbits=2,
        rtscts=True,
        xonxoff=True,
    )

    assert (ispeed, ospeed) == (termios.B9600, termios.B9600)
    assert cflag & termios.CSIZE == termios.CS7
    for flag in (termios.PARENB, termios.PARODD, _CMSPAR, termios.CSTOPB):
        assert cflag & flag
    assert cflag & termios.CRTSCTS
    assert iflag & termios.IXON and iflag & termios.IXOFF


@pytest.mark.asyncio
async def test_non_standard_baud_rate_raises(pty: tuple[int, str]):
    _, port = pty
    with pytest.raises(ValueError, match="250000 isn't a standard rate"):
        await open_serial_connection(url=port, baudrate=250000)
