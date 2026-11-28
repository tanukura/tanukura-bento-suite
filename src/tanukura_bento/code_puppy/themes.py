"""Craft themes, Wagara patterns, and LookStyle specifications re-exported from standalone `tanukura-tui`."""

from __future__ import annotations

from tanukura_bento.code_puppy._tui_bridge import ensure_tanukura_tui_on_path

ensure_tanukura_tui_on_path()

from tanukura_tui.styles import (  # noqa: E402
    DEFAULT_LOOK_STYLE_ID,
    LOOK_STYLE_ORDER,
    LOOK_STYLES,
    LookStyleSpec,
)
from tanukura_tui.themes import (  # noqa: E402
    BUILTIN_THEMES,
    DEFAULT_BACKGROUND_ID,
    DEFAULT_THEME_ID,
    WAGARA_BACKGROUNDS,
    BentoTheme,
    WagaraBackgroundSpec,
    asanoha_cell_facet_meta,
    build_custom_theme_from_dict,
    derive_canvas_fade_pair,
    kikko_cell_hex_meta,
    normalize_hex_color,
    scale_hex_brightness,
    seigaiha_cell_horizon_meta,
    wagara_glyph_for_style,
    wcag_contrast_on_black,
)

__all__ = [
    "BUILTIN_THEMES",
    "DEFAULT_BACKGROUND_ID",
    "DEFAULT_LOOK_STYLE_ID",
    "DEFAULT_THEME_ID",
    "LOOK_STYLES",
    "LOOK_STYLE_ORDER",
    "WAGARA_BACKGROUNDS",
    "BentoTheme",
    "LookStyleSpec",
    "WagaraBackgroundSpec",
    "asanoha_cell_facet_meta",
    "build_custom_theme_from_dict",
    "derive_canvas_fade_pair",
    "kikko_cell_hex_meta",
    "normalize_hex_color",
    "scale_hex_brightness",
    "seigaiha_cell_horizon_meta",
    "wagara_glyph_for_style",
    "wcag_contrast_on_black",
]
