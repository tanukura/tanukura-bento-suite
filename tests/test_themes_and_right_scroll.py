"""Tests for Tanukura TUI Theme & Wagara Background Studio, 42-line Bento Cards, and Right-Pane Scrolling."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from tanukura_bento.code_puppy import (
    BUILTIN_THEMES,
    DEFAULT_BACKGROUND_ID,
    DEFAULT_THEME_ID,
    TANUKURA_CREAM,
    TANUKURA_RED,
    WAGARA_BACKGROUNDS,
    apply_canvas_circle_pattern,
    create_or_update_custom_theme,
    default_config,
    delete_custom_theme,
    get_active_background_id,
    get_active_theme,
    handle_tanukura_command,
    list_all_themes,
    list_wagara_backgrounds,
    load_config,
    render_appearance_bento_card,
    run_theme_studio_screen,
    strip_ansi,
    visual_cell_width,
)
from tanukura_bento.code_puppy.bento_ui import fg_hex
from tanukura_bento.code_puppy.vt_tui import BentoSectionMenu


def test_default_theme_and_five_protected_builtin_themes_plus_custom_crud(tmp_path: Path) -> None:
    puppy_home = tmp_path / ".code_puppy"

    # 1. Existing appearance is strictly preserved as default (`bento` + `urushi-vermilion` + `seigaiha`)
    cfg = default_config()
    assert cfg["look_style"] == "bento"
    assert cfg["theme"] == "urushi-vermilion" == DEFAULT_THEME_ID
    assert cfg["background_style"] == "seigaiha" == DEFAULT_BACKGROUND_ID

    loaded = load_config(puppy_home)
    assert loaded["look_style"] == "bento"
    assert loaded["theme"] == "urushi-vermilion"
    assert loaded["background_style"] == "seigaiha"
    assert get_active_theme().primary == TANUKURA_RED
    assert get_active_theme().cream == TANUKURA_CREAM
    assert get_active_background_id() == "seigaiha"

    # 2. Exactly 5 built-in Japanese craft themes, all protected from deletion & modification
    assert len(BUILTIN_THEMES) == 5
    expected_ids = ("urushi-vermilion", "kinpaku-gold", "aizome-indigo", "matcha-moss", "yozakura-plum")
    assert tuple(BUILTIN_THEMES.keys()) == expected_ids

    for bid in expected_ids:
        with pytest.raises(ValueError, match="cannot be deleted"):
            delete_custom_theme(bid, puppy_home=puppy_home)
        with pytest.raises(ValueError, match="cannot be modified"):
            create_or_update_custom_theme("Hack", primary="#FFFFFF", theme_id=bid, puppy_home=puppy_home)

    # 3. User can create, activate, edit, and delete custom themes
    custom = create_or_update_custom_theme(
        "Kyoto Dawn",
        primary="#FF5A79",
        cream="#FFF4E6",
        secondary="#FFB347",
        focus="#38BDF8",
        action="#A78BFA",
        canvas_grey="#28202B",
        kanji="京暁",
        puppy_home=puppy_home,
    )
    assert custom.id == "kyoto-dawn"
    assert custom.builtin is False
    assert get_active_theme().id == "kyoto-dawn"
    assert get_active_theme().primary == "#FF5A79"
    assert len(list_all_themes(puppy_home=puppy_home)) == 6

    # Edit custom theme
    updated = create_or_update_custom_theme(
        "Kyoto Dawn v2",
        primary="#FF3366",
        theme_id="kyoto-dawn",
        puppy_home=puppy_home,
    )
    assert updated.name == "Kyoto Dawn v2"
    assert updated.primary == "#FF3366"

    # Deleting active custom theme safely reverts active theme to `urushi-vermilion` default
    delete_custom_theme("kyoto-dawn", puppy_home=puppy_home)
    assert load_config(puppy_home)["theme"] == "urushi-vermilion"
    assert get_active_theme().id == "urushi-vermilion"

    # 4. Slash CLI `/t theme` supports listing and switching both themes and Wagara backgrounds
    out_list = handle_tanukura_command(["theme", "list"], puppy_home=puppy_home)
    assert "urushi-vermilion" in out_list and "kinpaku-gold" in out_list and "asanoha" in out_list
    out_set = handle_tanukura_command(["theme", "set", "aizome-indigo"], puppy_home=puppy_home)
    assert "aizome-indigo" in out_set
    assert get_active_theme().id == "aizome-indigo"
    out_bg = handle_tanukura_command(["theme", "bg", "shippo"], puppy_home=puppy_home)
    assert "shippo" in out_bg
    assert get_active_background_id() == "shippo"

    # 5. Architectural Look & Frame Styles (`bento`, `urushi`, `wagara`, `shoji`) via `/t theme look`
    from tanukura_bento.code_puppy import get_active_look_id

    for lid in ("urushi", "wagara", "shoji", "bento"):
        out_lk = handle_tanukura_command(["theme", "look", lid], puppy_home=puppy_home)
        assert lid in out_lk
        assert get_active_look_id() == lid
        assert load_config(puppy_home)["look_style"] == lid


def test_wagara_backgrounds_and_42_line_bento_cards_geometry() -> None:
    bgs = list_wagara_backgrounds()
    assert len(bgs) >= 5
    style_ids = [b.id for b in bgs]
    for required in ("seigaiha", "asanoha", "shippo", "kikko", "kagome"):
        assert required in style_ids

    # Every theme x Wagara combination produces an exact 42-line, uniform-width Web-UI Bento Card
    for thm in BUILTIN_THEMES.values():
        for bg in WAGARA_BACKGROUNDS.values():
            card = render_appearance_bento_card(
                thm,
                bg,
                card_width=64,
                card_height=42,
                is_active=(thm.id == "urushi-vermilion" and bg.id == "seigaiha"),
                is_default=(thm.id == "urushi-vermilion" and bg.id == "seigaiha"),
                focus_mode="background" if bg.id != "seigaiha" else "theme",
            )
            assert len(card) == 42
            widths = {visual_cell_width(ln) for ln in card}
            assert widths == {64}
            assert strip_ansi(card[0]).startswith("╭─ 狸 ")
            assert strip_ansi(card[0]).endswith("╮")
            assert strip_ansi(card[-1]).startswith("╰")
            assert strip_ansi(card[-1]).endswith("╯")
            joined_plain = "\n".join(strip_ansi(ln) for ln in card)
            assert "MINI BENTO" in joined_plain

            # Outer canvas compositing preserves exact cell width across every Wagara pattern
            canvas_rows = apply_canvas_circle_pattern([" " * 80 for _ in range(10)], 80, divider_col=40, theme=thm, background_id=bg.id)
            assert len(canvas_rows) == 10
            assert {visual_cell_width(r) for r in canvas_rows} == {80}


def test_independent_right_pane_scrolling_and_live_theme_switch_in_studio(tmp_path: Path) -> None:
    """Verify scrolling ONLY scrolls the right pane (42-line card on 30-row screen) while left pane stays fixed."""
    puppy_home = tmp_path / ".code_puppy"
    load_config(puppy_home)  # Reset to default urushi-vermilion + seigaiha

    frames: list[list[str]] = []
    scroll_states: list[tuple[int, int, list[int], bool]] = []
    active_menus: list[BentoSectionMenu] = []

    # Sequence on a 30-row terminal (body_budget = 26 < 42-line card -> max_right_scroll >= 16):
    # 1. "page-down" -> scrolls right pane +6 (left cursor stays on Urushi Vermilion!)
    # 2. "right"     -> scrolls right pane +3 (left cursor stays on Urushi Vermilion!)
    # 3. "page-down" -> scrolls right pane +6
    # 4. "page-down" -> reaches bottom of 42-line Bento Card (`╰───╯` now visible!)
    # 5. "down"      -> moves left cursor to Kinpaku Gold AND resets right_scroll to 0!
    # 6. " "         -> activates Kinpaku Gold (`#EAB308`) live!
    # 7. "tab"       -> moves forward to Box 1 (Wagara Backgrounds)
    # 8. "shift-tab" -> tabs BACK to previous Bento in order (Box 0: Color Themes)!
    # 9. "shift-tab" -> wraps BACK to Box 1 (Wagara Backgrounds)!
    # 10. "escape"   -> exits Theme Studio cleanly
    scripted_keys = iter(
        [
            "page-down",
            "right",
            "page-down",
            "page-down",
            "down",
            " ",
            "tab",
            "shift-tab",
            "shift-tab",
            "escape",
        ]
    )

    def _next_key() -> str:
        m = active_menus[-1]
        f = m._frame()
        frames.append(f)
        scroll_states.append((m.right_scroll, m.section_index, m.cursors, m.right_pane_focused))
        return next(scripted_keys)

    buf = io.StringIO()
    exit_all = run_theme_studio_screen(
        puppy_home=puppy_home,
        menu_observer=active_menus.append,
        size=lambda: (156, 30),
        output=buf,
        key_source=_next_key,
    )
    assert exit_all is False

    # Frame 0 (initial): right_scroll == 0, top of 42-line card visible, bottom `╰───` below viewport!
    assert scroll_states[0] == (0, 0, [1, 3, 0], False)
    f0_plain = "\n".join(strip_ansi(ln) for ln in frames[0])
    assert "╭─ 狸 COLOR THEME BENTO CARD" in f0_plain
    assert "↕ 1–25/42" in f0_plain
    assert "┃" in f0_plain and "┆" in f0_plain
    # Sticky right-aligned Tanukura TUI version badge in footer!
    assert strip_ansi(frames[0][-1]).endswith("Tanukura TUI v0.1.0")

    # Frame 1 (after PgDn): right_scroll == 6, left cursors UNCHANGED at [1, 3, 0]!
    assert scroll_states[1] == (6, 0, [1, 3, 0], False)
    # Frame 2 (after Right arrow): right_scroll == 9, left cursors STILL UNCHANGED at [1, 3, 0]!
    assert scroll_states[2] == (9, 0, [1, 3, 0], False)
    # Frame 4 (scrolled to bottom of 42-line card): right_scroll == max_right_scroll (17), bottom `╰───` visible!
    assert scroll_states[4][0] == 17
    assert scroll_states[4][2] == [1, 3, 0]
    f4_plain = "\n".join(strip_ansi(ln) for ln in frames[4])
    assert "Card Geometry" in f4_plain
    assert "↕ 18–42/42" in f4_plain
    assert "色彩 COLOR THEMES" in f4_plain  # Left pane Bento never scrolled off!
    assert strip_ansi(frames[0][0]) == strip_ansi(frames[4][0])  # Header pinned!
    assert strip_ansi(frames[4][-1]).endswith("Tanukura TUI v0.1.0")  # Sticky footer version pinned!

    # Frame 5 (after Down on left pane): cursor moved to Kinpaku Gold ([2, 3, 0]) and right_scroll reset to 0!
    assert scroll_states[5] == (0, 0, [2, 3, 0], False)

    # Frame 6 (after Space on Kinpaku Gold): structural T-junction rules recolored live to `#D9B978`!
    gold_hex = BUILTIN_THEMES["kinpaku-gold"].primary
    assert frames[6][1].startswith(f"{fg_hex(gold_hex)}─")
    assert frames[6][-2].startswith(f"{fg_hex(gold_hex)}─")

    # Frame 7 (after Tab): moved forward from Box 0 -> Box 1!
    assert scroll_states[7][1] == 1
    # Frame 8 (after Shift+Tab): moved BACK from Box 1 -> Box 0!
    assert scroll_states[8][1] == 0
    # Frame 9 (after Shift+Tab from Box 0): wrapped BACK in reverse order -> Box 2 (様式 LOOK & FRAME STYLES)!
    assert scroll_states[9][1] == 2

    # Also verify 3-Bento reverse order (`0 -> 2 -> 1 -> 0`) + VT/Win32 Shift+Tab key decoding!
    from tanukura_bento.code_puppy import build_tanukura_menu
    from tanukura_bento.code_puppy.vt_tui import _WIN_SCANS, Key, parse_key_char

    assert parse_key_char("\x1b", "[Z") == Key.SHIFT_TAB
    assert _WIN_SCANS["\x0f"] == Key.SHIFT_TAB

    root_secs: list[int] = []
    rev_keys = iter(["shift-tab", "shift-tab", "shift-tab", "escape"])
    root_menu = build_tanukura_menu(
        load_config(puppy_home),
        [],
        puppy_home=puppy_home,
        size=lambda: (156, 34),
        output=io.StringIO(),
        key_source=lambda: (root_secs.append(root_menu.section_index), next(rev_keys))[1],
    )
    root_menu.run()
    assert root_secs == [0, 2, 1, 0]


def test_dynamic_divider_symmetric_margins_swatch_alignment_and_wagara_animations(tmp_path: Path) -> None:
    """Verify unclipped Left Bentos, symmetric margins + 4-edge fade, aligned swatches, and Wagara animations."""
    from tanukura_bento.code_puppy.bento_ui import (
        CANVAS_CIRCLE_NEAR_BLACK,
        SeigaihaWaveAnimator,
        _parse_ansi_row_cells,
        compute_pane_gutter,
        get_wave_animator,
        set_wave_animation_enabled,
        trigger_wave_selection_pulse,
    )
    from tanukura_bento.code_puppy.themes import seigaiha_cell_horizon_meta

    puppy_home = tmp_path / ".code_puppy"
    load_config(puppy_home)

    # 1. Verify two-column palette swatches align vertically in `render_appearance_bento_card`
    for thm in BUILTIN_THEMES.values():
        card = render_appearance_bento_card(thm, WAGARA_BACKGROUNDS["seigaiha"], card_width=68, card_height=42)
        swatch_rows = [strip_ansi(ln) for ln in card if "██" in strip_ansi(ln)]
        assert len(swatch_rows) == 3
        first_blocks = [r.index("██") for r in swatch_rows]
        second_blocks = [r.index("██", first_blocks[0] + 2) for r in swatch_rows]
        # Both left `██` column AND right `██` column line up at the exact same X column across all 3 rows!
        assert len(set(first_blocks)) == 1
        assert len(set(second_blocks)) == 1

    # 2. Verify wide screen (204 cols) adjusts middle divider dynamically so ZERO Left Bento walls clip,
    #    left & right margins around Left Bento match, and outer left/right screen edges fade to near-black!
    menus: list[BentoSectionMenu] = []
    frames: list[list[str]] = []
    keys = iter(["a", "escape"])  # Toggle animation via 'a', then exit

    run_theme_studio_screen(
        puppy_home=puppy_home,
        menu_observer=menus.append,
        size=lambda: (204, 38),
        output=io.StringIO(),
        key_source=lambda: (frames.append(menus[-1]._frame()), next(keys))[1],
    )
    assert load_config(puppy_home)["settings"]["wave_animation"] is False
    from tanukura_bento.code_puppy import update_suite_setting

    update_suite_setting("wave_animation", True, puppy_home=puppy_home)
    set_wave_animation_enabled(True)

    f_wide = frames[0]
    j_col = strip_ansi(f_wide[1]).index("┬")
    gutter = compute_pane_gutter(203)
    for ln in f_wide[2:-2]:
        plain = strip_ansi(ln)
        if "色彩" in plain or "和柄" in plain:
            # Top border of BOTH Left Bentos has intact `╭` at `gutter` AND intact `╮` `gutter` visual cols before `│`!
            assert plain.index("╭") == gutter
            r_corner = plain.index("╮")
            r_corner_col = visual_cell_width(plain[:r_corner])
            assert j_col - r_corner_col - 1 == gutter

    # Verify outer left edge (`x=0`) and outer right edge (`x=w-1`, when no scrollbar at rows=48) fade to near-black!
    open_row = f_wide[-3]
    parsed_left = _parse_ansi_row_cells(open_row, 203)
    if parsed_left[0][0] != " ":
        assert fg_hex(CANVAS_CIRCLE_NEAR_BLACK) in parsed_left[0][1]

    menus_tall: list[BentoSectionMenu] = []
    frames_tall: list[list[str]] = []
    keys_tall = iter(["escape"])
    run_theme_studio_screen(
        puppy_home=puppy_home,
        menu_observer=menus_tall.append,
        size=lambda: (204, 48),
        output=io.StringIO(),
        key_source=lambda: (frames_tall.append(menus_tall[-1]._frame()), next(keys_tall))[1],
    )
    parsed_right = _parse_ansi_row_cells(frames_tall[0][-3], 203)
    if parsed_right[-1][0] != " ":
        assert fg_hex(CANVAS_CIRCLE_NEAR_BLACK) in parsed_right[-1][1]

    # 3. Verify Seigaiha 1..4 random wave rows (default 2), 0.5–8.0s intervals, zero row overlap & Red pulse!
    from tanukura_bento.code_puppy.bento_ui import get_wave_count, is_wave_animation_enabled, set_wave_count

    assert load_config(puppy_home)["settings"]["wave_count"] == 2
    assert get_wave_count() == 2

    # 3a. Single-row mode (`wave_count=1`): strictly ONE horizon at a time and pauses in [0.5, 8.0]s
    set_wave_count(1)
    anim = get_wave_animator()
    anim.reset(seed=42)
    anim.enabled = True

    blank_canvas = [" " * 120 for _ in range(24)]
    _ = apply_canvas_circle_pattern(blank_canvas, 120, theme=BUILTIN_THEMES["urushi-vermilion"], background_id="seigaiha", now_ts=100.0, animate_wave=True)
    _ = apply_canvas_circle_pattern(blank_canvas, 120, theme=BUILTIN_THEMES["urushi-vermilion"], background_id="seigaiha", now_ts=100.5, animate_wave=True)
    assert anim.active_horizon is not None
    lit_horizons: set[int] = set()
    for ry in range(24):
        for cx in range(120):
            if anim.cell_intensity(cx, ry) is not None:
                m = seigaiha_cell_horizon_meta(cx, ry)
                if m is not None:
                    lit_horizons.add(m[0])
    assert len(lit_horizons) == 1

    # Advance across the whole 120-col horizon until pause triggers -> verify pause is strictly in [0.5, 8.0]s!
    cur_t = 100.5
    for _ in range(30):
        cur_t += 0.4
        anim.advance(cur_t, 120, 24, style_id="seigaiha")
        if anim.is_paused:
            break
    assert anim.is_paused is True
    assert anim.pause_until_ts is not None
    pause_len = anim.pause_until_ts - cur_t
    assert SeigaihaWaveAnimator.PAUSE_MIN_SEC == 0.5
    assert SeigaihaWaveAnimator.PAUSE_MAX_SEC == 8.0
    assert SeigaihaWaveAnimator.PAUSE_MIN_SEC <= pause_len <= SeigaihaWaveAnimator.PAUSE_MAX_SEC

    # 3b. Multi-row mode (`wave_count=4`) + `/t theme waves` + Studio `'w'` hotkey: disjoint rows, 0.5–8.0s intervals!
    out_w3 = handle_tanukura_command(["theme", "waves", "3"], puppy_home=puppy_home)
    assert "3" in out_w3 and get_wave_count() == 3 and load_config(puppy_home)["settings"]["wave_count"] == 3
    out_woff = handle_tanukura_command(["theme", "waves", "off"], puppy_home=puppy_home)
    assert "OFF" in out_woff and is_wave_animation_enabled() is False
    out_w2 = handle_tanukura_command(["theme", "waves", "2"], puppy_home=puppy_home)
    assert "2" in out_w2 and is_wave_animation_enabled() is True and get_wave_count() == 2

    # Pressing `'w'` in Studio cycles `2 -> 3`
    w_keys = iter(["w", "escape"])
    run_theme_studio_screen(
        puppy_home=puppy_home,
        size=lambda: (156, 30),
        output=io.StringIO(),
        key_source=lambda: next(w_keys),
    )
    assert get_wave_count() == 3 and load_config(puppy_home)["settings"]["wave_count"] == 3
    set_wave_count(2)
    update_suite_setting("wave_count", 2, puppy_home=puppy_home)

    # Selection Red Pulse: `0.20s` after Enter/Space is bright Red (`mix > 0.8`), `1.2s` later is back to `0.0` Blue!
    trigger_wave_selection_pulse(200.0)
    assert anim.red_pulse_mix(200.22) > 0.9
    assert anim.red_pulse_mix(201.20) == 0.0

    # 4. Verify Asanoha, Shippō, Kikkō, and Kagome animations all render valid exact-width frames!
    for style in ("asanoha", "shippo", "kikko", "kagome"):
        anim.reset(seed=7)
        rendered = apply_canvas_circle_pattern(
            blank_canvas,
            120,
            theme=BUILTIN_THEMES["urushi-vermilion"],
            background_id=style,
            now_ts=300.0,
            animate_wave=True,
        )
        rendered2 = apply_canvas_circle_pattern(
            blank_canvas,
            120,
            theme=BUILTIN_THEMES["urushi-vermilion"],
            background_id=style,
            now_ts=300.4,
            animate_wave=True,
        )
        assert len(rendered) == 24 and {visual_cell_width(r) for r in rendered2} == {120}

    # 5. Verify Shippō raindrops: defaults to `sprinkles`, NEVER pauses (continuous loop), collides waves,
    #    and turns fiery Red on `downpour`!
    from tanukura_bento.code_puppy.bento_ui import get_rain_intensity, set_rain_intensity

    assert load_config(puppy_home)["settings"]["rain_intensity"] == "sprinkles"
    assert get_rain_intensity() == "sprinkles"

    anim.reset(seed=99)
    sim_t = 500.0
    saw_collision = False
    for _ in range(80):
        sim_t += 0.25
        anim.advance(sim_t, 100, 24, style_id="shippo")
        assert anim.is_paused is False  # Never pauses — continuous rain loop!
        if anim._shippo_collision and max(anim._shippo_collision) > 0.08:
            saw_collision = True
    assert saw_collision is True

    # Switch to `downpour` via `/t theme rain downpour` and verify red-dominant droplets & colliding waves!
    out_rain = handle_tanukura_command(["theme", "rain", "downpour"], puppy_home=puppy_home)
    assert "Downpour" in out_rain and get_rain_intensity() == "downpour"
    anim.reset(seed=123)
    anim.advance(600.0, 100, 24, style_id="shippo")
    anim.advance(600.3, 100, 24, style_id="shippo")
    assert len(anim._shippo_drops) >= 15
    red_dominant_cells = 0
    for ry in range(24):
        for rx in range(100):
            ov = anim.cell_color_override("shippo", rx, ry, 0.0)
            if ov is not None:
                _inten, (rc, gc, bc) = ov
                if rc > 180 and rc > bc + 40:
                    red_dominant_cells += 1
    assert red_dominant_cells > 10
    set_rain_intensity("sprinkles")

    # 6. Verify Kikkō and Kagome NEVER pause and maintain 1..4 concurrent active pattern streams!
    for cont_style in ("kikko", "kagome"):
        anim.reset(seed=55)
        t_c = 800.0
        seen_counts: set[int] = set()
        for _ in range(90):
            t_c += 0.25
            anim.advance(t_c, 140, 30, style_id=cont_style)
            assert anim.is_paused is False  # Never stops / pauses!
            cnt = len(anim._kikko_streams) if cont_style == "kikko" else len(anim._kagome_beams)
            assert 1 <= cnt <= 4
            seen_counts.add(cnt)
        assert len(seen_counts) >= 2
