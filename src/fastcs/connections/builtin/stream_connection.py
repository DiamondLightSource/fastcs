import asyncio
import contextlib
from abc import abstractmethod
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from fastcs.connections.connection import Connection
from fastcs.connections.disconnect_on import _check_up, disconnect_on
from fastcs.connections.introspection import IntrospectionT
from fastcs.connections.state import DisconnectedError
from fastcs.logging import logger
from fastcs.tracer import Tracer

Handler = Callable[[str], Coroutine[Any, Any, None]]


class _LineBuffer:
    """Splits the bytes read from a link into replies, without doing any IO"""

    def __init__(self, terminator: bytes, limit: int) -> None:
        self._terminator = terminator
        self._limit = limit
        self._buffer = bytearray()
        self._discarding = False

    def feed(self, data: bytes) -> None:
        """Add bytes, to be taken by ``next_line`` or ``next_bytes``"""
        self._buffer += data

    def next_line(self) -> bytes | None:
        """The next whole line, without its terminator, or None if there isn't one

        Raises:
            ValueError: If the line is longer than ``limit``, which is discarded

        """
        while True:
            end = self._buffer.find(self._terminator)
            if end < 0:
                # The end may be the start of a terminator the next chunk finishes
                partial = len(self._terminator) - 1
                if not self._discarding and len(self._buffer) - partial > self._limit:
                    self._discarding = True
                    raise ValueError(f"Reply is longer than {self._limit} bytes")
                if self._discarding:
                    del self._buffer[: max(0, len(self._buffer) - partial)]
                return None

            line = bytes(self._buffer[:end])
            del self._buffer[: end + len(self._terminator)]
            if self._discarding:
                self._discarding = False
                continue
            if len(line) > self._limit:
                raise ValueError(f"Reply is longer than {self._limit} bytes")
            return line

    def clear(self) -> None:
        """Drop any part of a reply that hasn't been taken"""
        self._buffer.clear()
        self._discarding = False

    def next_bytes(self, size: int) -> bytes | None:
        """The next ``size`` bytes, or None if fewer have arrived"""
        if len(self._buffer) < size:
            return None

        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data


@dataclass
class _PendingReply:
    """The reply a query is waiting for"""

    future: asyncio.Future = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    # Read a fixed number of bytes instead of lines
    size: int | None = None
    # Collect lines until one starts with this, instead of taking one line
    until: str | None = None
    # Take the first line, even one a handler takes, as for a ping
    any_line: bool = False
    lines: list[str] = field(default_factory=list)

    def ends_on(self, line: str) -> bool:
        """Whether ``line`` is the last line of this reply, for ``query_until``"""
        return self.until is not None and line.startswith(self.until)


class StreamConnection(Connection[IntrospectionT], Tracer):
    """A link to a device that exchanges terminated messages over a byte stream,
    read by a task that sends each line to a handler, the waiting query, or
    ``unexpected``. A new kind of link subclasses it and implements ``address`` and
    ``_open``, which returns the link as an asyncio stream pair.

    Disconnects on:
        OSError: If the link fails or the device closes it, even with no query
            waiting
        TimeoutError: Once there have been ``disconnect_after_timeouts`` in a row.
            None by default, so a query that times out only fails that query

    Args:
        terminator: Added to the end of each message, and marks the end of each reply
        encoding: The text encoding of messages and replies
        timeout: Seconds to wait for each reply, unless a query gives its own
        limit: Most bytes a reply can have, not counting its terminator
        ping_query: Sent once the link is open, to check the device answers. Any line
            back counts, or None to use the class's ``ping_query``

    Raises:
        ValueError: If ``terminator`` is empty

    """

    # Sent on connect to check the device answers, e.g. "*IDN?"; any line back counts
    ping_query: str | None = None

    # A busy device may just be silent, so a timeout only fails that query
    disconnect_after_timeouts = None

    def __init__(
        self,
        terminator: str = "\r\n",
        encoding: str = "utf-8",
        timeout: float = 5.0,
        limit: int = 2**16,
        ping_query: str | None = None,
    ) -> None:
        if not terminator:
            raise ValueError("terminator must not be empty")

        super().__init__()
        self.terminator = terminator
        self.encoding = encoding
        self.timeout = timeout
        self.limit = limit
        if ping_query is not None:
            self.ping_query = ping_query

        self._handlers: list[tuple[str, Handler]] = []
        self._reader: asyncio.Task | None = None
        self._pending: _PendingReply | None = None
        self._lock = asyncio.Lock()
        self._streams: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None

    @property
    @abstractmethod
    def address(self) -> str:
        """Where the link goes, for messages, e.g. ``10.0.0.5:4000``"""

    @abstractmethod
    async def _open(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Open the link.

        Returns:
            A reader and writer for the link, where closing the writer closes it

        """

    async def connect(self) -> None:
        """Open the link and start reading, then send ``ping_query``, if set.

        Raises:
            RuntimeError: If the link is already open
            OSError: If the link can't be opened, such as an unreachable device or a
                missing serial port, or it fails while waiting for ``ping_query``
            TimeoutError: If nothing comes back from ``ping_query`` within
                ``timeout``, or opening a TCP link takes longer
            ValueError: If the reply to ``ping_query`` is longer than ``limit`` or
                can't be decoded
            LookupError: If ``encoding`` isn't a known encoding

        """
        if self._reader is not None and self._reader.done():
            await self.close()  # The link was lost but not closed

        async with self._lock:
            if self._reader is not None:
                raise RuntimeError(f"{self.address} is already connected")

            # Before opening, so a bad encoding doesn't leave the link open
            buffer = _LineBuffer(self.terminator.encode(self.encoding), self.limit)
            self._streams = await self._open()
            self._buffer = buffer
            self._reader = self.start_task(self._read_forever())

        if self.ping_query is not None:
            try:
                ping = self._encode(self.ping_query)
                await self._exchange(ping, _PendingReply(any_line=True))
            except BaseException:
                await self.close()
                raise

    async def close(self) -> None:
        """Stop reading and close the link, if it's open"""
        self._reader = None
        await self.stop_tasks()

        self._reject_pending(DisconnectedError(f"{self.address} is not connected"))
        async with self._lock:  # So calls in flight or queued fail before it returns
            pass
        await self._close()

    def unexpected(self, line: str) -> None:
        """Called with a line that no handler or query claims. Override to do more
        than log it.

        Args:
            line: The line, without its terminator

        """
        logger.warning(
            "Unexpected message from device", address=self.address, line=line
        )

    def add_handler(self, prefix: str, handler: Handler) -> None:
        """Call ``handler`` with each line the device sends that starts with
        ``prefix``, instead of treating it as a reply.

        Example::

            connection.add_handler("*manual", self._on_front_panel)

        Args:
            prefix: The start of the lines to handle
            handler: Called with each line, without its terminator

        """
        self._handlers.append((prefix, handler))

    @disconnect_on(OSError)
    async def write(self, message: str) -> None:
        """Send a message, adding the terminator.

        Raises:
            DisconnectedError: If the link is down or closed
            OSError: If the link fails, such as the device closing it
            TimeoutError: If sending takes longer than ``timeout``

        """
        await self._exchange(self._encode(message))

    @disconnect_on(OSError)
    async def query(self, message: str, timeout: float | None = None) -> str:
        """Send a message and wait for the reply.

        Args:
            message: The message, without its terminator
            timeout: Seconds to wait for the reply, or None to use ``timeout``

        Returns:
            The reply, without its terminator

        Raises:
            DisconnectedError: If the link is down or closed
            OSError: If the link fails, such as the device closing it
            TimeoutError: If sending and the reply take longer than the timeout. A
                reply that comes later goes to ``unexpected``, or to the next query
                if one is waiting.
                Disconnects after ``disconnect_after_timeouts`` in a row, if set
            ValueError: If the reply is longer than ``limit`` or can't be decoded

        """
        return await self._exchange(self._encode(message), _PendingReply(), timeout)

    @disconnect_on(OSError)
    async def query_until(
        self, message: str, until: str, timeout: float | None = None
    ) -> list[str]:
        """Send a message and collect the reply lines, up to and including one that
        starts with ``until``.

        Example::

            # ["*tape:12,40", "*ready:00,00,00"]
            lines = await connection.query_until("tapeleft", until="*ready")

        Args:
            message: The message, without its terminator
            until: The start of the line that ends the reply
            timeout: Seconds to wait for the whole reply, or None to use ``timeout``

        Returns:
            The reply lines, without their terminators

        Raises:
            DisconnectedError: If the link is down or closed
            OSError: If the link fails, such as the device closing it
            TimeoutError: If sending and the reply take longer than the timeout.
                Disconnects after ``disconnect_after_timeouts`` in a row, if set
            ValueError: If a line is longer than ``limit`` or can't be decoded

        """
        pending = _PendingReply(until=until)
        return await self._exchange(self._encode(message), pending, timeout)

    @disconnect_on(OSError)
    async def write_bytes(self, data: bytes) -> None:
        """Send raw bytes, without a terminator.

        Raises:
            DisconnectedError: If the link is down or closed
            OSError: If the link fails, such as the device closing it
            TimeoutError: If sending takes longer than ``timeout``

        """
        await self._exchange(data)

    @disconnect_on(OSError)
    async def query_bytes(
        self, data: bytes, size: int, timeout: float | None = None
    ) -> bytes:
        """Send raw bytes and read a reply of a fixed size.

        Args:
            data: The bytes to send
            size: How many bytes the reply has
            timeout: Seconds to wait for the reply, or None to use ``timeout``

        Returns:
            The reply, exactly ``size`` bytes long

        Raises:
            ValueError: If ``size`` is negative
            DisconnectedError: If the link is down or closed
            OSError: If the link fails, such as the device closing it
            TimeoutError: If sending and the reply take longer than the timeout.
                Disconnects after ``disconnect_after_timeouts`` in a row, if set

        """
        if size < 0:
            raise ValueError(f"size must not be negative, not {size}")
        return await self._exchange(data, _PendingReply(size=size), timeout)

    async def _read(self) -> bytes:
        """Wait for some bytes from the link, returning ``b""`` if it has closed.

        Raises:
            OSError: If the link fails

        """
        assert self._streams is not None
        reader, _ = self._streams
        return await reader.read(self.limit)

    async def _write(self, data: bytes) -> None:
        """Send bytes on the link.

        Raises:
            OSError: If the link fails

        """
        assert self._streams is not None
        _, writer = self._streams
        writer.write(data)
        await writer.drain()

    async def _close(self) -> None:
        """Close the link, if it's open, and wait until it has closed"""
        streams, self._streams = self._streams, None
        if streams is not None:
            _, writer = streams
            writer.close()
            with contextlib.suppress(OSError):  # Already reported if the link failed
                await writer.wait_closed()

    def _encode(self, message: str) -> bytes:
        """The bytes to send for a message, with the terminator added"""
        return f"{message}{self.terminator}".encode(self.encoding)

    async def _exchange(
        self,
        data: bytes,
        pending: _PendingReply | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Send ``data`` and wait for the reply ``pending`` describes, one at a time"""
        async with self._lock:
            if self._reader is None or self._reader.done():
                raise DisconnectedError(f"{self.address} is not connected")
            _check_up(self)  # Again, as a timeout may have marked it down while queued
            self._buffer.clear()  # Part of a reply a timed out call left, if any

            self._pending = pending
            timeout = self.timeout if timeout is None else timeout
            try:
                async with asyncio.timeout(timeout):
                    await self._write(data)
                    if pending is None:
                        reply = None
                    else:
                        self._dispatch()
                        reply = await pending.future
            finally:
                # A late reply then goes to unexpected, or to the next query
                self._pending = None
                if pending is not None and pending.future.done():
                    # Read its error, in case the reader failed it as _write raised
                    if not pending.future.cancelled():
                        pending.future.exception()

        self.log_event("Exchanged", address=self.address, sent=data, reply=reply)
        return reply

    async def _read_forever(self) -> None:
        """Read from the link until it fails or closes, sending on each reply, then
        report the link lost"""
        try:
            while True:
                data = await self._read()
                if not data:
                    raise ConnectionError(f"{self.address} closed the link")

                self._buffer.feed(data)
                self._dispatch()
        except Exception as e:
            self._reject_pending(e)
            self.link_lost(e)
            if not isinstance(e, OSError):
                raise  # A bug rather than the link going, so it gets logged

    def _dispatch(self) -> None:
        """Send on every whole reply that has arrived"""
        while True:
            pending = self._pending
            if pending is not None and pending.size is not None:
                data = self._buffer.next_bytes(pending.size)
                if data is None:
                    return
                self._resolve(data)
                continue

            try:
                raw = self._buffer.next_line()
                if raw is None:
                    return
                line = raw.decode(self.encoding)
            except ValueError as e:  # Including UnicodeDecodeError
                if not self._reject_pending(e):
                    logger.warning(
                        "Bad message from device", address=self.address, error=e
                    )
                continue

            self._route(line)

    def _route(self, line: str) -> None:
        """Send a line to the query it ends, its handler, the waiting query, or
        ``unexpected``"""
        pending = self._pending
        handler = next(
            (h for prefix, h in self._handlers if line.startswith(prefix)), None
        )

        if pending is not None and pending.ends_on(line):
            # Ends a query_until's reply, even if a handler shares its prefix
            self._resolve([*pending.lines, line])
        elif handler is not None:
            # Sent unprompted, so to its handler, in a task so it can query
            self.start_task(handler(line))
            if pending is not None and pending.any_line:
                self._resolve(line)  # A ping takes any line back
        elif pending is None:
            # Nobody wants it, such as a late reply; a raise mustn't stop the reader
            try:
                self.unexpected(line)
            except Exception:
                logger.exception("Exception in unexpected", line=line)
        elif pending.until is None:
            # The reply to a one-line query
            self._resolve(line)
        else:
            # Part of a query_until's reply
            pending.lines.append(line)

    def _resolve(self, reply: object) -> None:
        """Give the waiting query its reply, unless it has already given up"""
        pending, self._pending = self._pending, None
        if pending is not None and not pending.future.done():
            pending.future.set_result(reply)

    def _reject_pending(self, error: BaseException) -> bool:
        """Reject the waiting query with ``error``, returning whether there was one"""
        pending, self._pending = self._pending, None
        if pending is None or pending.future.done():
            return False
        pending.future.set_exception(error)
        return True
