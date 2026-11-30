"""Tests for the Bento chat screen: header, drawer, spinner footer, GPU hooks."""

from __future__ import annotations

import re

import pytest
from tanukura_tui.drawer import DRAWER_MAX_RATIO, DRAWER_MIN_RATIO, Drawer
from tanukura_tui.gpu import GpuPanel, GpuSample
from tanukura_tui.spinners import DEFAULT_SPINNER, SPINNER_FPS
from tanukura_tui.tokens import TokenPanel, TokenSample
from tanukura_tui.ui import visual_cell_width

from tanukura_bento.code_puppy.chat_tui import MIN_SPLIT_COLUMNS, ChatFrame, DrawerPanel

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _strip(line: str) -> str:
    return _ANSI.sub("", line)


def _strip_lines(lines: list[str]) -> list[str]:
    return [_strip(line) for line in lines]


def _frame(**kwargs) -> ChatFrame:
    kwargs.setdefault("gpu", GpuPanel())
    kwargs.setdefault("tokens", TokenPanel())
    frame = ChatFrame(**kwargs)
    frame.append("hello there", role="user")
    frame.append("hi! 狸 here.", role="assistant")
    return frame


@pytest.mark.parametrize(("width", "height"), [(79, 24), (120, 40), (46, 22), (24, 5), (200, 50)])
def test_the_frame_fills_the_screen_without_overflowing(width: int, height: int) -> None:
    lines = _frame().render(width, height)
    assert len(lines) == height
    for line in lines:
        assert visual_cell_width(line) <= width


def test_the_header_carries_the_wordmark_and_subtitle() -> None:
    lines = _frame(subtitle="qwen3-coder").render(120, 40)
    assert "狸" in lines[0]
    assert "qwen3-coder" in lines[0]


def test_the_conversation_stops_on_the_spinner_line() -> None:
    lines = _frame().render(120, 40)
    spinner_row, footer_row = lines[-2], lines[-1]
    assert "手裏剣" in spinner_row
    assert "ready" in spinner_row
    assert "ctrl+d" in spinner_row
    assert "enter send" in footer_row


def test_the_drawer_takes_a_third_by_default() -> None:
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    assert frame.drawer.columns(120) == 40
    lines = frame.render(120, 40)
    assert any("GPU · sparks" in line for line in lines)


def test_an_idle_drawer_still_takes_its_columns_and_shows_the_canvas() -> None:
    """Nothing to graph yet is no reason to hide the drawer: its spare rows are the Wagara canvas."""
    frame = _frame()
    assert frame.panels == []
    assert frame.drawer_columns(120) == 40
    assert len(frame.panel_rows(120)) == 5  # title bar, status row, spare rows, then the chord row

    lines = frame.render(120, 40)
    assert not any("GPU · sparks" in line for line in lines)
    assert not any("no GPU samples yet" in line for line in lines)
    assert "ctrl+d drawer 33%" in _strip(lines[-2])


def test_ctrl_d_collapses_the_drawer_and_leaves_a_tab() -> None:
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    assert frame.handle_key("ctrl-d") == "drawer"
    assert frame.drawer.visible is False
    lines = frame.render(120, 40)
    assert not any("GPU · sparks" in line for line in lines)
    assert any("◧" in line for line in lines)
    assert "closed" in lines[-2]


def test_the_width_chords_resize_within_the_band() -> None:
    """`alt+←` widens (the divider moves left), `alt+→` narrows; plain `+`/`-` are text."""
    frame = _frame()
    frame.handle_key("alt-left")
    assert frame.drawer.ratio > 0.33
    frame.handle_key("alt-right")
    frame.handle_key("alt-right")
    assert DRAWER_MIN_RATIO <= frame.drawer.ratio <= DRAWER_MAX_RATIO
    assert frame.drawer.ratio < 0.33
    for _ in range(20):
        frame.handle_key("alt-left")
    assert frame.drawer.ratio == DRAWER_MAX_RATIO
    for _ in range(20):
        frame.handle_key("alt-right")
    assert frame.drawer.ratio == DRAWER_MIN_RATIO


def test_plain_plus_and_minus_do_not_resize_the_drawer() -> None:
    """They type into the prompt, so a screen that also resized on them would fight the user."""
    frame = _frame()
    for key in ("+", "=", "-", "_"):
        assert frame.handle_key(key) is None
    assert frame.drawer.ratio == 0.33


def test_the_gpu_hook_paints_the_drawer() -> None:
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42, memory=61, temperature=64))
    frame.push_gpu(GpuSample("spark-1", utilisation=88, memory=12, remote=True))
    lines = frame.render(120, 40)
    assert any("gpu0" in line for line in lines)
    assert any("spark-1" in line for line in lines)


def test_a_polled_source_feeds_the_drawer_each_frame() -> None:
    frame = _frame()
    frame.gpu_source = lambda: [GpuSample("gpu0", utilisation=11, memory=22)]
    frame.render(120, 40)
    assert frame.gpu.devices() == ("gpu0",)
    assert any("gpu0" in line for line in frame.render(120, 40))


def test_a_polled_token_source_feeds_the_drawer_each_frame() -> None:
    frame = _frame(tokens=TokenPanel(), token_source=lambda: TokenSample(context_tokens=1500, context_window=200_000))
    lines = _strip_lines(frame.render(120, 40))
    assert any("tokens · context" in line for line in lines)
    assert any("1.5k/200k" in line for line in lines)


def test_a_section_chord_hides_and_shows_only_that_section() -> None:
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    frame.push_tokens(TokenSample(context_tokens=10, context_window=100))
    assert frame.handle_key("ctrl-f") == "panel"
    assert frame.hidden == {"gpu"}
    lines = _strip_lines(frame.render(120, 40))
    assert not any("GPU · sparks" in line for line in lines)
    assert any("tokens · context" in line for line in lines)
    assert frame.handle_key("ctrl-f") == "panel"
    assert frame.hidden == set()
    assert any("GPU · sparks" in line for line in _strip_lines(frame.render(120, 40)))


def test_a_section_covers_the_background_instead_of_resizing_it() -> None:
    """The Wagara canvas keeps its place: a section paints over rows, it never reflows them."""
    frame = _frame(clock=lambda: 42.0)
    canvas_only = frame.drawer_rows(40, 12)
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    with_gpu = frame.drawer_rows(40, 12)
    frame.push_tokens(TokenSample(context_tokens=1000, context_window=200_000))
    with_both = frame.drawer_rows(40, 12)
    assert len(canvas_only) == len(with_gpu) == len(with_both) == 12
    assert "GPU · sparks" in _strip(with_gpu[0])
    assert "GPU · sparks" not in _strip(canvas_only[0])
    assert canvas_only[-1] == with_gpu[-1] == with_both[-1]  # the chord row is pinned either way
    assert canvas_only[-3:] == with_gpu[-3:] == with_both[-3:]  # the background never moves
    frame.toggle_panel("gpu")
    frame.toggle_panel("tokens")
    assert frame.drawer_rows(40, 12) == canvas_only  # and comes back exactly as it was


def test_a_hidden_section_is_remembered_by_the_frame() -> None:
    frame = _frame(hidden={"tokens"})
    frame.push_tokens(TokenSample(context_tokens=10, context_window=100))
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    lines = _strip_lines(frame.render(120, 40))
    assert any("GPU · sparks" in line for line in lines)
    assert not any("tokens · context" in line for line in lines)


def test_any_section_can_be_toggled_by_name() -> None:
    """A host that adds its own section gets the same toggle, without a code change here."""
    frame = _frame()
    frame.set_panels(DrawerPanel("tasks", "TASKS", lambda width, height: ["  running 1"]))
    assert frame.toggle_panel("tasks") is False
    assert not any("TASKS" in line for line in _strip_lines(frame.render(120, 40)))
    assert frame.toggle_panel("tasks") is True
    assert any("TASKS" in line for line in _strip_lines(frame.render(120, 40)))


def test_the_panel_opens_with_the_title_bar_and_tanukuras_own_motif() -> None:
    rows = _frame(subtitle="qwen3-coder").panel_rows(120)
    assert "狸 TANUKURA · BENTO · qwen3-coder" in _strip(rows[0])
    assert "手裏剣" in _strip(rows[1])
    assert "ready" in _strip(rows[1])
    assert "⠋" not in _strip(rows[1])  # pax's spinner frame is not doubled up


def test_the_panel_keeps_the_drawer_under_the_status_row() -> None:
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42, memory=61, temperature=64))
    rows = frame.panel_rows(120)
    assert len(rows) == 5  # title bar, status row, drawer heading, device row, chord row
    assert any("GPU · sparks" in _strip(line) for line in rows[2:])
    assert any("gpu0" in _strip(line) for line in rows[2:])


def test_the_panel_can_hand_the_title_to_the_top_row() -> None:
    """The takeover pins the wordmark on row 1, so the panel must not draw it twice."""
    frame = _frame(subtitle="qwen3-coder")
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    rows = frame.panel_rows(120, title=False)
    assert not any("狸 TANUKURA" in _strip(line) for line in rows)
    assert "手裏剣" in _strip(rows[0])
    assert any("gpu0" in _strip(line) for line in rows[1:])


def test_the_drawer_names_its_chords_on_its_own_bottom_row() -> None:
    """The footer keeps the toggle; the drawer itself lists what it listens for."""
    rows = _frame().panel_rows(120)
    assert "ctrl+d drawer" in _strip(rows[1])
    assert "alt←/→" not in _strip(rows[1])
    assert "ctrl+d drawer" in _strip(rows[-1])
    assert "alt←/→ width" in _strip(rows[-1])
    assert "ctrl+f gpu" in _strip(rows[-1])
    assert "ctrl+t tokens" in _strip(rows[-1])


@pytest.mark.parametrize(
    ("width", "expected"),
    [
        (14, "ctrl+d drawer"),
        (24, "ctrl+d drawer"),
        (30, "ctrl+d drawer · alt←/→ width"),
        (60, "ctrl+d drawer · alt←/→ width · ctrl+f gpu · ctrl+t tokens"),
    ],
)
def test_the_chord_row_sheds_items_before_it_overflows(width: int, expected: str) -> None:
    """A narrow drawer keeps the toggle and drops whole items, rather than cutting a chord in half."""
    row = _strip(_frame().drawer_hint_row(width))
    assert row.strip() == expected
    assert visual_cell_width(row) == width


def test_a_closed_drawer_leaves_the_title_bar_and_the_status_row() -> None:
    frame = _frame()
    frame.drawer.visible = False
    assert len(frame.panel_rows(120)) == 2


def test_a_closed_drawer_leaves_just_the_status_row_without_the_title() -> None:
    frame = _frame()
    frame.drawer.visible = False
    rows = frame.panel_rows(120, title=False)
    assert len(rows) == 1
    assert "ready" in _strip(rows[0])


@pytest.mark.parametrize("width", [24, 46, 79, 120, 200])
def test_the_panel_never_overflows_the_width(width: int) -> None:
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42, memory=61, temperature=64))
    for line in frame.panel_rows(width):
        assert visual_cell_width(line) <= max(24, width)


def test_a_panel_can_be_swapped_for_another() -> None:
    frame = _frame()
    frame.set_panels(DrawerPanel("tasks", "TASKS", lambda width, height: ["  running 1"]))
    lines = frame.render(120, 40)
    assert any("TASKS" in line for line in lines)
    assert any("running 1" in line for line in lines)
    assert not any("GPU · sparks" in line for line in lines)


def test_typing_then_submitting_hands_the_text_over() -> None:
    frame = ChatFrame()
    for key in "hello":
        assert frame.handle_key(key) is None
    assert frame.prompt == "hello"
    assert frame.handle_key("backspace") is None
    assert frame.prompt == "hell"
    assert frame.handle_key("enter") == "submit"
    assert frame.take_prompt() == "hell"
    assert frame.prompt == ""


def test_ctrl_c_cancels_and_escape_clears() -> None:
    frame = ChatFrame()
    frame.handle_key("x")
    assert frame.handle_key("escape") == "dismiss"
    frame.handle_key("y")
    assert frame.handle_key("ctrl-c") == "cancel"


def test_the_spinner_defaults_to_the_ninja_star_and_can_be_swapped() -> None:
    frame = _frame()
    assert frame.spinner == DEFAULT_SPINNER
    assert "手裏剣" in frame.render(120, 40)[-2]
    frame.set_spinner("桜")
    assert frame.spinner == "sakura"
    assert "桜" in frame.render(120, 40)[-2]


def test_the_spinner_animates_between_frames() -> None:
    """A later frame lands on a later tick, so the motif moves with the clock, not the repaint."""
    frame = _frame()
    frame.set_spinner("katana")
    frame.epoch = 0.0
    rows = set()
    for step in range(6):
        frame.clock = lambda step=step: step * 0.1
        rows.add(frame.render(120, 40)[-2])
    assert len(rows) > 1


def test_the_drawer_can_be_constructed_with_a_different_ratio() -> None:
    frame = _frame(drawer=Drawer(ratio=0.5))
    assert frame.drawer.columns(120) == 60
    assert frame.render(120, 40)[-2].count("%") >= 1


def test_a_long_transcript_keeps_the_tail_visible() -> None:
    frame = ChatFrame()
    for index in range(500):
        frame.append(f"line {index}")
    lines = frame.render(120, 24)
    assert not any("line 0" in line for line in lines)
    assert any("line 499" in line for line in lines)
    assert len(frame.transcript) <= frame.max_transcript


def test_the_wheel_scrolls_the_conversation_and_reports_it() -> None:
    frame = ChatFrame()
    for index in range(200):
        frame.append(f"line {index}")

    assert frame.handle_key("scroll-up") == "scroll"
    assert frame.scroll == 3
    rows = frame.render(120, 24)
    assert "↑3" in rows[-2]
    assert any("line 196" in line for line in rows)

    assert frame.handle_key("scroll-down") == "scroll"
    assert frame.scroll == 0
    assert "↑" not in frame.render(120, 24)[-2]


def test_scrolling_back_reaches_the_top_and_stops() -> None:
    frame = ChatFrame()
    for index in range(200):
        frame.append(f"line {index}")

    for _ in range(400):
        frame.handle_key("scroll-up")

    rows = frame.render(120, 24)
    assert any("line 0" in line for line in rows)
    assert frame.scroll == len(frame.transcript) - (frame.pane_geometry(120, 24)[1] - 1)


def test_new_output_pulls_the_view_back_to_the_bottom() -> None:
    frame = ChatFrame()
    for index in range(100):
        frame.append(f"line {index}")
    frame.handle_key("scroll-up")
    frame.handle_key("scroll-up")
    assert frame.scroll > 0

    frame.append("fresh answer")
    assert frame.scroll == 0
    assert any("fresh answer" in line for line in frame.render(120, 24))


def test_page_keys_page_the_drawer() -> None:
    frame = ChatFrame(gpu=GpuPanel())
    frame.set_panels(DrawerPanel("log", "LOG", lambda width, height: [f"row {index}" for index in range(80)]))
    frame.render(120, 40)

    assert frame.handle_key("page-down") == "drawer-scroll"
    assert frame.drawer_scroll == 3
    assert frame.handle_key("page-down") == "drawer-scroll"
    assert frame.drawer_scroll == 6
    for _ in range(10):
        frame.handle_key("page-up")
    assert frame.drawer_scroll == 0


def test_the_screen_splits_only_while_the_drawer_is_out() -> None:
    frame = _frame()
    assert frame.splits(120) is True
    assert frame.pane_widths(120) == (71, 40)
    assert frame.split_width(120) == 71

    frame.drawer.visible = False
    assert frame.splits(120) is False
    assert frame.pane_widths(120) == (120, 0)
    assert frame.split_width(120) == 120
    assert frame.split_column(120, 20) is None


def test_a_narrow_terminal_does_not_split() -> None:
    """Under `MIN_SPLIT_COLUMNS` the chat pane would be too thin to live beside the drawer."""
    frame = _frame()
    assert frame.splits(MIN_SPLIT_COLUMNS - 1) is False
    assert frame.split_width(MIN_SPLIT_COLUMNS - 1) == MIN_SPLIT_COLUMNS - 1
    assert frame.split_column(MIN_SPLIT_COLUMNS - 1, 20) is None


def test_the_split_column_is_exactly_the_right_hand_side() -> None:
    """The takeover writes it at `left_width + 1`, so it must fill the rest of the row."""
    frame = _frame()
    frame.push_gpu(GpuSample("gpu0", utilisation=42))
    split = frame.split_column(120, 20)
    assert split is not None
    left_width, rows = split
    assert left_width == 71
    assert len(rows) == 20
    assert all(visual_cell_width(row) == 120 - left_width for row in rows)
    assert all("│" in _strip(row) for row in rows)
    assert any("gpu0" in _strip(row) for row in rows)


def test_the_status_row_advances_the_animation_once() -> None:
    """The tick is read off the clock, so two draws in one frame never double-step it."""
    frame = _frame()
    frame.epoch = 0.0
    frame.clock = lambda: 1.0
    rows = frame.status_rows(120)
    assert frame.tick == int(SPINNER_FPS)
    frame.status_rows(120)
    assert frame.tick == int(SPINNER_FPS)
    assert len(rows) == 1
    assert "ctrl+d drawer" in _strip(rows[0])
    assert "+/- width" not in _strip(rows[0])


def test_the_chat_pane_is_calm_and_the_drawer_keeps_the_wagara() -> None:
    frame = ChatFrame(gpu=GpuPanel())
    frame.append("a clean conversation row", role="user")
    lines = frame.render(120, 40)
    left_width, _ = frame.pane_geometry(120, 40)
    braille = {chr(code) for code in range(0x2800, 0x2900)}

    for row in lines[2:-2]:
        assert not (set(_strip(row)[:left_width]) & braille)
