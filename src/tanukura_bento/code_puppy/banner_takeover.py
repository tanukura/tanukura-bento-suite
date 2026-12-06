"""Give Code Puppy's launch banner the Bento title bar.

Code Puppy prints a figlet wordmark from ``code_puppy.branding.print_welcome``: the first
thing a fresh launch and ``/clear`` show, and one call earlier than any plugin loads.
``tanukura-pup`` patches it here, in the entry point; the plugin patches it too, for
``/clear`` and for the sessions that come after the first banner is gone.

Stdlib only at import: the entry point loads this file by path before Code Puppy's splash
starts, so nothing heavy may be imported here. The theme and Rich are imported when the
heading is drawn, long after the splash is up.
"""

from __future__ import annotations

import os
import sys
from contextlib import suppress

__all__ = [
    "CLEAR_SCREEN_AND_SCROLLBACK",
    "NO_CLEAR_VARIABLE",
    "SUBTITLE",
    "TAKEOVER_VARIABLE",
    "WORDMARK",
    "clear_terminal_scrollback",
    "install_banner_takeover",
    "print_banner",
    "tanukura_heading",
]

WORDMARK = "TANUKURA · BENTO"
"""The wordmark the chat frame and the launch banner both open on."""

SUBTITLE = "code puppy"
"""What follows the wordmark when there is nothing more specific to say."""

TAKEOVER_VARIABLE = "TANUKURA_NO_BANNER_TAKEOVER"
"""Set to anything to leave Code Puppy's figlet banner in place."""

NO_CLEAR_VARIABLE = "TANUKURA_NO_CLEAR_ON_START"
"""Set to anything to skip clearing terminal scrollback on fresh sessions."""

CLEAR_SCREEN_AND_SCROLLBACK = "\x1b[2J\x1b[3J\x1b[H"
"""CSI 2J (viewport) + CSI 3J (scrollback) + CSI H (home): fresh start with zero prior content."""

_INSTALLED = False


def clear_terminal_scrollback(stream: object | None = None) -> bool:
    """Clear the visible screen and scrollback buffer on an interactive TTY.

    Returns `True` when the escape sequence was written to a real TTY, `False` when skipped
    (non-TTY stream, piped output, unit tests, or `TANUKURA_NO_CLEAR_ON_START` set).
    """
    if os.environ.get(NO_CLEAR_VARIABLE):
        return False
    target = sys.stdout if stream is None else stream
    # Unwrap pax's `TranscriptOutput` so raw clear codes go straight to the terminal, never into transcript.
    raw = getattr(target, "output", target)
    isatty = getattr(raw, "isatty", None)
    if not callable(isatty):
        return False
    try:
        if not isatty():
            return False
        raw.write(CLEAR_SCREEN_AND_SCROLLBACK)
        raw.flush()
        return True
    except OSError:
        return False


def _reset_session_screen_state(console: object) -> None:
    """Ensure fresh launches and `/new` / `/clear` start with zero prior chat context on screen."""
    file_obj = getattr(console, "file", None)
    if getattr(console, "is_terminal", False):
        clear_terminal_scrollback(file_obj)
    # Wipe any retained lines in pax's `TranscriptBuffer` when `console.file` is `TranscriptOutput`.
    transcript = getattr(file_obj, "transcript", None)
    clear_transcript = getattr(transcript, "clear", None)
    if callable(clear_transcript):
        with suppress(Exception):
            clear_transcript()
    # If Bento's frame / telemetry are already loaded in-process (e.g. `/new` or `/clear`), reset them too.
    bento_mod = sys.modules.get("tanukura_bento.code_puppy.bento_editor")
    if bento_mod is not None:
        frame = getattr(bento_mod, "_STATE", {}).get("frame")
        if frame is not None:
            frame.transcript.clear()
            frame.scroll = 0
    tel_mod = sys.modules.get("tanukura_bento.code_puppy.telemetry")
    if tel_mod is not None:
        reset_fn = getattr(tel_mod, "reset_live_status", None)
        if callable(reset_fn):
            with suppress(Exception):
                reset_fn()


def tanukura_heading(subtitle: str = SUBTITLE) -> str:
    """``狸 TANUKURA · BENTO · <subtitle>``, in the active theme's colours.

    Raises ``ImportError`` when the Tanukura TUI's src is not on ``sys.path`` yet, which
    is the case before the plugin loads unless the entry point put it there.
    """
    from tanukura_tui.ui import format_branded_heading

    return format_branded_heading(f"{WORDMARK} · {subtitle}")


def _bento_header_owns_title(console: object) -> bool:
    """True when Bento's full-screen top row already renders the title bar (prevents a duplicate line)."""
    if os.environ.get("TANUKURA_NO_TUI_TAKEOVER"):
        return False
    bento_mod = sys.modules.get("tanukura_bento.code_puppy.bento_editor")
    if bento_mod is not None:
        ed_ref = getattr(bento_mod, "_STATE", {}).get("editor")
        editor = ed_ref() if callable(ed_ref) else None
        if editor is not None and getattr(editor, "_header_row", False):
            return True
    file_obj = getattr(console, "file", None)
    return bool(
        getattr(console, "is_terminal", False)
        and getattr(file_obj, "transcript", None) is not None
    )


def print_banner(console: object, subtitle: str = SUBTITLE) -> None:
    """Clear any previous session content on TTYs, then print the Bento title bar once."""
    from rich.text import Text

    _reset_session_screen_state(console)
    if _bento_header_owns_title(console):
        return
    try:
        heading = tanukura_heading(subtitle)
    except ImportError:  # the TUI's src is not importable yet: a plain bold heading
        heading = f"\x1b[1m狸 {WORDMARK} · {subtitle}\x1b[0m"
    console.print(Text.from_ansi(heading))


def install_banner_takeover(subtitle: str = SUBTITLE) -> bool:
    """Swap Code Puppy's launch banner for the Bento title bar.

    Idempotent, and safe to call before ``code_puppy.branding`` is imported: the module is
    imported here, and ``print_welcome`` looks ``print_banner`` up in its module globals at
    call time, so the patch holds for this launch and for every ``/clear`` after it.

    Returns ``False`` when Code Puppy is not importable or ``TANUKURA_NO_BANNER_TAKEOVER``
    is set.
    """
    global _INSTALLED
    if _INSTALLED:
        return True
    if os.environ.get(TAKEOVER_VARIABLE):
        return False
    try:
        from code_puppy import branding
    except ImportError:
        return False

    def banner(console: object) -> None:
        """The Bento title bar, in place of the figlet wordmark."""
        print_banner(console, subtitle)

    branding.print_banner = banner
    _INSTALLED = True
    return True
