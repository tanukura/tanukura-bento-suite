"""VT100/ANSI full-screen TUI engine re-exported from standalone `tanukura-tui`."""

from __future__ import annotations

from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path

ensure_tanukura_tui_on_path()

from tanukura_tui.engine import (  # noqa: E402
    _ESC_SEQS,
    _WIN_SCANS,
    ANIM_POLL_S,
    COLLAPSE_PREVIEW_BELOW,
    DEFAULT_POLL_S,
    BentoMenu,
    BentoMenuItem,
    BentoMenuResult,
    BentoPager,
    BentoPagerResult,
    BentoSection,
    BentoSectionMenu,
    BentoTextInput,
    BentoTextInputResult,
    Key,
    _resolve_dynamic_left_width,
    bento_terminal_session,
    compose_framed_screen,
    get_terminal_size,
    join_two_columns,
    parse_key_char,
    read_key,
    slice_scrollable_right_pane,
    truncate_ansi_cells,
    write_pinned_frame,
)

__all__ = [
    "ANIM_POLL_S",
    "COLLAPSE_PREVIEW_BELOW",
    "DEFAULT_POLL_S",
    "BentoMenu",
    "BentoMenuItem",
    "BentoMenuResult",
    "BentoPager",
    "BentoPagerResult",
    "BentoSection",
    "BentoSectionMenu",
    "BentoTextInput",
    "BentoTextInputResult",
    "Key",
    "_ESC_SEQS",
    "_WIN_SCANS",
    "_resolve_dynamic_left_width",
    "bento_terminal_session",
    "compose_framed_screen",
    "get_terminal_size",
    "join_two_columns",
    "parse_key_char",
    "read_key",
    "slice_scrollable_right_pane",
    "truncate_ansi_cells",
    "write_pinned_frame",
]
