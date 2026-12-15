import asyncio

import pytest
import pytest_asyncio

from fastcs.connections import ConnectionState, DisconnectedError, IPConnection


async def _reply_to_r(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    while line := await reader.readuntil(b"\r\n"):
        if line == b"R?\r\n":
            writer.write(b"5\r\n")
        elif line == b"LONG?\r\n":
            writer.write(b"12345\r\n")
        elif line == b"TAPE?\r\n":
            writer.write(b"*tape:12\r\n*ready\r\n")
        elif line == b"PRESS\r\n":
            # As if a front panel button was pressed, which isn't a reply
            writer.write(b"*manual\r\n")
        await writer.drain()


@pytest_asyncio.fixture
async def connection():
    server = await asyncio.start_server(_reply_to_r, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1)
    await connection.connect()
    yield connection
    await connection.close()
    server.close()


@pytest.mark.asyncio
async def test_query_adds_and_strips_terminator(connection: IPConnection):
    assert await connection.query("R?") == "5"


@pytest.mark.asyncio
async def test_connect_when_connected_raises(connection: IPConnection):
    with pytest.raises(RuntimeError, match="already connected"):
        await connection.connect()

    assert await connection.query("R?") == "5"


@pytest.mark.asyncio
async def test_timeout_fails_only_that_query(connection: IPConnection):
    connection.state = ConnectionState()
    with pytest.raises(TimeoutError):
        await connection.query("NO_REPLY?", timeout=0.05)
    assert connection.state.up

    assert await connection.query("R?") == "5"


@pytest.mark.asyncio
async def test_timeouts_mark_down_when_disconnect_after_timeouts_set(
    connection: IPConnection,
):
    connection.state = ConnectionState()
    connection.set_reconnect(attempts=None, period=None, disconnect_after_timeouts=1)
    with pytest.raises(TimeoutError):
        await connection.query("NO_REPLY?", timeout=0.05)
    assert not connection.state.up


@pytest.mark.asyncio
async def test_stuck_write_times_out(
    connection: IPConnection, monkeypatch: pytest.MonkeyPatch
):
    async def stuck(data: bytes) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(connection, "_write", stuck)
    with pytest.raises(TimeoutError):
        await connection.query("R?", timeout=0.05)


@pytest.mark.asyncio
async def test_query_until_collects_lines_up_to_until(connection: IPConnection):
    lines = await connection.query_until("TAPE?", until="*ready")
    assert lines == ["*tape:12", "*ready"]

    assert await connection.query("R?") == "5"


@pytest.mark.asyncio
async def test_handler_takes_unsolicited_lines(connection: IPConnection):
    handled: asyncio.Queue[str] = asyncio.Queue()
    connection.add_handler("*manual", handled.put)

    await connection.write("PRESS")
    assert await asyncio.wait_for(handled.get(), timeout=1) == "*manual"

    assert await connection.query("R?") == "5"


@pytest.mark.asyncio
async def test_unclaimed_line_goes_to_unexpected(
    connection: IPConnection, monkeypatch: pytest.MonkeyPatch
):
    unexpected: asyncio.Queue[str] = asyncio.Queue()
    monkeypatch.setattr(connection, "unexpected", unexpected.put_nowait)

    await connection.write("PRESS")
    assert await asyncio.wait_for(unexpected.get(), timeout=1) == "*manual"

    assert await connection.query("R?") == "5"


@pytest.mark.asyncio
async def test_connect_fails_if_ping_query_not_answered():
    class SilentDevice(IPConnection):
        ping_query = "NO_REPLY?"

    server = await asyncio.start_server(_reply_to_r, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    answering = IPConnection("127.0.0.1", port, timeout=0.1, ping_query="R?")
    await answering.connect()
    await answering.close()

    silent = SilentDevice("127.0.0.1", port, timeout=0.1)
    with pytest.raises(TimeoutError):
        await silent.connect()
    with pytest.raises(DisconnectedError):
        await silent.write("R=5")

    server.close()


@pytest.mark.asyncio
async def test_ping_query_answered_by_a_handled_line():
    server = await asyncio.start_server(_reply_to_r, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1, ping_query="PRESS")
    handled: asyncio.Queue[str] = asyncio.Queue()
    connection.add_handler("*manual", handled.put)

    await connection.connect()
    assert await asyncio.wait_for(handled.get(), timeout=1) == "*manual"

    await connection.close()
    server.close()


@pytest.mark.asyncio
async def test_write_and_bytes_methods(connection: IPConnection):
    await connection.write("R=5")
    await connection.write_bytes(b"R=6\r\n")
    assert await connection.query_bytes(b"R?\r\n", 3) == b"5\r\n"


@pytest.mark.asyncio
async def test_device_hanging_up_raises_connection_error():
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
async def test_device_closing_an_idle_link_marks_down():
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1)
    connection.state = ConnectionState()
    await connection.connect()

    await asyncio.wait_for(connection.state.wait_down(), timeout=1)

    await connection.close()
    server.close()


@pytest.mark.asyncio
async def test_reply_longer_than_limit_fails_only_that_query():
    server = await asyncio.start_server(_reply_to_r, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1, limit=4)
    await connection.connect()

    with pytest.raises(ValueError, match="longer than 4 bytes"):
        await connection.query("LONG?")
    assert await connection.query("R?") == "5"

    await connection.close()
    server.close()


def test_empty_terminator_raises():
    with pytest.raises(ValueError, match="terminator must not be empty"):
        IPConnection("127.0.0.1", 0, terminator="")
