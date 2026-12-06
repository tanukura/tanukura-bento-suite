"""Which panels the drawer can show, the chords that pick one, and the tab strip.

The drawer shows one panel at a time behind a tab strip. Stacking every section was
fine with three of them, but Easel and Relay would leave nothing readable at 66
columns, so a panel is a tab now. `alt+t` toggles keyboard focus between Code Puppy
chat and the drawer; once focused on the drawer, `Tab` cycles the top tabs, `Shift+Tab`
jumps between bento boxes on the active tab, and `↑`/`↓` flows continuously across every
bento box on the tab. The tab that was last picked is kept in `config.json`, so a restart
comes back to it — and falls back to the first tab when that panel is gone.

`TENSOR` leads, because a drawer that opens on the cluster is the one worth looking at
first. The old GPU tab and token tab were two halves of one question, so they are one
live `COMPUTE` dashboard.

A panel this table does not know yet (a cartridge's, or one a host adds) still gets a
tab: it sorts after the known ones, labelled with its id in capitals.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from tanukura_tui.canvas import default_role_sgr
from tanukura_tui.drawer import clamp_ratio
from tanukura_tui.ui import ANSI_BOLD, ANSI_NORMAL_INTENSITY, ANSI_RESET, fg_hex, get_active_theme, visual_cell_width

from tanukura_bento.code_puppy.catalog import load_config, save_config

__all__ = [
    "BENTO_JUMP_KEYS",
    "DRAWER_FOCUS_KEYS",
    "DRAWER_PANELS",
    "FAVORITE_TOGGLE_KEYS",
    "LEGEND_TOGGLE_KEYS",
    "PANEL_CHORDS",
    "PANEL_CYCLE_BACK_KEYS",
    "PANEL_CYCLE_KEYS",
    "PANEL_JUMP_KEYS",
    "PANEL_PRESENT_KEYS",
    "PANEL_SCOPE_KEYS",
    "PANEL_SCRUB_BACK_KEYS",
    "PANEL_SCRUB_FWD_KEYS",
    "PANEL_TABS",
    "format_hotkey_hint",
    "load_active_panel",
    "load_drawer_ratio",
    "panel_after",
    "panel_at",
    "render_tab_strip",
    "save_active_panel",
    "save_drawer_ratio",
    "tab_label",
    "tab_order",
]

DRAWER_PANELS: tuple[str, ...] = ("tensor", "tts", "rom_genie", "emulator", "tui_config")
"""Every drawer panel this version knows about, in tab order."""

PANEL_TABS: dict[str, str] = {
    "tensor": "TENSOR",
    "tts": "TTS",
    "rom_genie": "ROM GENIE",
    "emulator": "EMULATOR",
    "tui_config": "TUI CONFIGURATIONS",
}
"""The name on each tab."""

PANEL_CHORDS: tuple[tuple[str, str], ...] = ()
"""Direct panel chords (removed — `alt+t` focuses the drawer and `Tab` cycles top tabs)."""

PANEL_CYCLE_KEYS: tuple[str, ...] = ("tab",)
PANEL_CYCLE_BACK_KEYS: tuple[str, ...] = ()
"""Cycle the top drawer tabs with `Tab` while the drawer has keyboard focus."""

BENTO_JUMP_KEYS: tuple[str, ...] = ("shift-tab", "backtab", "s-tab")
"""Jump between bento boxes on the active drawer tab while focused."""

DRAWER_FOCUS_KEYS: tuple[str, ...] = ("alt-t", "alt+t")
"""Toggle interactive keyboard focus between Code Puppy chat and the drawer (`Esc` also returns to chat)."""

LEGEND_TOGGLE_KEYS: tuple[str, ...] = ("alt-l",)
"""Show/hide `凡 LEGEND` on the `TENSOR` tab when Legend is enabled in `TUI CONFIGURATIONS`."""

FAVORITE_TOGGLE_KEYS: tuple[str, ...] = ("alt-f", "alt+f")
"""Toggle favorite on the highlighted ROM Genie Cheat Code (pinned to top in alphabetical group order)."""

PANEL_JUMP_KEYS: tuple[str, ...] = ()
"""Direct numeric tab jump chords (unused; `Tab` cycles top tabs while drawer is focused)."""

PANEL_SCOPE_KEYS: tuple[str, ...] = ()
"""Timeline zoom keys (backed out — COMPUTE runs live)."""

PANEL_SCRUB_BACK_KEYS: tuple[str, ...] = ()
PANEL_SCRUB_FWD_KEYS: tuple[str, ...] = ()
PANEL_PRESENT_KEYS: tuple[str, ...] = ()
"""Timeline scrubbing keys (backed out — COMPUTE runs live)."""


def format_hotkey_hint(key: str, action: str) -> str:
    """Format a hotkey hint with the key command in cream and the action in red."""
    theme = get_active_theme()
    cream = fg_hex(theme.cream)
    red = fg_hex(theme.primary)
    return f"{cream}{key}{ANSI_RESET} {red}{action}{ANSI_RESET}"

_SETTING = "active_drawer_panel"
_WIDTH_SETTING = "drawer_width_ratio"


def tab_order(available: Iterable[str] | None = None) -> tuple[str, ...]:
    """Panels in `DRAWER_PANELS` order, then any this table does not know yet."""
    if available is None:
        return DRAWER_PANELS
    order = list(available)
    known = [panel_id for panel_id in DRAWER_PANELS if panel_id in order]
    extra = [panel_id for panel_id in order if panel_id not in DRAWER_PANELS]
    return tuple(known + extra)


def tab_label(panel_id: str) -> str:
    """The short name on a tab: `tensor` → `TENSOR`, and an unknown panel by its id in capitals."""
    return PANEL_TABS.get(panel_id, panel_id.upper())


def panel_at(available: Iterable[str], index: int) -> str | None:
    """The panel in slot `index` (0-based), or `None` when there is no such tab."""
    order = tab_order(available)
    return order[index] if 0 <= index < len(order) else None


def panel_after(available: Iterable[str], current: str | None, step: int) -> str | None:
    """The panel `step` tabs along from `current`, wrapping; `None` when there are no tabs."""
    order = tab_order(available)
    if not order:
        return None
    if current not in order:
        return order[0]
    return order[(order.index(current) + step) % len(order)]


def render_tab_strip(
    available: Iterable[str],
    active: str | None,
    width: int,
    labels: dict[str, str] | None = None,
) -> str:
    """The tab row: the active tab in brackets, windowed so it stays visible when narrow.

    At 66 columns the drawer is 22 cells, so `[TENSOR] COMPUTE` fits with room to spare. A
    third panel does not, and then the tabs nearest the active one are kept and the far ones
    dropped rather than clipping the tab the user is looking at — the active tab is always
    shown, even when it is the only one with room. `labels` names a panel this table does not
    know (a host's, or a cartridge's) with its own title instead of its id.
    """
    order = tab_order(available)
    if not order or width <= 0:
        return ""
    names = labels or {}
    # An `active` that is not on the strip means the first tab is the one showing, which is
    # the same fallback `ChatFrame` makes, so bracket that rather than showing no bracket.
    shown = active if active in order else order[0]

    theme = get_active_theme()
    primary = fg_hex(theme.primary)
    cream = fg_hex(theme.cream)

    def plain_cell(panel_id: str) -> str:
        label = names.get(panel_id) or tab_label(panel_id)
        return f"[{label}]" if panel_id == shown else label

    def styled_cell(panel_id: str) -> str:
        text = plain_cell(panel_id)
        if panel_id == shown:
            return f"{ANSI_BOLD}{primary}{text}{ANSI_NORMAL_INTENSITY}{ANSI_RESET}"
        return f"{cream}{text}{ANSI_RESET}"

    sep_plain = " | "
    sep_styled = f"{default_role_sgr('muted')}{sep_plain}{ANSI_RESET}"
    sep_cost = len(sep_plain)

    index = order.index(shown)
    active_plain = plain_cell(shown)
    used = visual_cell_width(active_plain)
    if used > width:  # not even the active tab fits: show as much of it as there is room for
        return f"{ANSI_BOLD}{primary}{active_plain[:width]}{ANSI_NORMAL_INTENSITY}{ANSI_RESET}"
    picked = [index]
    for distance in range(1, len(order)):
        for slot in (index + distance, index - distance):
            if not 0 <= slot < len(order):
                continue
            cost = visual_cell_width(plain_cell(order[slot])) + sep_cost
            if used + cost > width:
                continue
            picked.append(slot)
            used += cost
    return sep_styled.join(styled_cell(order[slot]) for slot in sorted(picked))


def load_active_panel() -> str | None:
    """The tab last picked, or `None` when nothing usable was remembered."""
    try:
        stored = load_config().get("settings", {}).get(_SETTING)
    except Exception:  # noqa: BLE001 - a missing or broken config is never worth a broken prompt
        return None
    return stored if isinstance(stored, str) and stored else None


def _read_config_no_sync() -> dict:
    try:
        return load_config(sync_appearance=False)
    except TypeError:
        return load_config()


def save_active_panel(panel_id: str) -> None:
    """Remember the picked tab for the next session; a failed write must not stop the drawer."""
    try:
        config = _read_config_no_sync()
        config.setdefault("settings", {})[_SETTING] = panel_id
        save_config(config)
    except Exception:  # noqa: BLE001 - a read-only config directory must not stop the drawer
        pass


def load_drawer_ratio() -> float | None:
    """The drawer width ratio last set (clamped), or `None` when nothing usable was remembered."""
    try:
        stored = load_config().get("settings", {}).get(_WIDTH_SETTING)
    except Exception:  # noqa: BLE001 - a missing or broken config is never worth a broken prompt
        return None
    if isinstance(stored, bool) or not isinstance(stored, (int, float)):
        return None
    value = float(stored)
    if not math.isfinite(value) or value <= 0:
        return None
    if value > 1.0:
        value /= 100.0
    return clamp_ratio(value)


def save_drawer_ratio(ratio: float) -> None:
    """Remember the drawer's width ratio for the next session; a failed write must not stop the drawer."""
    try:
        config = _read_config_no_sync()
        config.setdefault("settings", {})[_WIDTH_SETTING] = clamp_ratio(ratio)
        save_config(config)
    except Exception:  # noqa: BLE001 - a read-only config directory must not stop the drawer
        pass
