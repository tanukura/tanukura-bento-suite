"""Tests for the Bento chat screen: header, drawer, spinner footer, compute hooks."""

from __future__ import annotations

import re

import pytest
from tanukura_tui.compute import ComputeDevice, ComputePanel, ComputeSample
from tanukura_tui.drawer import DRAWER_MAX_RATIO, DRAWER_MIN_RATIO, Drawer
from tanukura_tui.spinners import DEFAULT_SPINNER, SPINNER_FPS
from tanukura_tui.ui import visual_cell_width

from tanukura_bento.code_puppy.chat_tui import MIN_SPLIT_COLUMNS, ChatFrame, DrawerPanel

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _strip(line: str) -> str:
    return _ANSI.sub("", line)


def _strip_lines(lines: list[str]) -> list[str]:
    return [_strip(line) for line in lines]


def _device(
    name: str,
    *,
    utilisation: float = 0.0,
    memory: float = 0.0,
    temperature: float | None = None,
    remote: bool = False,
) -> ComputeDevice:
    """A device reading in the test's own words: utilisation in %, memory in GiB of 100."""
    return ComputeDevice(
        name,
        sm_pct=utilisation,
        vram_used_gb=memory,
        vram_total_gb=100.0 if memory else 0.0,
        temp_c=temperature,
        remote=remote,
    )


def _sample(*devices: ComputeDevice, **fields) -> ComputeSample:
    """One reading of the box; the fields are whatever the test is graphing."""
    return ComputeSample(devices=devices, **fields)


def _frame(**kwargs) -> ChatFrame:
    kwargs.setdefault("compute", ComputePanel())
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
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    assert frame.drawer.columns(120) == 40
    lines = frame.render(120, 40)
    assert any("[TENSOR]" in line for line in lines)


def test_an_idle_drawer_shows_its_tabs_and_their_empty_states() -> None:
    """Nothing to graph yet is no reason to hide the drawer, its tabs, or the canvas.

    A tab used to appear only once its panel had a sample. On login the remembered tab was
    therefore missing, the fallback landed on whichever panel registered first, and the main
    screen looked deleted with no chord able to bring it back.
    """
    frame = _frame()
    assert frame.available_panels() == ("tensor",)
    assert frame.drawer_columns(120) == 40
    assert len(frame.panel_rows(120)) == 5  # title bar, status row, spare rows, then the chord row

    lines = _strip_lines(frame.render(120, 40))
    assert any("[TENSOR]" in line for line in lines)
    assert any("no compute reading yet" in line for line in lines)  # a placeholder, not a blank
    assert "ctrl+d drawer 33%" in lines[-2]


def test_ctrl_d_collapses_the_drawer_and_leaves_a_tab() -> None:
    from tanukura_tui.ui import fg_hex, get_active_theme

    frame = _frame()
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    assert frame.handle_key("ctrl-d") == "drawer"
    assert frame.drawer.visible is False
    lines = frame.render(120, 40)
    assert not any("compute · devices" in line for line in lines)
    assert any("◧" in line for line in lines)
    footer = lines[-2]
    assert "ctrl+d Open Drawer" in _strip(footer)
    theme = get_active_theme()
    assert f"{fg_hex(theme.cream)}ctrl+d" in footer
    assert f"{fg_hex(theme.primary)}Open Drawer" in footer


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


def test_the_compute_hook_paints_the_drawer() -> None:
    frame = _frame()
    frame.push_compute(
        _sample(
            _device("gpu0", utilisation=42, memory=61, temperature=64),
            _device("spark-1", utilisation=88, memory=12, remote=True),
        )
    )
    lines = frame.render(120, 40)
    assert any("gpu0" in line for line in lines)
    assert any("spark-1" in line for line in lines)


def test_a_polled_source_feeds_the_drawer_each_frame() -> None:
    frame = _frame()
    frame.compute_source = lambda: _sample(_device("gpu0", utilisation=11, memory=22))
    frame.render(120, 40)
    assert [device.name for device in frame.compute.devices()] == ["gpu0"]
    assert any("gpu0" in line for line in frame.render(120, 40))


def test_a_panel_chord_selects_that_tab() -> None:
    """`alt+t` focuses the drawer and `Tab` switches tabs without stacking; `alt-m`/`alt-y`/`ctrl-f`/`ctrl-t` are removed."""
    frame = _frame()
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    frame.select_panel("tensor")
    assert frame.handle_key("alt-t") == "panel"
    assert frame.drawer_focus is True
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "emulator"
    lines = _strip_lines(frame.render(120, 40))
    assert any("[EMULATOR]" in line for line in lines)
    assert any("blaster" in line for line in lines)
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "tensor"
    assert not any("blaster" in line for line in _strip_lines(frame.render(120, 40)))
    assert frame.handle_key("alt-t") == "panel"
    assert frame.drawer_focus is False
    assert frame.handle_key("alt-m") is None
    assert frame.handle_key("alt-y") is None
    assert frame.handle_key("ctrl-f") is None
    assert frame.handle_key("ctrl-t") is None


def test_the_tab_strip_names_the_active_panel() -> None:
    frame = _frame()
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    assert any("[TENSOR] | EMULATOR" in line for line in _strip_lines(frame.render(120, 40)))
    frame.handle_key("alt-t")
    frame.handle_key("tab")
    assert any("TENSOR | [EMULATOR]" in line for line in _strip_lines(frame.render(120, 40)))


@pytest.mark.parametrize("width", [66, 100])
def test_every_tab_stays_readable_and_the_screen_fits(width: int) -> None:
    """66 columns is the narrow split; the drawer there is 22 cells and still names every tab."""
    frame = _frame()
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    for tab in ("tensor", "emulator"):
        frame.select_panel(tab)
        lines = frame.render(width, 24)
        assert len(lines) == 24
        assert all(visual_cell_width(line) <= width for line in lines)
        assert any(f"[{tab.upper()}]" in line for line in _strip_lines(lines))


def test_a_panel_covers_the_background_instead_of_resizing_it() -> None:
    """The Wagara canvas keeps its place: a panel paints over rows, it never reflows them."""
    frame = _frame(clock=lambda: 42.0)
    canvas_only = frame.drawer_rows(40, 12)
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    with_compute = frame.drawer_rows(40, 12)
    assert len(canvas_only) == len(with_compute) == 12
    assert "[TENSOR]" in _strip(with_compute[0])
    assert any("no compute reading yet" in _strip(row) for row in canvas_only)
    assert canvas_only[-1] == with_compute[-1]


def test_the_cycle_chords_wrap_and_have_aliases() -> None:
    frame = _frame()
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    assert frame.handle_key("alt-t") == "panel"
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "emulator"
    assert frame.handle_key("tab") == "panel"
    assert frame.active_panel == "tensor"  # wraps past the last tab


def test_the_number_chords_jump_to_a_tab_and_ignore_the_ones_past_the_end() -> None:
    frame = _frame()
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    assert frame.jump_panel(1) == "emulator"
    assert frame.active_panel == "emulator"
    assert frame.jump_panel(0) == "tensor"
    assert frame.active_panel == "tensor"
    assert frame.jump_panel(8) is None
    assert frame.active_panel == "tensor"


def test_a_tab_chord_never_reaches_the_prompt() -> None:
    """`alt+t` focus and focused `Tab` cycling are consumed, never typed into the prompt."""
    frame = ChatFrame()
    assert frame.handle_key("alt-t") == "panel"
    assert frame.handle_key("tab") == "panel"
    assert frame.prompt == ""


def test_a_remembered_tab_that_is_gone_falls_back_to_the_first() -> None:
    frame = _frame(active_panel="emulator")  # the host never installed an emulator panel
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    lines = _strip_lines(frame.render(120, 40))
    assert any("[TENSOR]" in line for line in lines)
    assert frame.active_panel == "tensor"


def test_every_tab_exists_before_any_panel_has_a_sample() -> None:
    frame = ChatFrame(compute=ComputePanel(), active_panel="tensor")
    assert frame.available_panels() == ("tensor",)
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    assert frame.available_panels() == ("tensor", "emulator")
    lines = _strip_lines(frame.render(120, 40))
    assert any("[TENSOR]" in line for line in lines)
    assert any("no compute reading yet" in line for line in lines)


def test_tab_walks_every_dashboard_and_comes_back_to_the_main_one() -> None:
    frame = _frame()
    frame.add_panel(DrawerPanel("emulator", "EMULATOR", lambda width, height: ["  blaster"]))
    frame.select_panel("tensor")
    assert frame.handle_key("alt-t") == "panel"
    seen = []
    for _ in range(2):
        assert frame.handle_key("tab") == "panel"
        seen.append(frame.active_panel)
    assert seen == ["emulator", "tensor"]


def test_a_focus_chord_opens_a_closed_drawer() -> None:
    frame = _frame()
    frame.drawer.visible = False
    assert frame.handle_key("alt-t") == "panel"
    assert frame.drawer.visible is True
    assert frame.drawer_focus is True
    assert frame.active_panel == "tensor"


def test_a_panel_the_table_does_not_know_still_gets_a_tab() -> None:
    """A host that adds its own panel gets the same tab, without a code change here."""
    frame = _frame()
    frame.set_panels(DrawerPanel("tasks", "TASKS", lambda width, height: ["  running 1"]))
    lines = _strip_lines(frame.render(120, 40))
    assert any("[TASKS]" in line for line in lines)
    assert any("running 1" in line for line in lines)


def test_the_panel_opens_with_the_title_bar_and_tanukuras_own_motif() -> None:
    rows = _frame(subtitle="qwen3-coder").panel_rows(120)
    assert "狸 TANUKURA · BENTO · qwen3-coder" in _strip(rows[0])
    assert "手裏剣" in _strip(rows[1])
    assert "ready" in _strip(rows[1])
    assert "⠋" not in _strip(rows[1])  # pax's spinner frame is not doubled up


def test_the_panel_keeps_the_drawer_under_the_status_row() -> None:
    frame = _frame()
    frame.push_compute(_sample(_device("gpu0", utilisation=42, memory=61, temperature=64)))
    rows = frame.panel_rows(120)
    assert len(rows) == 5
    assert any("[TENSOR]" in _strip(line) for line in rows[2:])
    assert any("gpu0" in _strip(line) for line in rows[2:])


def test_the_panel_can_hand_the_title_to_the_top_row() -> None:
    """The takeover pins the wordmark on row 1, so the panel must not draw it twice."""
    frame = _frame(subtitle="qwen3-coder")
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
    rows = frame.panel_rows(120, title=False)
    assert not any("狸 TANUKURA" in _strip(line) for line in rows)
    assert "手裏剣" in _strip(rows[0])
    assert any("gpu0" in _strip(line) for line in rows[1:])


def test_the_drawer_names_its_chords_on_its_own_bottom_row() -> None:
    """The footer keeps the toggle; the drawer lists active live chords in cream/red."""
    rows = _frame().panel_rows(120)
    assert "ctrl+d drawer" in _strip(rows[1])
    assert "alt←/→" not in _strip(rows[1])
    bottom = _strip(rows[-1])
    assert "ctrl+d drawer" in bottom
    assert "alt+t focus" in bottom
    assert "alt←/→ width" in bottom
    assert "alt+m" not in bottom
    assert "alt+y" not in bottom
    assert "alt+s" not in bottom
    assert "alt+/-" not in bottom
    assert "alt+p" not in bottom
    assert "ctrl+f" not in bottom
    assert "ctrl+t" not in bottom


@pytest.mark.parametrize(
    ("width", "expected"),
    [
        (14, "ctrl+d drawer"),
        (24, "ctrl+d drawer"),
        (30, "ctrl+d drawer · alt+t focus"),
        (45, "ctrl+d drawer · alt+t focus · alt←/→ width"),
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
    frame.push_compute(_sample(_device("gpu0", utilisation=42, memory=61, temperature=64)))
    for line in frame.panel_rows(width):
        assert visual_cell_width(line) <= max(24, width)


def test_a_panel_can_be_swapped_for_another() -> None:
    frame = _frame()
    frame.set_panels(DrawerPanel("tasks", "TASKS", lambda width, height: ["  running 1"]))
    lines = frame.render(120, 40)
    assert any("TASKS" in line for line in lines)
    assert any("running 1" in line for line in lines)
    assert not any("compute · devices" in line for line in lines)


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
    frame = ChatFrame(compute=ComputePanel())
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
    frame.push_compute(_sample(_device("gpu0", utilisation=42)))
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
    frame = ChatFrame(compute=ComputePanel())
    frame.append("a clean conversation row", role="user")
    lines = frame.render(120, 40)
    left_width, _ = frame.pane_geometry(120, 40)
    braille = {chr(code) for code in range(0x2800, 0x2900)}

    for row in lines[2:-2]:
        assert not (set(_strip(row)[:left_width]) & braille)
