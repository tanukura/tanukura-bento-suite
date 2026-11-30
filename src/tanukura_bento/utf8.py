"""Console encoding, because Windows still defaults to cp1252.

Every Tanukura surface prints 狸 and box-drawing glyphs; a cp1252 console raises
`UnicodeEncodeError` on the first one. Switching the code page to UTF-8 and
reconfiguring the streams is the whole fix, and it is safe to call more than once.
"""

from __future__ import annotations

import contextlib
import os
import sys

__all__ = ["ensure_utf8_output"]


def ensure_utf8_output() -> None:
    """Make stdout/stderr UTF-8 (and, on Windows, put the console on code page 65001)."""
    if os.name == "nt":
        with contextlib.suppress(Exception):
            import ctypes

            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception, AttributeError):
            stream.reconfigure(encoding="utf-8", errors="replace")
