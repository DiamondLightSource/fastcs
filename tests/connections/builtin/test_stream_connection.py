import pytest

from fastcs.connections.builtin.stream_connection import _LineBuffer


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
