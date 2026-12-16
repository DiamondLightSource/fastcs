import os
import threading
import time

import pytest

from fastcs.connections import ConnectionState, DisconnectedError, SerialConnection


def _reply_to_r(device: int):
    r = b"5"
    buffer = b""
    while True:
        try:
            buffer += os.read(device, 1024)
        except OSError:
            return

        while b"\r\n" in buffer:
            line, buffer = buffer.split(b"\r\n", 1)
            if line.startswith(b"R="):
                r = line[2:]
            elif line == b"R?":
                os.write(device, r + b"\r\n")


@pytest.mark.asyncio
async def test_serial_connection():
    device, port = os.openpty()
    threading.Thread(target=_reply_to_r, args=(device,), daemon=True).start()
    connection = SerialConnection(os.ttyname(port), timeout=0.1, ping_query="R?")
    connection.state = ConnectionState()
    await connection.connect()

    await connection.write("R=7")
    assert await connection.query("R?") == "7"
    await connection.write_bytes(b"R=8\r\n")
    assert await connection.query_bytes(b"R?\r\n", 3) == b"8\r\n"

    await connection.close()
    await connection.connect()  # Reopens the port, as on a reconnect
    assert await connection.query("R?") == "8"
    assert connection.state.up

    await connection.close()
    os.close(port)
    os.close(device)


@pytest.mark.asyncio
async def test_device_hanging_up_marks_down():
    def hang_up(device: int):
        os.read(device, 1024)
        os.write(device, b"partial")
        time.sleep(0.05)
        os.close(device)

    device, port = os.openpty()
    threading.Thread(target=hang_up, args=(device,), daemon=True).start()
    connection = SerialConnection(os.ttyname(port), timeout=1)
    connection.state = ConnectionState()
    await connection.connect()

    with pytest.raises(OSError) as error:
        await connection.query("R?")
    assert not isinstance(error.value, TimeoutError)
    assert not connection.state.up
    with pytest.raises(DisconnectedError):
        await connection.write("R=5")

    await connection.close()
    os.close(port)


@pytest.mark.asyncio
async def test_missing_port_raises():
    with pytest.raises(OSError, match="could not open port"):
        await SerialConnection("/dev/no-such-port").connect()


@pytest.mark.asyncio
async def test_port_held_by_another_connection_raises():
    device, port = os.openpty()
    holder = SerialConnection(os.ttyname(port))
    await holder.connect()

    with pytest.raises(OSError):  # The message depends on the backend
        await SerialConnection(os.ttyname(port)).connect()

    await holder.close()
    os.close(port)
    os.close(device)
