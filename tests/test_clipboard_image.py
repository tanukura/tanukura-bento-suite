"""The clipboard probe the status row leans on: cheap, and never allowed to raise."""

from __future__ import annotations

import sys

import pytest

from tanukura_bento.code_puppy import clipboard_image
from tanukura_bento.code_puppy.clipboard_image import clipboard_image_waiting


def _on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")


def test_a_screenshot_on_the_clipboard_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_windows(monkeypatch)
    monkeypatch.setattr(clipboard_image, "_formats", lambda: (8,))
    monkeypatch.setattr(clipboard_image, "_format_available", lambda fmt: fmt == 8)
    assert clipboard_image_waiting() is True


def test_an_empty_clipboard_is_not_a_screenshot(monkeypatch: pytest.MonkeyPatch) -> None:
    _on_windows(monkeypatch)
    monkeypatch.setattr(clipboard_image, "_formats", lambda: (8, 2))
    monkeypatch.setattr(clipboard_image, "_format_available", lambda fmt: False)
    assert clipboard_image_waiting() is False


def test_text_on_the_clipboard_is_not_a_screenshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the image formats are asked about; copied code stays a plain text paste."""
    _on_windows(monkeypatch)
    asked: list[int] = []
    monkeypatch.setattr(clipboard_image, "_formats", lambda: (8, 2, 49999))

    def _record(fmt: int) -> bool:
        asked.append(fmt)
        return False

    monkeypatch.setattr(clipboard_image, "_format_available", _record)
    assert clipboard_image_waiting() is False
    assert asked == [8, 2, 49999]


def test_any_trouble_reads_as_no_screenshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A locked clipboard or a missing Win32 call must never break the prompt."""
    _on_windows(monkeypatch)
    monkeypatch.setattr(clipboard_image, "_formats", lambda: (8,))

    def _boom(fmt: int) -> bool:
        raise OSError("clipboard locked by another process")

    monkeypatch.setattr(clipboard_image, "_format_available", _boom)
    assert clipboard_image_waiting() is False


def test_off_windows_nothing_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Everywhere but Windows the terminal forwards `Ctrl+V`, so there is nothing to work around."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(clipboard_image, "_format_available", pytest.fail)
    assert clipboard_image_waiting() is False
