"""Tests for the drawer's tabs: which panel is on, what the tab row says, and what is kept.

The drawer shows one panel at a time, so these pin the table itself — the tab order, the
chords that pick a tab, the windowing that keeps the active tab visible at 22 cells, and
the setting that brings the same tab back next session. `TENSOR` leads, and the old GPU and
token tabs are one `COMPUTE` dashboard now.
"""

from __future__ import annotations

import pytest

from tanukura_bento.code_puppy import drawer_panels


def _config(monkeypatch: pytest.MonkeyPatch, config: dict, *, write=None) -> None:
    """Point the module at a stand-in config, and at a recording writer when one is given."""
    monkeypatch.setattr(drawer_panels, "load_config", lambda: config)
    if write is not None:
        monkeypatch.setattr(drawer_panels, "save_config", write)


def test_the_drawer_opens_on_the_cluster() -> None:
    """The first tab is the one worth looking at first, so the cluster leads the drawer."""
    assert drawer_panels.DRAWER_PANELS[0] == "tensor"


def test_the_old_gpu_and_token_tabs_are_now_tensor_and_emulator() -> None:
    assert "gpu" not in drawer_panels.DRAWER_PANELS
    assert "tokens" not in drawer_panels.DRAWER_PANELS
    assert "compute" not in drawer_panels.DRAWER_PANELS
    assert drawer_panels.PANEL_TABS == {
        "tensor": "TENSOR",
        "tts": "TTS",
        "rom_genie": "ROM GENIE",
        "emulator": "EMULATOR",
        "tui_config": "TUI CONFIGURATIONS",
    }


def test_the_tabs_are_the_known_panels_in_order() -> None:
    assert drawer_panels.tab_order() == drawer_panels.DRAWER_PANELS
    assert [drawer_panels.tab_label(panel) for panel in drawer_panels.DRAWER_PANELS] == [
        "TENSOR",
        "TTS",
        "ROM GENIE",
        "EMULATOR",
        "TUI CONFIGURATIONS",
    ]


def test_a_panel_the_table_does_not_know_sorts_last() -> None:
    """A cartridge's panel keeps its own tab instead of being dropped on the floor."""
    assert drawer_panels.tab_order(["relay", "emulator", "easel"]) == ("emulator", "relay", "easel")
    assert drawer_panels.tab_label("easel") == "EASEL"


def test_every_known_panel_is_reachable() -> None:
    """`alt+m`/`alt+y`/`ctrl+f`/`ctrl+t` are removed; `alt+t` focuses drawer and `Tab` cycles every tab."""
    assert drawer_panels.PANEL_CHORDS == ()
    assert drawer_panels.DRAWER_FOCUS_KEYS == ("alt-t", "alt+t")
    assert drawer_panels.PANEL_CYCLE_KEYS == ("tab",)
    tabs = drawer_panels.DRAWER_PANELS
    current = tabs[0]
    visited = {current}
    for _ in tabs:
        current = drawer_panels.panel_after(tabs, current, 1)
        visited.add(current)
    assert visited == set(tabs)


def test_tab_cycles_and_wraps_back_to_the_main_screen() -> None:
    """`Tab` (while focused) walks every dashboard and wraps back home."""
    assert drawer_panels.PANEL_CYCLE_KEYS[0] == "tab"
    tabs = drawer_panels.DRAWER_PANELS
    walked = [drawer_panels.panel_after(tabs, panel, 1) for panel in tabs]
    assert walked == list(tabs[1:]) + [tabs[0]]


def test_only_live_drawer_chords_are_bound() -> None:
    """Timeline chords and `alt+m`/`alt+y`/`ctrl+f`/`ctrl+t` are unbound; `alt+t` + `Tab` + `Shift+Tab` + `alt+f` rule."""
    assert drawer_panels.PANEL_CHORDS == ()
    assert drawer_panels.DRAWER_FOCUS_KEYS == ("alt-t", "alt+t")
    assert drawer_panels.PANEL_CYCLE_KEYS == ("tab",)
    assert "shift-tab" in drawer_panels.BENTO_JUMP_KEYS
    assert "alt-f" in drawer_panels.FAVORITE_TOGGLE_KEYS
    assert drawer_panels.PANEL_SCOPE_KEYS == ()
    assert drawer_panels.PANEL_SCRUB_BACK_KEYS == ()
    assert drawer_panels.PANEL_SCRUB_FWD_KEYS == ()
    assert drawer_panels.PANEL_PRESENT_KEYS == ()


def test_panel_at_counts_tabs_and_ignores_the_ones_past_the_end() -> None:
    assert drawer_panels.panel_at(("tensor", "compute"), 0) == "tensor"
    assert drawer_panels.panel_at(("tensor", "compute"), 1) == "compute"
    assert drawer_panels.panel_at(("tensor", "compute"), 2) is None
    assert drawer_panels.panel_at(("tensor", "compute"), -1) is None


def test_panel_after_wraps_both_ways() -> None:
    tabs = ("tensor", "compute")
    assert drawer_panels.panel_after(tabs, "tensor", 1) == "compute"
    assert drawer_panels.panel_after(tabs, "compute", 1) == "tensor"
    assert drawer_panels.panel_after(tabs, "tensor", -1) == "compute"
    assert drawer_panels.panel_after(tabs, "gone", 1) == "tensor"
    assert drawer_panels.panel_after((), "tensor", 1) is None


def _plain(text: str) -> str:
    import re

    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_the_tab_strip_brackets_the_active_tab() -> None:
    from tanukura_tui.ui import fg_hex, get_active_theme

    raw = drawer_panels.render_tab_strip(("tensor", "compute"), "compute", 40)
    assert _plain(raw) == "TENSOR | [COMPUTE]"
    theme = get_active_theme()
    # Selected tab (brackets + word) is red (theme.primary); inactive tab is cream.
    assert f"{fg_hex(theme.primary)}[COMPUTE]" in raw
    assert f"{fg_hex(theme.cream)}TENSOR" in raw


def test_the_tab_strip_keeps_the_active_tab_visible_at_66_columns() -> None:
    """The drawer is 22 cells there: both tabs fit, a third must not clip the active one."""
    assert _plain(drawer_panels.render_tab_strip(("tensor", "compute"), "compute", 22)) == "TENSOR | [COMPUTE]"
    strip = _plain(drawer_panels.render_tab_strip(("tensor", "compute", "easel", "relay"), "compute", 26))
    assert strip == "TENSOR | [COMPUTE] | EASEL"  # the near neighbours stay; the far tab is what gets dropped


def test_the_tab_strip_shows_the_active_tab_even_when_nothing_else_fits() -> None:
    assert _plain(drawer_panels.render_tab_strip(("tensor", "compute"), "compute", 4)) == "[COM"
    assert drawer_panels.render_tab_strip((), "tensor", 22) == ""
    assert drawer_panels.render_tab_strip(("tensor",), "tensor", 0) == ""


def test_the_tab_strip_brackets_the_first_tab_when_the_active_one_is_gone() -> None:
    """Same fallback the frame makes, so the strip never shows a drawer with no active tab."""
    assert _plain(drawer_panels.render_tab_strip(("tensor", "compute"), "gone", 22)) == "[TENSOR] | COMPUTE"


def test_a_panel_the_table_does_not_know_can_name_its_own_tab() -> None:
    labels = {"easel": "EASEL · 2 queued"}
    strip = _plain(drawer_panels.render_tab_strip(("tensor", "easel"), "easel", 40, labels))
    assert strip == "TENSOR | [EASEL · 2 queued]"
    assert _plain(drawer_panels.render_tab_strip(("tensor", "easel"), "tensor", 40, labels)) == "[TENSOR] | EASEL · 2 queued"


def test_nothing_is_remembered_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {}})
    assert drawer_panels.load_active_panel() is None


def test_the_remembered_tab_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {"active_drawer_panel": "compute"}})
    assert drawer_panels.load_active_panel() == "compute"


def test_a_broken_config_remembers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> dict:
        raise OSError("no home directory")

    monkeypatch.setattr(drawer_panels, "load_config", boom)
    assert drawer_panels.load_active_panel() is None


def test_a_junk_setting_remembers_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {"active_drawer_panel": ["tensor"]}})
    assert drawer_panels.load_active_panel() is None


def test_saving_writes_the_tab_and_leaves_the_rest_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    written: dict = {}
    _config(monkeypatch, {"settings": {"theme": "wagara"}}, write=written.update)
    drawer_panels.save_active_panel("compute")
    assert written["settings"]["active_drawer_panel"] == "compute"
    assert written["settings"]["theme"] == "wagara"


def test_a_failed_save_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_config: dict) -> None:
        raise OSError("read only")

    _config(monkeypatch, {"settings": {}}, write=boom)
    drawer_panels.save_active_panel("compute")  # a read-only config must not stop the drawer


def test_no_drawer_width_is_remembered_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {}})
    assert drawer_panels.load_drawer_ratio() is None


def test_the_remembered_drawer_width_comes_back_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, {"settings": {"drawer_width_ratio": 0.43}})
    assert drawer_panels.load_drawer_ratio() == pytest.approx(0.43)

    # Whole percentages and out-of-band values normalize cleanly into [0.20, 0.50].
    _config(monkeypatch, {"settings": {"drawer_width_ratio": 45}})
    assert drawer_panels.load_drawer_ratio() == pytest.approx(0.45)

    _config(monkeypatch, {"settings": {"drawer_width_ratio": 0.9}})
    assert drawer_panels.load_drawer_ratio() == pytest.approx(0.50)

    _config(monkeypatch, {"settings": {"drawer_width_ratio": 0.05}})
    assert drawer_panels.load_drawer_ratio() == pytest.approx(0.20)


@pytest.mark.parametrize("junk", ["43%", True, False, 0, -0.3, float("nan"), float("inf"), [0.4]])
def test_junk_drawer_width_remembers_nothing(monkeypatch: pytest.MonkeyPatch, junk: object) -> None:
    _config(monkeypatch, {"settings": {"drawer_width_ratio": junk}})
    assert drawer_panels.load_drawer_ratio() is None


def test_saving_drawer_width_writes_clamped_ratio_and_keeps_other_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: dict = {}
    _config(monkeypatch, {"settings": {"active_drawer_panel": "compute"}}, write=written.update)
    drawer_panels.save_drawer_ratio(0.43)
    assert written["settings"]["drawer_width_ratio"] == pytest.approx(0.43)
    assert written["settings"]["active_drawer_panel"] == "compute"


def test_a_failed_drawer_width_save_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_config: dict) -> None:
        raise OSError("read only")

    _config(monkeypatch, {"settings": {}}, write=boom)
    drawer_panels.save_drawer_ratio(0.43)


def test_drawer_width_and_panel_round_trip_through_real_config_json(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real load_config/save_config round-trip: load_config must not drop drawer settings."""
    monkeypatch.setenv("TANUKURA_PUPPY_HOME", str(tmp_path))
    drawer_panels.save_active_panel("compute")
    drawer_panels.save_drawer_ratio(0.43)
    assert drawer_panels.load_active_panel() == "compute"
    assert drawer_panels.load_drawer_ratio() == pytest.approx(0.43)
