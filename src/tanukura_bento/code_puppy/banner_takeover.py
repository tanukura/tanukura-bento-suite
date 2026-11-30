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

__all__ = [
    "SUBTITLE",
    "TAKEOVER_VARIABLE",
    "WORDMARK",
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

_INSTALLED = False


def tanukura_heading(subtitle: str = SUBTITLE) -> str:
    """``狸 TANUKURA · BENTO · <subtitle>``, in the active theme's colours.

    Raises ``ImportError`` when the Tanukura TUI's src is not on ``sys.path`` yet, which
    is the case before the plugin loads unless the entry point put it there.
    """
    from tanukura_tui.ui import format_branded_heading

    return format_branded_heading(f"{WORDMARK} · {subtitle}")


def print_banner(console: object, subtitle: str = SUBTITLE) -> None:
    """Print the title bar where puppy's figlet wordmark goes."""
    from rich.text import Text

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
