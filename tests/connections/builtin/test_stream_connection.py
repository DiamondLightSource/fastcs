import pytest

from fastcs.connections.builtin.stream_connection import _Framer


def test_framer_splits_lines_across_chunks():
    framer = _Framer(b"\r\n", limit=4)

    framer.feed(b"ABCD\r")  # Exactly the limit, with half a terminator
    assert framer.next_line() is None
    framer.feed(b"\nEF\r\n")
    assert framer.next_line() == b"ABCD"
    assert framer.next_line() == b"EF"
    assert framer.next_line() is None


def test_framer_discards_overlong_line_and_keeps_the_next():
    framer = _Framer(b"\r\n", limit=4)

    framer.feed(b"ABCDEFG\r")
    with pytest.raises(ValueError, match="longer than 4 bytes"):
        framer.next_line()
    assert framer.next_line() is None
    framer.feed(b"\nOK\r\n")
    assert framer.next_line() == b"OK"
