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
from tanukura_tui.compute import ComputeDevice, ComputePanel, ComputeSample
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
from tanukura_bento.code_puppy.chat_tui import ChatFrame, DrawerPanel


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
    set_frame(ChatFrame(compute=ComputePanel()))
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


def test_a_panel_chord_selects_that_tab_and_remembers_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """`alt+t` focuses the drawer, `Tab` cycles tabs (`TENSOR` <-> `EMULATOR`) and writes the choice back."""
    saved: list[str] = []
    monkeypatch.setattr(bento_editor_module, "save_active_panel", saved.append)
    editor = _editor(ChatFrame(compute=ComputePanel()))
    editor.bento.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    editor.bento.push_compute(ComputeSample(devices=(ComputeDevice("gpu0", sm_pct=42),)))
    editor.bento.select_panel("tensor")
    # While unfocused (chat mode), Tab passes through to pax instead of cycling drawer tabs
    editor.feed("tab", "")
    assert editor.bento.active_panel == "tensor"
    assert editor.fed == [("tab", "")]
    editor.fed.clear()
    # alt+t focuses the drawer; Tab now cycles top tabs without reaching pax
    editor.feed("alt-t", "")
    assert editor.bento.drawer_focus is True
    editor.feed("tab", "")
    assert editor.bento.active_panel == "emulator"
    assert saved[-1] == "emulator"
    assert editor.fed == []
    editor.feed("tab", "")
    assert editor.bento.active_panel == "tensor"
    assert saved[-1] == "tensor"
    # alt+t toggles focus back to chat; removed chords pass through untouched
    editor.feed("alt-t", "")
    assert editor.bento.drawer_focus is False
    editor.feed("alt-m", "")
    editor.feed("alt-y", "")
    editor.feed("ctrl-f", "")
    editor.feed("ctrl-t", "")
    assert editor.fed == [("alt-m", ""), ("alt-y", ""), ("ctrl-f", ""), ("ctrl-t", "")]


def test_the_width_chords_resize_the_drawer(monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[float] = []
    monkeypatch.setattr(bento_editor_module, "save_drawer_ratio", saved.append)
    editor = _editor()
    editor.feed("alt-left", "")
    assert editor.bento.drawer.ratio > 0.33
    editor.feed("alt-right", "")
    editor.feed("alt-right", "")
    assert editor.bento.drawer.ratio < 0.33
    assert saved == [pytest.approx(0.38), pytest.approx(0.33), pytest.approx(0.28)]
    assert editor.fed == []


def test_plain_plus_and_minus_stay_text() -> None:
    """They are characters in a draft, so resizing on them would fight the user mid-word."""
    editor = _editor()
    editor.feed("+", "+")
    editor.feed("-", "-")
    assert editor.fed == [("+", "+"), ("-", "-")]
    assert editor.bento.drawer.ratio == 0.33


def test_the_takeover_wires_the_compute_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[bool] = []
    monkeypatch.setattr(bento_editor_module, "install_status_telemetry", lambda: installed.append(True) or True)
    assert bento_editor_module.install_tui_takeover() is False  # pax is absent in this venv
    assert installed == [True]


def test_the_shared_frame_polls_the_real_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(bento_editor_module._STATE, "frame", None)
    monkeypatch.setattr(bento_editor_module, "load_active_panel", lambda: None)
    monkeypatch.setattr(bento_editor_module, "load_drawer_ratio", lambda: None)
    frame = current_frame()
    assert frame.compute_source is telemetry.compute_reading
    assert frame.active_panel == "tensor"
    assert frame.drawer.ratio == pytest.approx(0.33)
    assert frame.compute is not None
    assert frame.compute.console_deck is not None
    assert frame.tts is not None
    assert frame.rom_genie is not None
    assert frame.emulator is not None
    assert frame.tui_config is not None
    assert frame.available_panels() == ("tensor", "tts", "rom_genie", "emulator", "tui_config")


def test_the_shared_frame_restores_the_remembered_drawer_width(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(bento_editor_module._STATE, "frame", None)
    monkeypatch.setattr(bento_editor_module, "load_active_panel", lambda: None)
    monkeypatch.setattr(bento_editor_module, "load_drawer_ratio", lambda: 0.43)
    frame = current_frame()
    assert frame.drawer.ratio == pytest.approx(0.43)
    assert frame.drawer.percent == 43


def test_shutdown_runtime_stops_pollers_and_local_tensor_services_only_when_last_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/exit` cleanup stops pollers/feed/supervisor/SFX/hubs and stops local tensor services if no other window is active."""
    events: list[str] = []

    class _FakeTensor:
        def stop_services(self) -> None:
            events.append("tensor.stop_services")

    monkeypatch.setitem(bento_editor_module._STATE, "tensor", _FakeTensor())
    monkeypatch.setattr(bento_editor_module, "stop_telemetry", lambda: events.append("stop_telemetry"))
    monkeypatch.setattr(bento_editor_module, "shutdown_sfx", lambda: events.append("shutdown_sfx"))
    monkeypatch.setattr(bento_editor_module, "stop_spawned_hubs", lambda: events.append("stop_spawned_hubs"))
    monkeypatch.setattr(
        bento_editor_module,
        "_stop_local_tensor_services_if_last_client",
        lambda: events.append("stop_local_services") or True,
    )
    bento_editor_module.shutdown_runtime()
    assert events == [
        "stop_telemetry",
        "tensor.stop_services",
        "shutdown_sfx",
        "stop_spawned_hubs",
        "stop_local_services",
    ]

    # Now verify the real last-client guard directly (clear test env vars temporarily under monkeypatch).
    monkeypatch.undo()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("TANUKURA_TENSOR_STATUS_URL", raising=False)
    ran: list[list[str]] = []

    class _Done:
        returncode = 0

    monkeypatch.setattr(bento_editor_module, "_find_tensor_cli", lambda: "tanukura-tensor")
    monkeypatch.setattr(bento_editor_module, "_port_listening", lambda _p: True)
    monkeypatch.setattr(bento_editor_module.subprocess, "run", lambda argv, **_kw: ran.append(list(argv)) or _Done())
    monkeypatch.setattr("tanukura_tui.tensor_addon.venv_python", lambda *_a, **_kw: None)

    # Another Code Puppy window active -> must NOT stop local services
    monkeypatch.setattr(bento_editor_module, "_other_tensor_clients_active", lambda _p=8765: True)
    assert bento_editor_module._stop_local_tensor_services_if_last_client() is False
    assert ran == []

    # Last Code Puppy window -> stops local services cleanly with `--heal`
    monkeypatch.setattr(bento_editor_module, "_other_tensor_clients_active", lambda _p=8765: False)
    assert bento_editor_module._stop_local_tensor_services_if_last_client() is True
    assert ran == [["tanukura-tensor", "services", "stop", "--heal"]]


def test_chat_typing_skips_drawer_rerender_and_tick_never_double_stamps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Typing in chat must not re-render the right drawer on every keystroke, and tick() must not double-stamp."""

    class _PaintingTickEditor(_TickingEditor):
        def feed(self, key: str, data: str = "") -> None:
            super().feed(key, data)
            self.paint()

        def tick(self) -> float:
            self.paint()
            return super().tick()

    frame = ChatFrame(compute=ComputePanel())
    set_frame(frame)
    editor = bento_editor_class(_PaintingTickEditor)(
        console=_Console(), output=_Output(), panel=lambda glyph: (glyph,)
    )
    split_calls = 0
    orig_split = editor.bento.split_column

    def _counting_split(width: int, height: int):
        nonlocal split_calls
        split_calls += 1
        return orig_split(width, height)

    monkeypatch.setattr(editor.bento, "split_column", _counting_split)

    # 1. Initial paint renders drawer once
    editor.paint()
    assert split_calls == 1

    # 2. Rapid typing burst (10 chars at 30ms intervals) must NOT re-render the right drawer
    for ch in "hello pup!":
        editor.now += 0.03
        editor.feed("char", ch)
    assert split_calls == 1

    # 3. Single tick where super().tick() already called paint() must stamp chrome ONLY once
    editor.output.output.writes.clear()
    editor.now += 0.25  # past typing quiet window & animation interval
    editor.tick()
    assert len(editor.output.output.writes) == 1
    assert split_calls == 2

    # 4. Drawer chord immediately forces a fresh render even inside a quiet window
    editor.feed("alt-left", "")
    assert split_calls == 3

