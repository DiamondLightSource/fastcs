import asyncio
import socket

import pytest

from fastcs.connections import ConnectionState, DisconnectedError, IPConnection


async def _reply_to_r(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    r = b"5"
    while line := await reader.readuntil(b"\r\n"):
        if line.startswith(b"R="):
            r = line[2:-2]
        elif line == b"R?\r\n":
            writer.write(r + b"\r\n")
        await writer.drain()


@pytest.mark.asyncio
async def test_ip_connection():
    server = await asyncio.start_server(_reply_to_r, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1, ping_query="R?")
    connection.state = ConnectionState()
    await connection.connect()

    await connection.write("R=7")
    assert await connection.query("R?") == "7"
    await connection.write_bytes(b"R=8\r\n")
    assert await connection.query_bytes(b"R?\r\n", 3) == b"8\r\n"

    await connection.close()
    await connection.connect()  # Opens a new link, as on a reconnect
    assert await connection.query("R?") == "5"
    assert connection.state.up

    await connection.close()
    server.close()


@pytest.mark.asyncio
async def test_device_hanging_up_marks_down():
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        await reader.readuntil(b"\r\n")
        writer.write(b"partial")
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1)
    connection.state = ConnectionState()
    await connection.connect()

    with pytest.raises(ConnectionError, match="closed the link"):
        await connection.query("R?")
    assert not connection.state.up
    with pytest.raises(DisconnectedError):
        await connection.write("R=5")

    await connection.close()
    server.close()


@pytest.mark.asyncio
async def test_connect_to_closed_port_raises():
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]

    with pytest.raises(OSError):
        await IPConnection("127.0.0.1", port, timeout=0.1).connect()
