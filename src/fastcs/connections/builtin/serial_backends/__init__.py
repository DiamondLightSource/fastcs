"""Open a serial port as an asyncio stream pair, with the same function on every
platform: the built-in one on Linux and macOS, oxiserial's on Windows."""

import sys

if sys.platform == "win32":
    from oxiserial.aio import open_serial_connection
else:
    from .posix import open_serial_connection

__all__ = ["open_serial_connection"]
