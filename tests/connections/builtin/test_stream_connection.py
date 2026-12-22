import asyncio

import pytest
import pytest_asyncio

from fastcs.connections import ConnectionState, DisconnectedError, IPConnection
from fastcs.connections.builtin.stream_connection import _LineBuffer
from fastcs.connections.disconnect_on import _reconnecting


async def _peeler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while line := await reader.readuntil(b"\r\n"):
            match line.strip():
                case b"*stat":
                    writer.write(b"*ready\r\n")
                case b"tapeleft":
                    writer.write(b"*tape:12,40\r\n*ready:00,00,00\r\n")
                case b"xpeel:41":
                    # Busy for longer than the default timeout, and someone presses
                    # the front panel part way through
                    writer.write(b"*ack\r\n*manual\r\n")
                    await writer.drain()
                    await asyncio.sleep(0.2)
                    writer.write(b"*ready:00,00,00\r\n")
                case b"cut":
                    writer.write(b"*tape:12")  # Never finished
                case b"reset":
                    writer.write(b"*poweron\r\n")
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        writer.close()


class PeelerConnection(IPConnection):
    ping_query = "*stat"

    def __init__(self, ip: str, port: int):
        super().__init__(ip, port, timeout=0.1)
        self.manual: asyncio.Queue[str] = asyncio.Queue()
        self.unclaimed: asyncio.Queue[str] = asyncio.Queue()
        self.add_handler("*manual", self.manual.put)

    def unexpected(self, line: str) -> None:
        self.unclaimed.put_nowait(line)


@pytest_asyncio.fixture
async def port():
    server = await asyncio.start_server(_peeler, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    server.close()


@pytest_asyncio.fixture
async def connection(port: int):
    connection = IPConnection("127.0.0.1", port, timeout=0.1)
    connection.state = ConnectionState()
    await connection.connect()
    yield connection
    await connection.close()


@pytest.mark.asyncio
async def test_peeler_connection(port: int):
    connection = PeelerConnection("127.0.0.1", port)
    connection.state = ConnectionState()
    await connection.connect()

    async with asyncio.timeout(2):
        tape = await connection.query_until("tapeleft", until="*ready")
        assert tape == ["*tape:12,40", "*ready:00,00,00"]

        peel = await connection.query_until("xpeel:41", until="*ready", timeout=1)
        assert peel == ["*ack", "*ready:00,00,00"]
        assert await connection.manual.get() == "*manual"

        await connection.write("reset")
        assert await connection.unclaimed.get() == "*poweron"

    assert connection.state.up
    await connection.close()


@pytest.mark.asyncio
async def test_connect_when_connected_raises(connection: IPConnection):
    with pytest.raises(RuntimeError, match="already connected"):
        await connection.connect()

    assert await connection.query("*stat") == "*ready"


@pytest.mark.asyncio
async def test_connect_fails_if_ping_query_not_answered(port: int):
    connection = IPConnection("127.0.0.1", port, timeout=0.1, ping_query="silent")
    with pytest.raises(TimeoutError):
        await connection.connect()
    with pytest.raises(DisconnectedError):
        await connection.write("*stat")


@pytest.mark.asyncio
async def test_ping_query_answered_by_a_handled_line(port: int):
    connection = IPConnection("127.0.0.1", port, timeout=0.1, ping_query="reset")
    handled: asyncio.Queue[str] = asyncio.Queue()
    connection.add_handler("*poweron", handled.put)

    await connection.connect()
    assert await asyncio.wait_for(handled.get(), timeout=1) == "*poweron"

    await connection.close()


@pytest.mark.asyncio
async def test_timeout_fails_only_that_query(connection: IPConnection):
    with pytest.raises(TimeoutError):
        await connection.query("silent", timeout=0.05)
    assert connection.state.up

    assert await connection.query("*stat") == "*ready"


@pytest.mark.asyncio
async def test_timeouts_mark_down_when_disconnect_after_timeouts_set(
    connection: IPConnection,
):
    connection.set_reconnect(attempts=None, period=None, disconnect_after_timeouts=1)
    with pytest.raises(TimeoutError):
        await connection.query("silent", timeout=0.05)
    assert not connection.state.up


@pytest.mark.asyncio
async def test_call_queued_behind_a_timeout_that_marks_down_is_not_sent(
    connection: IPConnection,
):
    connection.set_reconnect(attempts=None, period=None, disconnect_after_timeouts=1)
    silent = asyncio.create_task(connection.query("silent", timeout=0.05))
    async with asyncio.timeout(1):
        while connection._pending is None:
            await asyncio.sleep(0)
    queued = asyncio.create_task(connection.write("reset"))

    with pytest.raises(TimeoutError):
        await silent
    with pytest.raises(DisconnectedError):
        await queued
    assert connection.state.downs == 1


@pytest.mark.asyncio
async def test_unfinished_reply_is_not_joined_to_the_next(connection: IPConnection):
    with pytest.raises(TimeoutError):
        await connection.query("cut", timeout=0.05)

    assert await connection.query("*stat") == "*ready"


@pytest.mark.asyncio
async def test_stuck_write_times_out(
    connection: IPConnection, monkeypatch: pytest.MonkeyPatch
):
    async def stuck(data: bytes) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(connection, "_write", stuck)
    with pytest.raises(TimeoutError):
        await connection.query("*stat", timeout=0.05)

    monkeypatch.undo()  # The link is free for the next query
    assert await connection.query("*stat") == "*ready"


@pytest.mark.asyncio
async def test_reply_longer_than_limit_fails_only_that_query(port: int):
    connection = IPConnection("127.0.0.1", port, timeout=0.1, limit=6)
    await connection.connect()

    with pytest.raises(ValueError, match="longer than 6 bytes"):
        await connection.query("reset")  # "*poweron"
    assert await connection.query("*stat") == "*ready"

    await connection.close()


@pytest.mark.asyncio
async def test_device_closing_an_idle_link_marks_down_and_connect_reopens():
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connection = IPConnection("127.0.0.1", port, timeout=0.1)
    connection.state = ConnectionState()
    await connection.connect()

    await asyncio.wait_for(connection.state.wait_down(), timeout=1)
    await connection.connect()  # Reopens without close, though the state stays down

    await connection.close()
    server.close()


@pytest.mark.asyncio
async def test_reader_failing_on_a_bug_marks_down(connection: IPConnection):
    def not_async(line: str) -> None: ...

    connection.add_handler("*poweron", not_async)  # pyright: ignore[reportArgumentType]
    await connection.write("reset")

    await asyncio.wait_for(connection.state.wait_down(), timeout=1)


@pytest.mark.asyncio
async def test_bad_encoding_raises_before_opening(port: int):
    connection = IPConnection("127.0.0.1", port, encoding="no-such-codec")
    with pytest.raises(LookupError):
        await connection.connect()
    assert connection._streams is None


@pytest.mark.asyncio
async def test_concurrent_queries_get_their_own_replies(connection: IPConnection):
    stat, tape = await asyncio.gather(
        connection.query("*stat"), connection.query_until("tapeleft", until="*ready")
    )
    assert stat == "*ready"
    assert tape == ["*tape:12,40", "*ready:00,00,00"]


@pytest.mark.asyncio
async def test_handler_can_query(connection: IPConnection):
    replies: asyncio.Queue[str] = asyncio.Queue()

    async def on_poweron(line: str) -> None:
        await replies.put(await connection.query("*stat"))

    connection.add_handler("*poweron", on_poweron)
    await connection.write("reset")
    assert await asyncio.wait_for(replies.get(), timeout=1) == "*ready"


@pytest.mark.asyncio
async def test_handler_can_close_its_connection(connection: IPConnection):
    closed = asyncio.Event()

    async def on_poweron(line: str) -> None:
        await connection.close()
        closed.set()

    connection.add_handler("*poweron", on_poweron)
    await connection.write("reset")
    await asyncio.wait_for(closed.wait(), timeout=1)
    assert connection._streams is None


@pytest.mark.asyncio
async def test_handler_querying_while_down_is_logged(
    port: int, loguru_caplog: pytest.LogCaptureFixture
):
    connection = IPConnection("127.0.0.1", port, timeout=0.1, ping_query="reset")
    connection.state = ConnectionState()
    connection.state.mark_down()  # As during a reconnect

    async def on_poweron(line: str) -> None:
        await connection.query("*stat")

    connection.add_handler("*poweron", on_poweron)
    token = _reconnecting.set(connection)
    await connection.connect()
    _reconnecting.reset(token)
    async with asyncio.timeout(1):
        while "used the link while it was down" not in loguru_caplog.text:
            await asyncio.sleep(0.01)

    await connection.close()


@pytest.mark.asyncio
async def test_query_until_takes_its_last_line_before_a_handler(
    connection: IPConnection,
):
    handled: asyncio.Queue[str] = asyncio.Queue()
    connection.add_handler("*ready", handled.put)

    tape = await connection.query_until("tapeleft", until="*ready")
    assert tape == ["*tape:12,40", "*ready:00,00,00"]
    assert handled.empty()


@pytest.mark.asyncio
async def test_close_fails_waiting_and_queued_queries_before_returning(
    connection: IPConnection,
):
    waiting = asyncio.create_task(connection.query("silent", timeout=5))
    queued = asyncio.create_task(connection.query("silent", timeout=5))
    async with asyncio.timeout(1):
        while connection._pending is None:
            await asyncio.sleep(0)

    await connection.close()
    assert waiting.done() and queued.done()
    for query in (waiting, queued):
        with pytest.raises(DisconnectedError):
            await query


@pytest.mark.asyncio
async def test_unexpected_raising_does_not_stop_the_reader(
    connection: IPConnection, monkeypatch: pytest.MonkeyPatch
):
    called = asyncio.Event()

    def broken(line: str) -> None:
        called.set()
        raise RuntimeError("broken")

    monkeypatch.setattr(connection, "unexpected", broken)
    await connection.write("reset")
    await asyncio.wait_for(called.wait(), timeout=1)

    assert await connection.query("*stat") == "*ready"


@pytest.mark.asyncio
async def test_negative_query_bytes_size_raises(connection: IPConnection):
    with pytest.raises(ValueError, match="must not be negative"):
        await connection.query_bytes(b"*stat\r\n", size=-1)


def test_empty_terminator_raises():
    with pytest.raises(ValueError, match="terminator must not be empty"):
        IPConnection("127.0.0.1", 0, terminator="")


def test_line_buffer_splits_lines_across_chunks():
    buffer = _LineBuffer(b"\r\n", limit=4)

    buffer.feed(b"ABCD\r")  # Exactly the limit, with half a terminator
    assert buffer.next_line() is None
    buffer.feed(b"\nEF\r\n")
    assert buffer.next_line() == b"ABCD"
    assert buffer.next_line() == b"EF"
    assert buffer.next_line() is None


def test_line_buffer_discards_overlong_line_and_keeps_the_next():
    buffer = _LineBuffer(b"\r\n", limit=4)

    buffer.feed(b"ABCDEFG\r")
    with pytest.raises(ValueError, match="longer than 4 bytes"):
        buffer.next_line()
    assert buffer.next_line() is None
    buffer.feed(b"\nOK\r\n")
    assert buffer.next_line() == b"OK"
