"""Specification card & syntax-highlighted JSON renderer re-exported from standalone `tanukura-tui`."""

from __future__ import annotations

from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path

ensure_tanukura_tui_on_path()

from tanukura_tui.spec_view import (  # noqa: E402
    render_formatted_standards,
    render_highlighted_json,
)

__all__ = [
    "render_formatted_standards",
    "render_highlighted_json",
]
