"""Tests for the pax editor takeover: chrome around pax, never a screen of our own."""

from __future__ import annotations

import math
import re
import sys
import types

import pytest
from tanukura_tui.engine import ANIM_FRAME_S
from tanukura_tui.compute import ComputeDevice, ComputePanel, ComputeSample
from tanukura_tui.ui import visual_cell_width

from tanukura_bento.code_puppy.bento_editor import (
    BentoEditorMixin,
    bento_editor_class,
    current_frame,
    install_tui_takeover,
    set_frame,
)
from tanukura_bento.code_puppy.chat_tui import ChatFrame, DrawerPanel


class _Console:
    """Stand-in for pax's console; the editor only ever reads `size`."""

    def __init__(self, size: tuple[int, int] = (120, 40)) -> None:
        self.size = size


class _Stream:
    """Stand-in for the terminal stream: records what the takeover writes to it."""

    def __init__(self) -> None:
        self.writes: list[str] = []

    def write(self, text: str) -> None:
        self.writes.append(text)

    def flush(self) -> None:
        pass


class _Rect:
    """Stand-in for termflow's `Rect`: the takeover only rebuilds one a row lower."""

    def __init__(self, x: int, y: int, width: int, height: int) -> None:
        self.x, self.y, self.width, self.height = x, y, width, height


class _Buffer:
    """Stand-in for pax's buffer: the takeover only reads `text`."""

    def __init__(self, text: str = "") -> None:
        self.text = text


class _Region:
    def __init__(self, buffer: _Grid, rect: _Rect) -> None:
        self.buffer = buffer
        self.rect = rect


class _Grid:
    """Stand-in for a `ScreenBuffer`: hands back a region for any rect."""

    def __init__(self) -> None:
        self.regions: list[_Rect] = []

    def region(self, rect: _Rect) -> _Region:
        self.regions.append(rect)
        return _Region(self, rect)


class _View:
    """Stand-in for `TranscriptView`: records the rect it was asked to draw into."""

    def __init__(self) -> None:
        self.drawn: list[_Rect] = []

    def draw(self, region: _Region, focused: bool) -> None:
        self.drawn.append(region.rect)


class _Output:
    """Stand-in for `PromptSurface`: pax's painter is recorded, never run."""

    def __init__(self) -> None:
        self.full_screen = False
        self.pax_rows: list[tuple[str, ...]] = []
        self.pax_paints: list[bool] = []
        self.view = _View()
        self.grid = _Grid()
        self.output = _Stream()
        self._screen = True

    def _paint(self, *, modes: bool = False) -> None:
        self.pax_paints.append(modes)
        # pax draws the transcript over everything above its pinned rows, at the width
        # its surface was told.
        width = self.size()[0] if hasattr(self, "size") else 120
        self.view.draw(self.grid.region(_Rect(0, 0, width, 30)), False)

    def paint(self, rows: tuple[str, ...]) -> None:
        self.pax_rows.append(tuple(rows))
        self._paint(modes=True)


class _BareOutput:
    """Stand-in for a surface the takeover cannot take a top row from: no view to wrap."""

    def __init__(self) -> None:
        self.full_screen = False

    def _paint(self, *, modes: bool = False) -> None:
        pass

    def paint(self, rows: tuple[str, ...]) -> None:
        pass


class _Keys:
    """Stand-in for `PromptKeys`: pax's reader calls `feed`, bound once at init."""

    def __init__(self, *, feed) -> None:
        self.feed = feed


class _FakeEditor:
    """Stand-in for `LivePrompt`: pax's own frame, paint, panel, keys, feed and buffer."""

    def __init__(self, *, console: _Console, output: _Output, panel=None, toolbar=None, **kwargs) -> None:
        self.console = console
        self.output = output
        self.panel = panel
        self.toolbar = toolbar or (lambda: [("esc", "rewind")])
        self.buffer = _Buffer()
        self.keys = _Keys(feed=self.feed)  # pax binds the reader callback here
        self.kwargs = kwargs
        self.fed: list[tuple[str, str]] = []

    def frame(self) -> tuple[str, ...]:
        return ("pax editor row",)

    def paint(self) -> None:
        self.output.paint(self.frame())

    def feed(self, key: str, data: str = "") -> None:
        self.fed.append((key, data))


class _SizedEditor(_FakeEditor):
    """Stand-in whose frame is built from the console size, the way pax's own is."""

    def frame(self) -> tuple[str, ...]:
        return (f"pax editor {self.console.size[0]}",)


def _editor(frame: ChatFrame | None = None, **overrides) -> BentoEditorMixin:
    """A Bento editor over the stand-in, on a fresh shared frame unless one is given."""
    overrides.setdefault("panel", lambda glyph: (f"pax panel {glyph}",))
    set_frame(frame if frame is not None else ChatFrame(compute=ComputePanel()))
    return bento_editor_class(_FakeEditor)(console=_Console(), output=_Output(), **overrides)


def _strip(line: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


@pytest.fixture()
def fake_pax(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """A stand-in pax package whose `terminal.LivePrompt` can be swapped."""
    modules = {
        "pydantic_ai_pax": types.ModuleType("pydantic_ai_pax"),
        "pydantic_ai_pax.ui": types.ModuleType("pydantic_ai_pax.ui"),
        "pydantic_ai_pax.ui.prompt": types.ModuleType("pydantic_ai_pax.ui.prompt"),
        "pydantic_ai_pax.ui.prompt.terminal": types.ModuleType("pydantic_ai_pax.ui.prompt.terminal"),
        "pydantic_ai_pax.ui.prompt.live_prompt": types.ModuleType("pydantic_ai_pax.ui.prompt.live_prompt"),
    }
    terminal = modules["pydantic_ai_pax.ui.prompt.terminal"]
    terminal.LivePrompt = _FakeEditor
    modules["pydantic_ai_pax.ui.prompt.live_prompt"].LivePrompt = _FakeEditor
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delenv("TANUKURA_NO_TUI_TAKEOVER", raising=False)
    return terminal


def test_the_mixin_defines_no_frame_paint_or_feed() -> None:
    """pax's layout is what wraps a tall draft, scrolls it, and shows `/` completions.

    The takeover wraps this editor's own surface and key routing instead, so neither pax's
    class nor ours is rewritten: see the header-row and Ctrl+D tests below.
    """
    for name in ("frame", "paint", "_paint", "_paint_bento", "feed", "handle_key"):
        assert name not in BentoEditorMixin.__dict__, name
    assert bento_editor_class(_FakeEditor).frame is _FakeEditor.frame
    assert bento_editor_class(_FakeEditor).paint is _FakeEditor.paint
    assert bento_editor_class(_FakeEditor).feed is _FakeEditor.feed


def test_frame_is_paxes_own() -> None:
    assert _editor().frame() == ("pax editor row",)


def test_paint_runs_paxes_painter_with_paxes_rows() -> None:
    editor = _editor()
    editor.paint()
    assert editor.output.pax_rows == [("pax editor row",)]
    assert editor.output.pax_paints == [True]


def test_every_key_reaches_pax_with_its_payload() -> None:
    editor = _editor()
    editor.buffer.text = "typed"  # a draft, so Ctrl+D is still pax's forward delete
    editor.feed("pageup", "")
    editor.feed("ctrl-c", "\x03")
    editor.feed("ctrl-d", "\x04")
    editor.feed("paste", "hello")
    assert editor.fed == [("pageup", ""), ("ctrl-c", "\x03"), ("ctrl-d", "\x04"), ("paste", "hello")]


def test_ctrl_d_on_an_empty_prompt_toggles_the_drawer() -> None:
    """pax would raise `EOFError` here and quit; the status row promises a drawer instead."""
    editor = _editor()
    assert editor.bento.drawer.visible is True
    editor.feed("ctrl-d", "\x04")
    assert editor.bento.drawer.visible is False
    assert editor.fed == []
    assert editor.output.pax_rows, "the drawer change is painted straight away"
    editor.feed("ctrl-d", "\x04")
    assert editor.bento.drawer.visible is True


def test_ctrl_d_with_a_draft_is_still_paxes_forward_delete() -> None:
    editor = _editor()
    editor.buffer.text = "hi"
    editor.feed("ctrl-d", "\x04")
    assert editor.fed == [("ctrl-d", "\x04")]
    assert editor.bento.drawer.visible is True


def test_the_reader_callback_is_the_one_that_runs() -> None:
    """pax's reader was handed `self.feed` at init, so the takeover rebinds `keys.feed` too."""
    editor = _editor()
    editor.keys.feed("ctrl-d", "\x04")
    assert editor.bento.drawer.visible is False
    assert editor.fed == []
    editor.keys.feed("ctrl-c", "\x03")
    assert editor.fed == [("ctrl-c", "\x03")]


def test_full_screen_is_forced_on() -> None:
    editor = _editor()
    assert editor.kwargs["full_screen"] is True
    assert editor.output.full_screen is True


def test_paxs_transcript_is_drawn_below_the_title_row() -> None:
    """pax fills everything above its pinned rows; the takeover gives row 1 to the wordmark."""
    editor = _editor()
    editor.paint()
    rect = editor.output.view.drawn[0]
    assert (rect.y, rect.height) == (1, 29)


def test_the_title_bar_is_stamped_on_the_first_row_after_each_paint() -> None:
    editor = _editor()
    editor.paint()
    editor.paint()
    stamps = [write for write in editor.output.output.writes if "\x1b[1;1H" in write]
    assert len(stamps) == 2
    assert "狸" in stamps[-1]
    assert "TANUKURA · BENTO" in _strip(stamps[-1])
    assert stamps[-1].startswith("\x1b7") and stamps[-1].endswith("\x1b8")


def test_an_inline_panel_keeps_its_hands_off_the_first_row() -> None:
    """Before the alternate screen, row 1 belongs to the launch banner in scrollback."""
    editor = _editor()
    editor.output._screen = False
    editor.paint()
    assert editor.output.output.writes == []


def test_the_panel_gains_the_status_row_and_leaves_the_title_to_the_top_row() -> None:
    editor = _editor()
    rows = editor.panel("⠋")
    assert "狸 TANUKURA" not in _strip(rows[0])
    assert "手裏剣" in _strip(rows[0])
    assert "ready" in _strip(rows[0])
    assert "⠋" not in _strip(rows[0])  # pax's spinner frame is not doubled up
    assert "ctrl+d drawer" in _strip(rows[0])
    assert "+/- width" not in _strip(rows[0])  # those keys type here, they do not resize
    assert rows[-1] == "pax panel ⠋"


def test_the_title_bar_stays_in_the_panel_when_the_top_row_is_unavailable() -> None:
    editor = bento_editor_class(_FakeEditor)(console=_Console(), output=_BareOutput(), panel=lambda glyph: (glyph,))
    assert editor._header_row is False
    assert "狸 TANUKURA · BENTO" in _strip(editor.panel("⠋")[0])


def test_the_drawer_takes_the_right_hand_columns() -> None:
    """Ctrl+D splits the window: pax keeps the left pane, the drawer owns the right one."""
    editor = _editor()
    editor.paint()
    stamp = editor.output.output.writes[-1]
    left_width = editor.bento.split_width(120)
    assert left_width == 71
    assert f"\x1b[2;{left_width + 1}H" in stamp  # the first row under the title bar
    assert f"\x1b[40;{left_width + 1}H" in stamp  # down to the terminal's last row
    assert "│" in _strip(stamp)
    assert stamp.startswith("\x1b7") and stamp.endswith("\x1b8")


def test_paxs_transcript_is_narrowed_to_the_left_pane() -> None:
    editor = _editor()
    editor.paint()
    rect = editor.output.view.drawn[0]
    assert (rect.width, rect.y, rect.height) == (71, 1, 29)


def test_the_surface_is_told_the_chat_width() -> None:
    editor = _editor()
    assert editor.output.size() == (71, 40)


def test_paxes_frame_sees_the_chat_width_and_the_real_console_back() -> None:
    """`frame()` builds its rows from `console.size`, so it must wrap and scroll in the left pane."""
    set_frame(ChatFrame(compute=ComputePanel()))
    editor = bento_editor_class(_SizedEditor)(console=_Console(), output=_Output(), panel=lambda glyph: (glyph,))
    assert editor.frame() == ("pax editor 71",)
    assert editor.console.size == (120, 40)
    editor.feed("ctrl-d", "\x04")
    assert editor.frame() == ("pax editor 120",)


def test_closing_the_drawer_hands_pax_the_whole_width_back() -> None:
    editor = _editor()
    editor.feed("ctrl-d", "\x04")
    assert editor.output.size() == (120, 40)
    editor.paint()
    assert editor.output.view.drawn[-1].width == 120
    assert not any("\x1b[2;" in write for write in editor.output.output.writes)


def test_a_narrow_terminal_keeps_the_drawer_in_the_panel() -> None:
    """Too little room for two panes is no reason to lose the drawer; it rides above the editor."""
    set_frame(ChatFrame(compute=ComputePanel()))
    editor = bento_editor_class(_FakeEditor)(
        console=_Console(size=(50, 20)), output=_Output(), panel=lambda glyph: (glyph,)
    )
    rows = editor.panel("⠋")
    assert "ctrl+d drawer" in _strip(rows[0])
    assert len(rows) > 2  # the status row, the drawer's spare rows, then pax's own


def test_an_idle_drawer_is_the_canvas_down_the_right_hand_column() -> None:
    """An empty drawer is the Wagara canvas, never a placeholder and never a missing drawer."""
    editor = _editor()
    split = editor.bento.split_column(120, 39)
    assert split is not None
    left_width, rows = split
    assert len(rows) == 39
    assert all(visual_cell_width(row) == 120 - left_width for row in rows)
    assert not any("compute · devices" in _strip(row) for row in rows)


def test_the_compute_panel_is_drawn_in_the_right_hand_column() -> None:
    editor = _editor()
    editor.bento.push_compute(ComputeSample(devices=(ComputeDevice("gpu0", sm_pct=42),)))
    editor.paint()
    assert "gpu0" in _strip(editor.output.output.writes[-1])


def test_paxes_own_panel_rows_are_kept() -> None:
    editor = _editor(panel=lambda glyph: (f"forks {glyph}", f"queue {glyph}"))
    assert editor.panel("x")[-2:] == ("forks x", "queue x")


def test_a_broken_drawer_falls_back_to_paxes_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    editor = _editor()

    def _boom(*args, **kwargs):
        raise RuntimeError("drawer exploded")

    monkeypatch.setattr(editor.bento, "status_rows", _boom)
    assert editor.panel("⠋") == ("pax panel ⠋",)
    monkeypatch.setattr(editor.bento, "split_column", _boom)
    editor.paint()
    assert editor.output.output.writes[-1].startswith("\x1b7\x1b[?2026h\x1b[1;1H")  # only the title bar


def test_an_editor_without_a_panel_callback_is_left_alone() -> None:
    editor = bento_editor_class(_FakeEditor)(console=_Console(), output=_Output(), panel=None)
    assert editor.panel is None


def test_the_screen_is_shared_between_editors() -> None:
    frame = ChatFrame(subtitle="shared")
    set_frame(frame)
    assert current_frame() is frame
    assert _editor(frame).bento is frame


def test_a_custom_panel_shows_up_in_the_drawer_column() -> None:
    frame = ChatFrame()
    frame.set_panels(DrawerPanel("tasks", "TASKS", lambda width, height: ["  running 1"]))
    editor = _editor(frame)
    editor.paint()
    stamped = _strip(editor.output.output.writes[-1])
    assert "TASKS" in stamped
    assert "running 1" in stamped


class _TickingEditor(_FakeEditor):
    """Stand-in with pax's refresh clock, so the takeover's frame cadence can be exercised."""

    base_wait = 1.0

    def __init__(self, *, console: _Console, output: _Output, panel=None, toolbar=None, **kwargs) -> None:
        super().__init__(console=console, output=output, panel=panel, toolbar=toolbar, **kwargs)
        self.now = 0.0
        self._animated_at = 0.0
        self._painted_at = 0.0

    def clock(self) -> float:
        return self.now

    def tick(self) -> float:
        """pax's idle cadence: one repaint a second."""
        self._painted_at = self.now
        return self.base_wait


def test_the_frame_clock_replaces_paxes_idle_cadence() -> None:
    """pax repaints once a second when idle; Tanukura hands it its own frame clock instead.

    Anything counted in frames — the spinner, the drawer's canvas — otherwise crawls the
    moment nobody types, which is exactly what the takeover is here to stop.
    """
    editor = bento_editor_class(_TickingEditor)(
        console=_Console(), output=_Output(), panel=lambda glyph: (f"panel {glyph}",)
    )
    assert editor.tick() == ANIM_FRAME_S
    # Marked animated, so pax does not fall back to its idle repaint.
    assert editor._animated_at == editor.now
    # Chrome stamped every frame: the drawer's canvas moves even when pax skips its diff.
    assert editor.output.output.writes[-1].startswith("\x1b7\x1b[?2026h")


def test_the_frame_clock_never_slows_a_faster_pax() -> None:
    """When pax wants a shorter wait than a frame, take pax's — never sleep past its cadence."""
    editor = bento_editor_class(_TickingEditor)(
        console=_Console(), output=_Output(), panel=lambda glyph: (f"panel {glyph}",)
    )
    editor.base_wait = 0.005
    assert editor.tick() == 0.005


class _IdlePaxEditor(_FakeEditor):
    """Stand-in running pax's real idle rule (`IDLE_REPAINT = 1.0`), so cadence can be measured."""

    def __init__(self, *, console: _Console, output: _Output, panel=None, toolbar=None, **kwargs) -> None:
        super().__init__(console=console, output=output, panel=panel, toolbar=toolbar, **kwargs)
        self.now = 0.0
        self.paints = 0
        self._animated_at = -math.inf
        self._painted_at = 0.0

    def clock(self) -> float:
        return self.now

    def tick(self) -> float:
        """pax's rule: paint when something animated happened in the last second, or a second passed."""
        now = self.clock()
        if now - self._animated_at < 1.0 or now - self._painted_at >= 1.0:
            self.paints += 1
            self._painted_at = now
        return 1.0


def test_the_takeover_paints_at_frame_rate_while_idle() -> None:
    """The whole point: two seconds of idling cost 60 frames, not the two pax would give."""
    editor = bento_editor_class(_IdlePaxEditor)(
        console=_Console(), output=_Output(), panel=lambda glyph: (f"panel {glyph}",)
    )
    for _ in range(60):
        editor.now += ANIM_FRAME_S
        editor.tick()
    assert editor.paints == 60

    # pax on its own paints at most twice in those two seconds — the crawl the takeover removes.
    plain = _IdlePaxEditor(console=_Console(), output=_Output(), panel=lambda glyph: (f"panel {glyph}",))
    for _ in range(60):
        plain.now += ANIM_FRAME_S
        plain.tick()
    assert plain.paints <= 2


def test_a_suspended_editor_keeps_paxes_cadence() -> None:
    """While the editor is parked nothing of ours is on screen, so pax keeps its own timing."""
    editor = bento_editor_class(_TickingEditor)(
        console=_Console(), output=_Output(), panel=lambda glyph: (f"panel {glyph}",)
    )
    editor._suspended = True
    assert editor.tick() == 1.0
    assert editor.output.output.writes == []


def test_installing_swaps_paxes_editor_for_ours(fake_pax: types.ModuleType) -> None:
    assert install_tui_takeover() is True
    assert issubclass(fake_pax.LivePrompt, BentoEditorMixin)
    assert fake_pax.LivePrompt is not _FakeEditor


def test_installing_twice_does_not_stack(fake_pax: types.ModuleType) -> None:
    assert install_tui_takeover() is True
    installed = fake_pax.LivePrompt
    assert install_tui_takeover() is False
    assert fake_pax.LivePrompt is installed


def test_the_kill_switch_skips_the_takeover(fake_pax: types.ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TANUKURA_NO_TUI_TAKEOVER", "1")
    assert install_tui_takeover() is False
    assert fake_pax.LivePrompt is _FakeEditor


def test_installing_without_pax_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pydantic_ai_pax", None)
    assert install_tui_takeover() is False


def test_the_caret_goes_back_where_pax_left_it() -> None:
    """The stamps write the drawer's last row last, which would park the caret in its corner."""
    editor = _editor()
    editor.paint()
    stamp = editor.output.output.writes[-1]
    assert stamp.startswith("\x1b7") and stamp.endswith("\x1b8")  # DECSC / DECRC around the chrome
    assert stamp.count("\x1b7") == 1 and stamp.count("\x1b8") == 1
