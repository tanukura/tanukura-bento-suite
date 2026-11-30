"""Which sections the drawer shows, and the chord that toggles each one.

The drawer stacks one section per entry in `DRAWER_PANELS`. All of them are on until the
user turns one off with its chord, and what is off is kept in `config.json` so a restart
does not undo it — the drawer is the user's, not the session's.

What is stored is the *hidden* set, not the shown one: a section added in a later version
then appears on its own instead of hiding until the config learns about it.
"""

from __future__ import annotations

from collections.abc import Iterable

from tanukura_bento.code_puppy.catalog import load_config, save_config

__all__ = ["DRAWER_PANELS", "PANEL_CHORDS", "load_hidden_panels", "save_hidden_panels"]

DRAWER_PANELS: tuple[str, ...] = ("gpu", "tokens", "tensor")
"""Every drawer section this version knows about, in the order the drawer stacks them."""

PANEL_CHORDS: tuple[tuple[str, str], ...] = (("ctrl-f", "gpu"), ("ctrl-t", "tokens"), ("alt-y", "tensor"))
# alt-y, not ctrl-y: pax binds ctrl-y to redo. The tensor section (tensor_panel.py) also
# answers alt-c (°C/°F) while it is shown; that chord lives in bento_editor._bento_feed.
"""The chord that toggles each section, in the order the drawer's chord row names them."""

_SETTING = "hidden_drawer_panels"


def load_hidden_panels() -> set[str]:
    """The sections the user has turned off; none of them until they say so."""
    try:
        stored = load_config().get("settings", {}).get(_SETTING)
    except Exception:  # noqa: BLE001 - a missing or broken config is never worth a broken prompt
        return set()
    if not isinstance(stored, list):
        return set()
    return {panel for panel in stored if isinstance(panel, str)}


def save_hidden_panels(hidden: Iterable[str]) -> None:
    """Remember what is off for the next session; a failed write is not worth a broken prompt."""
    try:
        config = load_config()
        config.setdefault("settings", {})[_SETTING] = sorted(set(hidden))
        save_config(config)
    except Exception:  # noqa: BLE001 - a read-only config directory must not stop the drawer
        pass
