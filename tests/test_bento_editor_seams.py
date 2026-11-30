"""The takeover's other seams: a menu that takes the screen, the drawer's chords, and the
screenshot the terminal will not paste.

The painting itself lives in `test_bento_editor.py`; these are the places where the mixin
reaches past pax's own frame — `held_pax_screen()` for a Bento menu, the chord routing that
keeps the drawer out of the draft, and the status-row hint plus empty-paste fallback for an
image the terminal will not paste.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from tanukura_tui.gpu import GpuPanel, GpuSample
from test_bento_editor import _BareOutput, _Console, _editor, _FakeEditor, _Output, _strip, _TickingEditor

from tanukura_bento.code_puppy import bento_editor as bento_editor_module
from tanukura_bento.code_puppy import telemetry
from tanukura_bento.code_puppy.bento_editor import (
    bento_editor_class,
    current_editor,
    current_frame,
    held_pax_screen,
    set_frame,
)
from tanukura_bento.code_puppy.chat_tui import ChatFrame


class _HeldOutput(_Output):
    """Stand-in surface that records being held, the way pax's `held()` steps off the screen."""

    def __init__(self) -> None:
        super().__init__()
        self.holds = 0
        self.depth = 0

    @contextmanager
    def held(self, *, leave_screen: bool = True) -> Iterator[None]:
        self.holds += 1
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1


class _PastingEditor(_FakeEditor):
    """Stand-in with pax's clipboard-image paste, so the takeover's fallback can be seen."""

    def __init__(self, *, console: _Console, output: _Output, panel=None, toolbar=None, **kwargs) -> None:
        super().__init__(console=console, output=output, panel=panel, toolbar=toolbar, **kwargs)
        self.pasted: list[str | None] = []

    def paste(self, text: str | None = None) -> None:
        self.pasted.append(text)


@contextmanager
def _recording(events: list[str], name: str) -> Iterator[None]:
    events.append(name)
    yield


def test_a_bento_menu_steps_pax_off_the_screen_first() -> None:
    """A plugin command runs with the editor released, not held, so the menu holds it for itself."""
    editor = bento_editor_class(_FakeEditor)(console=_Console(), output=_HeldOutput(), panel=lambda glyph: (glyph,))
    with held_pax_screen():
        assert editor.output.depth == 1
    assert editor.output.depth == 0
    assert editor.output.holds == 1


def test_holding_a_surface_that_cannot_hold_is_a_no_op() -> None:
    editor = bento_editor_class(_FakeEditor)(console=_Console(), output=_BareOutput(), panel=lambda glyph: (glyph,))
    with held_pax_screen():
        pass
    assert editor is current_editor()


def test_holding_without_a_live_editor_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(bento_editor_module._STATE, "editor", None)
    with held_pax_screen():
        pass


def test_the_editor_pax_built_last_is_the_one_held() -> None:
    first = _editor()
    assert current_editor() is first
    second = _editor()
    assert current_editor() is second


def test_a_bento_menu_session_holds_paxes_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bento's own VT session takes the alternate screen, so pax is stepped off it first."""
    from tanukura_bento.code_puppy import tui

    _editor()  # a live editor for the hold to find
    events: list[str] = []
    monkeypatch.setitem(sys.modules, "code_puppy.command_line.menu_session", None)
    monkeypatch.setattr(tui, "held_pax_screen", lambda: _recording(events, "held"))
    monkeypatch.setattr(tui, "bento_terminal_session", lambda **kwargs: _recording(events, "session"))
    with tui._host_or_standalone_session():
        events.append("menu")
    assert events == ["held", "session", "menu"]


def test_a_waiting_screenshot_is_named_in_the_status_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows Terminal eats `Ctrl+V` for an image, so the status row names the chord that works."""
    monkeypatch.setattr(bento_editor_module, "clipboard_image_waiting", lambda: True)
    set_frame(ChatFrame(gpu=GpuPanel()))
    editor = bento_editor_class(_TickingEditor)(console=_Console(), output=_Output(), panel=lambda glyph: (glyph,))
    editor.tick()
    row = _strip(editor.panel("⠋")[0])
    assert "clipboard image · alt+v" in row
    assert "ctrl+d drawer" not in row  # the notice outranks the drawer's hint

    monkeypatch.setattr(bento_editor_module, "clipboard_image_waiting", lambda: False)
    editor.now += 1.0
    editor.tick()
    assert "alt+v" not in _strip(editor.panel("⠋")[0])
    assert "ctrl+d drawer" in _strip(editor.panel("⠋")[0])


def test_an_empty_paste_with_a_screenshot_attaches_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Some terminals send an empty paste for an image: pax's own clipboard path takes it."""
    monkeypatch.setattr(bento_editor_module, "clipboard_image_waiting", lambda: True)
    editor = bento_editor_class(_PastingEditor)(console=_Console(), output=_Output(), panel=lambda glyph: (glyph,))
    editor.feed("paste", "")
    assert editor.pasted == [None]  # pax attaches from the clipboard
    assert editor.fed == []  # not handed to pax as an empty text paste


def test_an_empty_paste_without_a_screenshot_stays_paxes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bento_editor_module, "clipboard_image_waiting", lambda: False)
    editor = bento_editor_class(_PastingEditor)(console=_Console(), output=_Output(), panel=lambda glyph: (glyph,))
    editor.feed("paste", "")
    assert editor.pasted == []
    assert editor.fed == [("paste", "")]


def test_a_panel_chord_toggles_that_section_and_remembers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The drawer is the user's: what they turn off is written back for the next session."""
    saved: list[set[str]] = []
    monkeypatch.setattr(bento_editor_module, "save_hidden_panels", lambda hidden: saved.append(set(hidden)))
    editor = _editor()
    editor.bento.push_gpu(GpuSample("gpu0", utilisation=42))
    editor.feed("ctrl-f", "")
    assert editor.bento.hidden == {"gpu"}
    assert saved == [{"gpu"}]
    assert editor.fed == []  # a chord never reaches pax as text
    editor.feed("ctrl-f", "")
    assert editor.bento.hidden == set()
    assert saved[-1] == set()


def test_the_width_chords_resize_the_drawer() -> None:
    editor = _editor()
    editor.feed("alt-left", "")
    assert editor.bento.drawer.ratio > 0.33
    editor.feed("alt-right", "")
    editor.feed("alt-right", "")
    assert editor.bento.drawer.ratio < 0.33
    assert editor.fed == []


def test_plain_plus_and_minus_stay_text() -> None:
    """They are characters in a draft, so resizing on them would fight the user mid-word."""
    editor = _editor()
    editor.feed("+", "+")
    editor.feed("-", "-")
    assert editor.fed == [("+", "+"), ("-", "-")]
    assert editor.bento.drawer.ratio == 0.33


def test_the_takeover_wires_the_token_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[bool] = []
    monkeypatch.setattr(bento_editor_module, "install_status_telemetry", lambda: installed.append(True) or True)
    assert bento_editor_module.install_tui_takeover() is False  # pax is absent in this venv
    assert installed == [True]


def test_the_shared_frame_polls_the_real_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(bento_editor_module._STATE, "frame", None)
    monkeypatch.setattr(bento_editor_module, "load_hidden_panels", set)
    frame = current_frame()
    assert frame.gpu_source is telemetry.gpu_samples
    assert frame.token_source is telemetry.token_reading
    assert frame.hidden == set()
    assert frame.gpu is not None and frame.tokens is not None
