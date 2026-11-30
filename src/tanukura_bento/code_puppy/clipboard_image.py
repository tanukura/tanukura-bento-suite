"""The clipboard, asked one question: is a screenshot waiting to be pasted?

Windows Terminal handles `Ctrl+V` itself: it pastes the clipboard's *text* into the app
and sends nothing at all when the clipboard holds an image, so pax's `ctrl-v` binding
never fires and a copied screenshot never reaches the prompt. `alt+v` is a chord the
terminal forwards, and pax runs its own clipboard-image paste on it — see
`BentoEditorMixin`, which points at that chord in the status row while an image waits.

`IsClipboardFormatAvailable` answers without opening the clipboard, so this is cheap
enough to ask from the editor's frame clock. Anywhere but Windows there is nothing to
work around: the terminal forwards `Ctrl+V`, and pax's binding sees it.
"""

from __future__ import annotations

import ctypes
import sys

__all__ = ["clipboard_image_waiting"]

_CF_BITMAP = 2
_CF_DIB = 8
_PNG_FORMAT = "PNG"
"""A screenshot arrives as a DIB, a bitmap, or (from a browser) a PNG."""

_png_format_id: int | None = None


def _formats() -> tuple[int, ...]:
    """The clipboard formats an image can arrive in, with `PNG` registered once."""
    global _png_format_id
    if _png_format_id is None:
        register = ctypes.windll.user32.RegisterClipboardFormatW
        register.argtypes = [ctypes.c_wchar_p]
        register.restype = ctypes.c_uint
        _png_format_id = int(register(_PNG_FORMAT))
    return (_CF_DIB, _CF_BITMAP, _png_format_id)


def _format_available(fmt: int) -> bool:
    """Whether the clipboard can supply `fmt`, asked without opening it or locking it."""
    available = ctypes.windll.user32.IsClipboardFormatAvailable
    available.argtypes = [ctypes.c_uint]
    available.restype = ctypes.c_int
    return bool(available(fmt))


def clipboard_image_waiting() -> bool:
    """Whether the clipboard holds an image right now; `False` off Windows or on any trouble."""
    if sys.platform != "win32":
        return False
    try:
        return any(_format_available(fmt) for fmt in _formats())
    except Exception:  # noqa: BLE001 - a hint is never worth a broken prompt
        return False
