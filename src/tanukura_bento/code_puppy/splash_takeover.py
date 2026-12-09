"""Take over Code Puppy's startup splash and hand the screen to the Tanukura TUI.

Code Puppy paints one of its own scenes while the runtime imports, then pax calls
``Splash.stop()`` and the screen goes back to the terminal. This module patches
that splash *live* — the plugin loads while the animation is already running, so
the class-level patch is picked up on the next frame — and plays a finale on the
way out:

    glitch → samurai cut → "TANUKURA" flies in (Code Puppy colours)
    → red & cream glitch takeover → full-red TANUKURA lock-in → glitch fade-out

A scene is a pure function of ``(canvas, tick)``, so every frame can be drawn and
tested on its own. Tanukura logo reds and cream are registered into
``code_puppy.colors.BASIC`` when Code Puppy is installed, so every colour works
on 16-colour terminals as well as 24-bit truecolor terminals.
"""

from __future__ import annotations

import array
import io
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import wave
from collections.abc import Callable
from typing import NamedTuple

try:  # Code Puppy's palette; mirrored below so the suite's tests need no puppy.
    from code_puppy import colors as _puppy_colors
    from code_puppy.colors import (
        BLUE,
        CHARCOAL,
        CYAN,
        GRAPHITE,
        GREEN,
        GREY,
        ORCHID,
        RED,
        YELLOW,
    )
except ImportError:  # pragma: no cover - only when Code Puppy is not installed
    _puppy_colors = None
    BLUE, CYAN, GREEN = "#0087FF", "#0097A7", "#3A9A3A"
    YELLOW, RED, ORCHID = "#A88400", "#E5484D", "#CC55CC"
    GREY, CHARCOAL, GRAPHITE = "#808080", "#3A3A3A", "#5F5F5F"

try:  # How many rows the splash keeps for its caption.
    from code_puppy.splash.scenes import CAPTION_ROWS
except ImportError:  # pragma: no cover - only when Code Puppy is not installed
    CAPTION_ROWS = 3

__all__ = [
    "AUDIO_SAMPLE_RATE",
    "CONVERGE_TICKS",
    "FADEOUT_TICKS",
    "FINALE_TICKS",
    "GLITCH_TICKS",
    "HANKO_RED",
    "HANKO_TICKS",
    "HOLD_TICKS",
    "SLASH_TICKS",
    "TAKEOVER_TICKS",
    "TANUKURA_CREAMS",
    "TANUKURA_REDS",
    "WORD",
    "install_splash_takeover",
    "synthesize_finale_wav",
    "synthesize_intro_wav",
    "tanukura_caption",
    "tanukura_finale",
]

WORD = "TANUKURA"
CAPTION = "https://tanukura.com"
FRAME_SECONDS = 1 / 30
"""The cadence Code Puppy's splash aims for — and the tick rate Tanukura animates at."""

INTRO_TICKS = 130
"""Default full-scene duration (~4.3s) for unknown or newly added upstream Code Puppy scenes."""
MIN_INTRO_TICKS = 45
"""Minimum remaining intro ticks (~1.5s) when the patch lands mid-animation."""
MAX_INTRO_TICKS = 155
"""Upper bound (~5.2s) on computed scene cycles so ultra-wide terminals stay snappy."""
MAX_FINALE_SECONDS = 18.0
"""Never hold a launch hostage while letting the full intro + extended war-drum finale finish cleanly."""

GLITCH_TICKS = 14
SLASH_TICKS = 12
CONVERGE_TICKS = 28
TAKEOVER_TICKS = 26
HOLD_TICKS = 42
HANKO_TICKS = 78
FADEOUT_TICKS = 32
FINALE_TICKS = (
    GLITCH_TICKS
    + SLASH_TICKS
    + CONVERGE_TICKS
    + TAKEOVER_TICKS
    + HOLD_TICKS
    + HANKO_TICKS
    + FADEOUT_TICKS
)
"""232 frames (~7.7 seconds): wordmark takeover + vermilion 狸蔵 hanko inside-out obliteration -> static."""

RAMP = (BLUE, CYAN, GREEN)
"""Code Puppy's banner ramp, used when TANUKURA first flies in."""

# Tanukura logo vermilion/cinnabar reds (from tanukura-hanko.svg & urushi-vermilion)
HANKO_RED = "#C8102E"
VERMILION = "#E03E26"
SCARLET = "#D94832"
CINNABAR = "#C83622"
CRIMSON = "#B33A28"
LACQUER = "#A82C1B"
DEEP_RED = "#9E2A1A"

# Tanukura logo washi cream (from tanukura-logo.svg & urushi-vermilion)
CREAM = "#FBF4E8"
WASHI_CREAM = "#F4E3C1"

# Washi rice-paper sheet & organic fire-burn palette (scorch -> flame -> cooling ash)
WASHI_PAPER = "#EFE4CE"
WASHI_GRAIN = "#E2D2B4"
PAPER_SCORCH = "#B8844A"
PAPER_CHAR = "#5A3820"
FLAME_WHITE = "#FFF3CC"
FLAME_GOLD = "#F5A623"
FLAME_ORANGE = "#E85D1A"
EMBER_RED = "#B92818"

# Cooling ember shades for the fade-out
EMBER_DARK = "#6E1D12"
EMBER_ASH = "#3E110B"

TANUKURA_REDS: tuple[str, ...] = (
    HANKO_RED,
    VERMILION,
    SCARLET,
    CINNABAR,
    CRIMSON,
    LACQUER,
    DEEP_RED,
)
"""Reds sampled from the Tanukura logo lockup and hanko seal."""

TANUKURA_CREAMS: tuple[str, ...] = (CREAM, WASHI_CREAM)
"""Washi cream highlights from the Tanukura logo."""

TANUKURA_GLITCH_PALETTE: tuple[str, ...] = (
    HANKO_RED,
    VERMILION,
    VERMILION,
    SCARLET,
    CINNABAR,
    CRIMSON,
    LACQUER,
    DEEP_RED,
    CREAM,
    WASHI_CREAM,
)
"""Weighted takeover glitch palette: Tanukura logo reds accented with cream."""

WORDMARK_REDS: tuple[str, ...] = (
    VERMILION,
    VERMILION,
    SCARLET,
    CINNABAR,
    CINNABAR,
)
"""Top-to-bottom full-red Tanukura wordmark ramp across the 5 glyph rows."""

_BASIC_SGR_FALLBACKS: dict[str, int] = {
    HANKO_RED: 31,
    VERMILION: 91,
    SCARLET: 91,
    CINNABAR: 31,
    CRIMSON: 31,
    LACQUER: 31,
    DEEP_RED: 31,
    CREAM: 97,
    WASHI_CREAM: 37,
    WASHI_PAPER: 37,
    WASHI_GRAIN: 37,
    PAPER_SCORCH: 33,
    PAPER_CHAR: 90,
    FLAME_WHITE: 97,
    FLAME_GOLD: 93,
    FLAME_ORANGE: 91,
    EMBER_RED: 31,
    EMBER_DARK: 31,
    EMBER_ASH: 90,
}


def _register_basic_colours(colors_module: object | None = None) -> None:
    """Register Tanukura hex colours in ``code_puppy.colors.BASIC`` for 16-colour fallback."""
    mod = colors_module
    if mod is None:
        mod = _puppy_colors
    if mod is None:
        try:
            from code_puppy import colors as mod
        except ImportError:
            return
    basic = getattr(mod, "BASIC", None)
    if isinstance(basic, dict):
        for hex_colour, sgr in _BASIC_SGR_FALLBACKS.items():
            basic.setdefault(hex_colour, sgr)


_register_basic_colours()

NOISE = "░▒▓▚▞╱╲|/\\<>[]{}01#"
TEAR_GLYPHS = "█▓▒━▔"
LETTER_HEIGHT = 5
FLIGHT_TICKS = 16
STAGGER_TICKS = 1.4

WIDE_GLYPHS: dict[str, tuple[str, ...]] = {
    "T": ("█████", "  █  ", "  █  ", "  █  ", "  █  "),
    "A": (" ███ ", "█   █", "█████", "█   █", "█   █"),
    "N": ("█   █", "██  █", "█ █ █", "█  ██", "█   █"),
    "U": ("█   █", "█   █", "█   █", "█   █", " ███ "),
    "K": ("█   █", "█  █ ", "███  ", "█  █ ", "█   █"),
    "R": ("████ ", "█   █", "████ ", "█  █ ", "█   █"),
}
"""``WORD`` in five-column block letters."""

COMPACT_GLYPHS: dict[str, tuple[str, ...]] = {
    "T": ("████", " ██ ", " ██ ", " ██ ", " ██ "),
    "A": (" ██ ", "█  █", "████", "█  █", "█  █"),
    "N": ("█  █", "██ █", "█ ██", "█  █", "█  █"),
    "U": ("█  █", "█  █", "█  █", "█  █", " ██ "),
    "K": ("█  █", "█ █ ", "██  ", "█ █ ", "█  █"),
    "R": ("███ ", "█  █", "███ ", "█ █ ", "█  █"),
}
"""``WORD`` in four-column block letters, for the 46-column minimum."""


class Wordmark(NamedTuple):
    """Where the settled wordmark sits, and in which font."""

    glyphs: dict[str, tuple[str, ...]]
    letter_width: int
    gap: int
    left: int
    top: int

    @property
    def width(self) -> int:
        return len(WORD) * self.letter_width + self.gap * (len(WORD) - 1)


_STATE: dict[str, object] = {"finale": False, "caption": None, "finale_tick": None}
"""What ``Splash.frame`` cannot see from a scene: whether the finale is on, its
current finale tick, and the caption to restore. Module state because the splash
calls ``caption`` as a module global."""

_SLASH_START = GLITCH_TICKS
_CONVERGE_START = _SLASH_START + SLASH_TICKS
_TAKEOVER_START = _CONVERGE_START + CONVERGE_TICKS
_HOLD_START = _TAKEOVER_START + TAKEOVER_TICKS
_HANKO_START = _HOLD_START + HOLD_TICKS
_FADEOUT_START = _HANKO_START + HANKO_TICKS

# Vermilion Tanukura Hanko seal (matching tanukura-hanko-only.svg: solid rounded vermilion
# lacquer seal with subtle inner border and crisp washi-cream `狸` + `倉` — Raccoon Dog Warehouse).
_HANKO_TANUKI: tuple[str, ...] = (
    "..█.....................",
    ".███...██.█████████████.",
    "..███.███.█████████████.",
    "...█████..██...███...██.",
    "....███...██...███...██.",
    "...████...█████████████.",
    "..█████...█████████████.",
    ".███.██...██...███...██.",
    ".██..███..██...███...██.",
    ".....███..██...███...██.",
    "....████..█████████████.",
    "...█████..██...███...██.",
    "..███.██.......███......",
    ".███..██.......███......",
    "███...██..█████████████.",
    ".█...███..█████████████.",
    ".....███.......███......",
    ".....██........███......",
    "..█████.████████████████",
    "..████..████████████████",
)
_HANKO_KURA: tuple[str, ...] = (
    "...........██...........",
    "..........████..........",
    "........████████........",
    "......████....████......",
    "....████........████....",
    "..████..████████..████..",
    "████................████",
    "....████████████████....",
    "....██............██....",
    "....████████████████....",
    "....██............██....",
    "....████████████████....",
    "....██..................",
    "....██..████████████....",
    "...███..██........██....",
    "...██...██........██....",
    "..███...██........██....",
    ".███....████████████....",
    ".██.....████████████....",
    "........................",
)


def _stage_height(canvas: object) -> int:
    """Rows a scene may draw on: everything but the caption."""
    return max(0, canvas.height - CAPTION_ROWS)


def _wordmark(canvas: object) -> Wordmark | None:
    """The widest font that fits, centred; ``None`` when the stage is too small."""
    stage = _stage_height(canvas)
    if stage < LETTER_HEIGHT + 2:
        return None
    for glyphs, letter_width, gap in (
        (WIDE_GLYPHS, 5, 1),
        (COMPACT_GLYPHS, 4, 1),
        (COMPACT_GLYPHS, 4, 0),
    ):
        width = len(WORD) * letter_width + gap * (len(WORD) - 1)
        if canvas.width >= width:
            left = (canvas.width - width) // 2
            top = (stage - LETTER_HEIGHT) // 2
            return Wordmark(glyphs, letter_width, gap, left, top)
    return None


def _letter(
    canvas: object,
    mark: Wordmark,
    letter: str,
    x: int,
    y: int,
    colour: str | tuple[str, ...],
    rng: random.Random,
    *,
    corrupt: float = 0.0,
) -> None:
    """Paint one block letter, glitched and clamped to the stage."""
    stage = _stage_height(canvas)
    y = max(0, min(y, stage - LETTER_HEIGHT))
    for row, glyphs in enumerate(mark.glyphs[letter]):
        row_colour = colour[row] if isinstance(colour, tuple) else colour
        for column, glyph in enumerate(glyphs):
            if glyph == " ":
                continue
            if corrupt and rng.random() < corrupt * 0.35:
                glyph = rng.choice("░▒▓")
            canvas.put(x + column, y + row, glyph, row_colour)


def _glitch(canvas: object, tick: int, *, density: float = 0.04) -> None:
    """Static, a rolling tear band, and the odd corrupted cell."""
    stage = _stage_height(canvas)
    rng = random.Random(tick)
    for y in range(stage):
        for x in range(canvas.width):
            if rng.random() < density:
                canvas.put(x, y, rng.choice(NOISE), rng.choice((GRAPHITE, CHARCOAL, GREY)))
    tear = tick * 3 % max(1, stage)
    for x in range(canvas.width):
        if rng.random() < 0.7:
            canvas.put(x, tear, "█", RED if rng.random() < 0.3 else ORCHID)


def _tanukura_glitch_field(
    canvas: object,
    tick: int,
    *,
    density: float,
    tear_bands: int,
    palette: tuple[str, ...],
    tear_palette: tuple[str, ...],
    mark: Wordmark | None = None,
    halo_density: float = 0.0,
    tear_coverage: float = 0.65,
    seed_offset: int = 0,
) -> None:
    """Paint full-stage Tanukura glitch static, horizontal tear bands, and wordmark halo."""
    stage = _stage_height(canvas)
    if stage <= 0 or canvas.width <= 0:
        return
    rng = random.Random(tick * 131 + seed_offset)

    if density > 0.0:
        for y in range(stage):
            for x in range(canvas.width):
                if rng.random() < density:
                    canvas.put(x, y, rng.choice(NOISE), rng.choice(palette))

    if mark is not None and halo_density > 0.0:
        x0 = max(0, mark.left - 4)
        x1 = min(canvas.width, mark.left + mark.width + 4)
        y0 = max(0, mark.top - 3)
        y1 = min(stage, mark.top + LETTER_HEIGHT + 3)
        for y in range(y0, y1):
            for x in range(x0, x1):
                if rng.random() < halo_density:
                    canvas.put(x, y, rng.choice(NOISE), rng.choice(palette))

    for band in range(tear_bands):
        tear_y = (tick * (3 + band * 2) + band * max(1, stage // max(1, tear_bands))) % stage
        if rng.random() < 0.4:
            tear_y = rng.randrange(stage)
        # Split tear bands into glitch bursts so they look like signal tears, not solid bars.
        seg_start = rng.randrange(max(1, canvas.width))
        seg_len = max(4, int(canvas.width * tear_coverage))
        for offset in range(seg_len):
            x = (seg_start + offset) % canvas.width
            if rng.random() < tear_coverage:
                canvas.put(x, tear_y, rng.choice(TEAR_GLYPHS), rng.choice(tear_palette))


def _slash(canvas: object, tick: int) -> None:
    """The blade: a bright diagonal with a red-hot trail and sparks."""
    stage = _stage_height(canvas)
    _glitch(canvas, tick, density=0.02)
    head = tick / max(1, SLASH_TICKS - 1) * (canvas.width + stage)
    for y in range(stage):
        x = int(head) - y
        for offset, colour in ((-2, ORCHID), (-1, RED), (0, YELLOW), (1, RED), (2, ORCHID)):
            canvas.put(x + offset, y, "╲", colour)
    rng = random.Random(tick * 7)
    for _ in range(6):
        y = rng.randrange(stage)
        spark = max(0, min(y + rng.choice((-1, 1)), stage - 1))
        canvas.put(int(head) - y + rng.choice((-3, -2, 2, 3)), spark, "*", YELLOW)
    if tick >= SLASH_TICKS - 2:  # The blade leaves: one hot scanline across the cut.
        middle = stage // 2
        for x in range(canvas.width):
            canvas.put(x, middle, "▔", YELLOW if x % 3 else RED)


def _converge(canvas: object, tick: int) -> None:
    """Every letter flies in from the canvas centre in Code Puppy colours."""
    mark = _wordmark(canvas)
    if mark is None:
        _glitch(canvas, tick, density=0.02)
        return
    stage = _stage_height(canvas)
    centre_x = max(0, (canvas.width - mark.letter_width) // 2)
    centre_y = max(0, (stage - LETTER_HEIGHT) // 2)
    all_landed = True
    for index, letter in enumerate(WORD):
        elapsed = tick - index * STAGGER_TICKS
        if elapsed < 0:
            all_landed = False
            continue
        eased = 1 - (1 - min(1.0, elapsed / FLIGHT_TICKS)) ** 3
        target_x = mark.left + index * (mark.letter_width + mark.gap)
        x = round(centre_x + (target_x - centre_x) * eased)
        y = round(centre_y + (mark.top - centre_y) * eased)
        rng = random.Random(tick * 31 + index)
        jitter = round((1 - eased) * 2)
        if jitter:
            y += rng.randint(-jitter, jitter)
        arrived = eased >= 1.0
        if not arrived:
            all_landed = False
        landed = arrived and elapsed < FLIGHT_TICKS + 2
        colour = YELLOW if landed else RAMP[index * len(RAMP) // len(WORD)]
        _letter(canvas, mark, letter, x, y, colour, rng, corrupt=1 - eased)
    if all_landed:
        rule_row = mark.top + LETTER_HEIGHT + 1
        if rule_row < stage:
            for x in range(mark.left, mark.left + mark.width):
                canvas.put(x, rule_row, "─", GRAPHITE)


def _takeover(canvas: object, tick: int) -> None:
    """Glitch TANUKURA and the whole stage from Code Puppy colours into Tanukura reds & cream."""
    stage = _stage_height(canvas)
    mark = _wordmark(canvas)
    progress = tick / max(1, TAKEOVER_TICKS - 1)
    chaos = math.sin(math.pi * progress) ** 0.75

    # Surroundings erupt in Tanukura logo reds and washi cream, then snap cleanly out at lock-in.
    if tick < 3:
        bg_density = 0.015 + 0.01 * tick
        halo_density = 0.02 * (tick + 1)
        tear_bands = 1
    elif tick >= TAKEOVER_TICKS - 3:
        tail = (TAKEOVER_TICKS - 1 - tick) / 2.0
        bg_density = 0.015 * tail
        halo_density = 0.025 * tail
        tear_bands = 1 if tail > 0.0 else 0
    else:
        bg_density = 0.03 + 0.11 * chaos
        halo_density = 0.06 + 0.14 * chaos
        tear_bands = 1 + int(chaos * 2.5)

    _tanukura_glitch_field(
        canvas,
        tick,
        density=bg_density,
        tear_bands=tear_bands,
        palette=TANUKURA_GLITCH_PALETTE,
        tear_palette=(VERMILION, SCARLET, CINNABAR, LACQUER, CREAM, WASHI_CREAM),
        mark=mark,
        halo_density=halo_density,
        tear_coverage=0.55 + 0.25 * chaos,
        seed_offset=409,
    )

    if mark is None:
        return

    rng = random.Random(tick * 53 + 17)
    row_shifts = [0] * LETTER_HEIGHT
    if 0.14 <= progress <= 0.84:
        for row in range(LETTER_HEIGHT):
            if rng.random() < 0.28 * chaos:
                row_shifts[row] = rng.choice((-1, 1))

    for index, letter in enumerate(WORD):
        base_x = mark.left + index * (mark.letter_width + mark.gap)
        puppy_colour = RAMP[index * len(RAMP) // len(WORD)]
        for row, glyphs in enumerate(mark.glyphs[letter]):
            shift = row_shifts[row]
            for col, glyph in enumerate(glyphs):
                if glyph == " ":
                    continue
                cell_seed = index * 97 + row * 19 + col * 7
                cell_rng = random.Random(cell_seed)
                # Sweeping, organic conversion threshold across the letters.
                sweep_bias = index / max(1, len(WORD) - 1) * 0.26
                threshold = 0.08 + sweep_bias + cell_rng.random() * 0.44
                converted = progress >= threshold

                if progress >= 0.90:
                    colour = WORDMARK_REDS[row]
                    out_glyph = glyph
                elif converted:
                    if progress >= 0.80 and rng.random() < (progress - 0.80) / 0.12:
                        colour = WORDMARK_REDS[row]
                        out_glyph = glyph
                    else:
                        colour = rng.choice(TANUKURA_GLITCH_PALETTE)
                        out_glyph = (
                            rng.choice("░▒▓▚▞")
                            if rng.random() < 0.30 * chaos
                            else glyph
                        )
                elif rng.random() < 0.18 * chaos:
                    colour = rng.choice((VERMILION, CREAM, WASHI_CREAM))
                    out_glyph = rng.choice("░▒▓")
                else:
                    colour = puppy_colour
                    out_glyph = glyph

                y = max(0, min(mark.top + row, stage - 1))
                canvas.put(base_x + col + shift, y, out_glyph, colour)

    rule_row = mark.top + LETTER_HEIGHT + 1
    if rule_row < stage:
        for i, x in enumerate(range(mark.left, mark.left + mark.width)):
            if progress >= 0.88:
                canvas.put(x, rule_row, "─", CINNABAR)
            elif progress < 0.12:
                canvas.put(x, rule_row, "─", GRAPHITE)
            elif rng.random() < 0.25 * chaos:
                canvas.put(x, rule_row, rng.choice("─═░▒"), rng.choice(TANUKURA_GLITCH_PALETTE))
            else:
                colour = CINNABAR if (i / max(1, mark.width)) < progress else GRAPHITE
                canvas.put(x, rule_row, "─", colour)


def _settled(canvas: object, tick: int) -> None:
    """The wordmark locked cleanly in full Tanukura red, underlined."""
    del tick
    mark = _wordmark(canvas)
    if mark is None:
        return
    for index, letter in enumerate(WORD):
        x = mark.left + index * (mark.letter_width + mark.gap)
        _letter(canvas, mark, letter, x, mark.top, WORDMARK_REDS, random.Random(0))
    rule_row = mark.top + LETTER_HEIGHT + 1
    if rule_row < _stage_height(canvas):
        for x in range(mark.left, mark.left + mark.width):
            canvas.put(x, rule_row, "─", CINNABAR)


def _hanko_styled_cells(canvas: object) -> list[tuple[int, int, float, float, float, bool, str]]:
    """Build cells of the rounded vermilion Tanukura hanko seal (`狸 倉` carved in washi cream).

    Matches ``tanukura-hanko-only.svg``: rounded vermilion lacquer ground (top-to-bottom gradient),
    subtle lighter inner border frame, and crisp carved cream ``狸`` + ``倉`` (Raccoon Dog Warehouse).
    Returns ``(x, y, norm_r, dir_x, dir_y, is_rim, kind)`` where ``norm_r`` runs ``0.0`` at dead
    center to ``1.0`` at the outer rounded-seal rim, and ``kind`` is ``"rim"``, ``"border"``,
    ``"ground"``, or ``"glyph"``.
    """
    stage = _stage_height(canvas)
    if stage < 5 or canvas.width < 12:
        return []
    cx = (canvas.width - 1) / 2.0
    cy = (stage - 1) / 2.0
    # Horizontal rounded seal aspect (~1.48:1 visual ratio, * 2.05 cell aspect ≈ 3.03) so both
    # `狸` and `倉` get full vertical stroke resolution on 80x24 and large terminals alike.
    aspect = 2.05 * 1.48
    ry = max(2.2, min((stage - 1) / 2.0 - 0.6, (canvas.width - 2) / (2.0 * aspect)))
    rx = ry * aspect
    cr = 0.32  # Rounded square corner radius (matches rx=22 on 128x128 SVG)

    tanuki_h, tanuki_w = len(_HANKO_TANUKI), len(_HANKO_TANUKI[0])
    kura_h, kura_w = len(_HANKO_KURA), len(_HANKO_KURA[0])
    cells: list[tuple[int, int, float, float, float, bool, str]] = []

    for y in range(stage):
        ny = (y - cy) / ry
        if abs(ny) > 1.02:
            continue
        for x in range(canvas.width):
            nx = (x - cx) / rx
            if abs(nx) > 1.02:
                continue
            # Signed distance to rounded rectangle in normalized [-1, 1]^2 seal space.
            qx = max(abs(nx) - (1.0 - cr), 0.0)
            qy = max(abs(ny) - (1.0 - cr), 0.0)
            sd = math.hypot(qx, qy) + min(max(abs(nx) - (1.0 - cr), abs(ny) - (1.0 - cr)), 0.0) - cr
            if sd > 0.0:
                continue

            norm_r = max(0.0, min(1.0, 1.0 + sd))
            rad = math.hypot(nx, ny)
            inv_r = 1.0 / max(rad, 1e-4)
            dx, dy = nx * inv_r, ny * inv_r

            is_rim = sd >= -0.10
            kind = "rim" if is_rim else "ground"
            if -0.155 <= sd < -0.10:
                kind = "border"

            # Carved cream kanji: `狸` on the left half, `倉` on the right half.
            if not is_rim and abs(ny) <= 0.68:
                if -0.78 <= nx <= -0.05:
                    u = (nx + 0.78) / 0.73
                    v = (ny + 0.68) / 1.36
                    bx = min(tanuki_w - 1, max(0, int(u * tanuki_w)))
                    by = min(tanuki_h - 1, max(0, int(v * tanuki_h)))
                    if _HANKO_TANUKI[by][bx] != ".":
                        kind = "glyph"
                elif 0.05 <= nx <= 0.78:
                    u = (nx - 0.05) / 0.73
                    v = (ny + 0.68) / 1.36
                    bx = min(kura_w - 1, max(0, int(u * kura_w)))
                    by = min(kura_h - 1, max(0, int(v * kura_h)))
                    if _HANKO_KURA[by][bx] != ".":
                        kind = "glyph"

            cells.append((x, y, norm_r, dx, dy, is_rim, kind))
    return cells


def _hanko_cells(canvas: object) -> list[tuple[int, int, float, float, float, bool]]:
    """Geometry projection `(x, y, norm_r, dir_x, dir_y, is_rim)` of the Tanukura `狸 倉` hanko seal."""
    return [(x, y, r, dx, dy, is_rim) for x, y, r, dx, dy, is_rim, _ in _hanko_styled_cells(canvas)]


def _hanko_seal_colour(y: int, stage: int, kind: str) -> str:
    """Authentic Tanukura lacquer palette matching `tanukura-hanko-only.svg`."""
    if kind == "glyph":
        return CREAM
    if kind == "border":
        return SCARLET
    frac = y / max(1, stage - 1)
    if kind == "rim":
        if frac < 0.34:
            return HANKO_RED
        if frac < 0.68:
            return LACQUER
        return DEEP_RED
    if frac < 0.35:
        return CINNABAR
    if frac < 0.70:
        return CRIMSON
    return DEEP_RED


def _washi_sheet_bounds(canvas: object) -> tuple[int, int, int, int]:
    """Bounds ``(x0, x1, y0, y1)`` of the warm washi rice-paper sheet framing the Hanko seal."""
    stage = _stage_height(canvas)
    pad_x = max(2, min(6, canvas.width // 12))
    pad_y = 1 if stage >= 12 else 0
    x0 = pad_x
    x1 = max(x0 + 1, canvas.width - pad_x)
    y0 = pad_y
    y1 = max(y0 + 1, stage - pad_y)
    return x0, x1, y0, y1


def _washi_burn_y(x: int, x0: int, x1: int, base_y: float, tick: int) -> float:
    """Smooth, organic curling burn-front row at column ``x`` (no jittery random scatter)."""
    span = max(1.0, float(x1 - x0 - 1))
    u = (x - x0) / span  # 0.0 -> 1.0 across sheet
    # Center burns slightly ahead (natural bottom-center ignition & upward draft) + gentle organic waves.
    arch = -1.6 * math.cos((u - 0.5) * math.pi)
    wave1 = 1.05 * math.sin(u * 9.5 + tick * 0.16)
    wave2 = 0.55 * math.cos(u * 19.0 - tick * 0.23 + 0.8)
    wave3 = 0.28 * math.sin(u * 31.0 + tick * 0.31)
    return base_y + arch + wave1 + wave2 + wave3


def _draw_rising_embers(
    canvas: object,
    tick: int,
    *,
    x0: int,
    x1: int,
    y_min: float,
    y_max: float,
    count: int,
    fade: float = 0.0,
) -> None:
    """Draw a sparse, graceful drift of tiny glowing embers rising in warm air currents."""
    stage = _stage_height(canvas)
    span_x = max(1, x1 - x0)
    span_y = max(1.0, y_max - y_min)
    for idx in range(count):
        seed_rng = random.Random(idx * 997 + 4219)
        base_x = x0 + seed_rng.random() * span_x
        phase = seed_rng.random() * math.tau
        speed = 0.24 + seed_rng.random() * 0.26
        life_off = seed_rng.random() * span_y
        age = (tick * speed + life_off) % (span_y + 3.0)
        ey = int(round(y_max - age))
        if ey < 0 or ey >= stage or ey < y_min:
            continue
        sway = math.sin(tick * 0.18 + phase) * 1.4
        ex = int(round(base_x + sway))
        if ex < 0 or ex >= canvas.width:
            continue
        heat = max(0.0, 1.0 - (age / max(1.0, span_y)) - fade * 0.85)
        if heat <= 0.06:
            continue
        if heat > 0.65:
            glyph, colour = "∙", FLAME_GOLD
        elif heat > 0.40:
            glyph, colour = "·", FLAME_ORANGE
        elif heat > 0.20:
            glyph, colour = "·", EMBER_RED
        else:
            glyph, colour = "·", EMBER_DARK
        canvas.put(ex, ey, glyph, colour)


def _hanko_obliterate(canvas: object, tick: int) -> None:
    """Vermilion Tanukura `狸 倉` hanko stamped on washi rice paper → clean upward fire burn.

    Sub-beats across `HANKO_TICKS` (78 frames):
      - `0..17`:  Hanko slams cleanly onto a warm washi rice-paper sheet and holds razor-sharp.
      - `18..29`: Bottom edge of the rice paper ignites into a clean, glowing golden-orange ember ribbon.
      - `30..77`: Fire burns smoothly upward across the rice paper and Hanko seal (toasted scorch ->
                  incandescent flame rim -> thin curling ash -> pure black) with gentle rising embers.
    """
    stage = _stage_height(canvas)
    styled_cells = _hanko_styled_cells(canvas)
    x0, x1, y0, y1 = _washi_sheet_bounds(canvas)

    # Index Hanko seal cells by (x, y) so paper and seal compose cleanly in one coherent sheet pass.
    hanko_map: dict[tuple[int, int], tuple[bool, str]] = {
        (x, y): (is_rim, kind) for x, y, _r, _dx, _dy, is_rim, kind in styled_cells
    }

    # Sub-beat A (0..17): Clean Hanko stamp onto warm washi rice paper (zero scraggly static).
    if tick < 18:
        shake_x = (-1 if tick == 0 else (1 if tick == 1 else 0)) if canvas.width >= 30 else 0
        # Gentle paper unfurl over first 3 ticks, then solid calm rice paper.
        unfurl = min(1.0, (tick + 1) / 3.0)
        sheet_half = ((x1 - x0) / 2.0) * unfurl
        mid_x = (x0 + x1) / 2.0
        for y in range(y0, y1):
            for x in range(x0, x1):
                if abs(x - mid_x) > sheet_half:
                    continue
                is_edge = x in (x0, x1 - 1) or y in (y0, y1 - 1)
                if is_edge:
                    canvas.put(x, y, "▒" if (x + y) % 3 == 0 else "▓", WASHI_GRAIN)
                else:
                    grain = ((x * 13 + y * 37) % 19) == 0 or (y % 4 == 0 and (x + y) % 5 == 0)
                    canvas.put(x, y, "▓" if grain else "█", WASHI_GRAIN if grain else WASHI_PAPER)
        for x, y, _r, _dx, _dy, _is_rim, kind in styled_cells:
            px = x + shake_x
            if 0 <= px < canvas.width and 0 <= y < stage:
                colour = _hanko_seal_colour(y, stage, kind)
                canvas.put(px, y, "█", colour)
        return

    # Sub-beat B (18..29) + C (30..77): Smooth bottom-to-top rice-paper burn across sheet & Hanko.
    if tick < 30:
        # Delicate ignition kissing the bottom-center edge of the rice paper before the main upward sweep.
        ig = (tick - 18) / 11.0  # 0.0 -> 1.0
        base_y = float(y1) + 2.6 - ig * 2.8
        ember_count = 2 + int(ig * 4)
    else:
        # Smooth ease-in-out sweep from bottom of sheet to cleanly past the top right as HANKO_TICKS finishes.
        u = (tick - 30) / max(1.0, float(HANKO_TICKS - 31))  # 0.0 -> 1.0
        eased = u * u * (3.0 - 2.0 * u)
        start_y = float(y1) - 0.2
        end_y = float(y0) - 3.6
        base_y = start_y + (end_y - start_y) * eased
        ember_count = max(4, int(10 * (1.0 - 0.35 * u)))

    # Render cohesive paper + Hanko sheet relative to the smooth organic burn line.
    for x in range(x0, x1):
        front_y = _washi_burn_y(x, x0, x1, base_y, tick)
        # Subtle animated flame tongue height at wave crests
        crest_flicker = 0.55 + 0.45 * math.sin(x * 0.9 + tick * 0.55)
        for y in range(max(0, y0 - 2), stage):
            d = front_y - y  # >0 = above fire (unburned), 0 = active flame rim, <0 = burned ash/black
            in_sheet = y0 <= y < y1
            seal_info = hanko_map.get((x, y))

            if d > 2.8:
                # Intact unburned washi rice paper & crisp Hanko seal!
                if not in_sheet:
                    continue
                if seal_info is not None:
                    canvas.put(x, y, "█", _hanko_seal_colour(y, stage, seal_info[1]))
                else:
                    is_edge = x in (x0, x1 - 1) or y in (y0, y1 - 1)
                    if is_edge:
                        canvas.put(x, y, "▒" if (x + y) % 3 == 0 else "▓", WASHI_GRAIN)
                    else:
                        grain = ((x * 13 + y * 37) % 19) == 0 or (y % 4 == 0 and (x + y) % 5 == 0)
                        canvas.put(x, y, "▓" if grain else "█", WASHI_GRAIN if grain else WASHI_PAPER)
            elif d > 1.15:
                # Heat-scorched parchment zone just ahead of the flame edge.
                if not in_sheet:
                    continue
                if seal_info is not None:
                    kind = seal_info[1]
                    if d > 1.9:
                        col = WASHI_GRAIN if kind == "glyph" else DEEP_RED
                    else:
                        col = PAPER_SCORCH if kind == "glyph" else PAPER_CHAR
                    canvas.put(x, y, "█", col)
                else:
                    if d > 1.95:
                        canvas.put(x, y, "█", PAPER_SCORCH)
                    else:
                        canvas.put(x, y, "▓", PAPER_CHAR)
            elif d >= -0.45:
                # Clean incandescent burning paper rim (golden-white core -> glowing orange -> vermilion).
                if not in_sheet and y < y0 - 1:
                    continue
                if d >= 0.45:
                    # Flame licking slightly up into scorched edge
                    glyph = "▀" if crest_flicker > 0.6 else "▓"
                    canvas.put(x, y, glyph, FLAME_GOLD if crest_flicker > 0.45 else FLAME_ORANGE)
                elif d >= -0.05:
                    # Hottest incandescent burn ribbon right on the consuming paper edge
                    glyph = "█" if crest_flicker > 0.5 else "▓"
                    canvas.put(x, y, glyph, FLAME_WHITE if crest_flicker > 0.55 else FLAME_GOLD)
                else:
                    # Trailing orange-vermilion live ember edge
                    glyph = "▄" if crest_flicker > 0.5 else "▒"
                    canvas.put(x, y, glyph, FLAME_ORANGE if crest_flicker > 0.4 else VERMILION)
            elif d >= -2.1:
                # Thin curling charcoal/ember wake immediately dissolving into clean black.
                if d >= -1.2:
                    canvas.put(x, y, "▒" if (x + tick) % 2 == 0 else "░", EMBER_RED)
                else:
                    if (x * 7 + y * 13 + tick) % 3 != 0:
                        canvas.put(x, y, "░", EMBER_DARK if d >= -1.7 else EMBER_ASH)
            # d < -2.1 -> pure clean black space!

    # Sparse graceful rising embers floating up behind the burn front.
    _draw_rising_embers(
        canvas,
        tick,
        x0=x0,
        x1=x1,
        y_min=max(0.0, base_y - 1.0),
        y_max=float(stage - 1),
        count=ember_count,
    )


def _fadeout(canvas: object, tick: int) -> None:
    """Let the final handful of glowing rice-paper embers drift gently upward and cool to pure black."""
    if tick >= FADEOUT_TICKS - 3:
        return
    p = min(1.0, tick / max(1, FADEOUT_TICKS - 4))
    stage = _stage_height(canvas)
    x0, x1, _y0, _y1 = _washi_sheet_bounds(canvas)
    count = max(0, int(round(10 * ((1.0 - p) ** 1.35))))
    if count <= 0:
        return
    _draw_rising_embers(
        canvas,
        HANKO_TICKS + tick,
        x0=x0,
        x1=x1,
        y_min=0.0,
        y_max=float(max(1, stage - 1)),
        count=count,
        fade=p,
    )


def tanukura_finale(canvas: object, tick: int) -> None:
    """Frame ``tick`` of the finale: glitch, cut, fly-in, takeover, settle, hanko obliteration, static fade-out.

    A pure function of the canvas size and the frame number, like every Code
    Puppy splash scene, so any frame can be drawn on its own.
    """
    if tick < _SLASH_START:
        _glitch(canvas, tick, density=0.03 + 0.05 * tick / GLITCH_TICKS)
    elif tick < _CONVERGE_START:
        _slash(canvas, tick - _SLASH_START)
    elif tick < _TAKEOVER_START:
        _converge(canvas, tick - _CONVERGE_START)
    elif tick < _HOLD_START:
        _takeover(canvas, tick - _TAKEOVER_START)
    elif tick < _HANKO_START:
        _settled(canvas, tick - _HOLD_START)
    elif tick < _FADEOUT_START:
        _hanko_obliterate(canvas, tick - _HANKO_START)
    else:
        _fadeout(canvas, tick - _FADEOUT_START)


def tanukura_caption(canvas: object, tick: int) -> None:
    """Paint ``https://tanukura.com`` matching the active finale phase.

    Before the finale it delegates to Code Puppy's own caption, so its scene keeps
    its ``c o d e   p u p p y``.
    """
    original = _STATE["caption"]
    if not _STATE["finale"] and callable(original):
        original(canvas, tick)
        return
    left = (canvas.width - len(CAPTION)) // 2
    row = canvas.height - 2
    finale_tick = _STATE.get("finale_tick")

    if not isinstance(finale_tick, int):
        for index, glyph in enumerate(CAPTION):
            glint = (index - tick // 2) % 30 < 2
            colour = CREAM if glint else VERMILION
            canvas.put(left + index, row, glyph, colour)
        return

    if finale_tick < _TAKEOVER_START:
        for index, glyph in enumerate(CAPTION):
            glint = (index - tick // 2) % 30 < 2
            colour = YELLOW if glint else RAMP[index * len(RAMP) // len(CAPTION)]
            canvas.put(left + index, row, glyph, colour)
        return

    if finale_tick < _HOLD_START:
        local = finale_tick - _TAKEOVER_START
        progress = local / max(1, TAKEOVER_TICKS - 1)
        rng = random.Random(local * 43 + 7)
        for index, glyph in enumerate(CAPTION):
            if glyph == " ":
                continue
            threshold = 0.10 + index / max(1, len(CAPTION) - 1) * 0.65
            if progress >= 0.88:
                canvas.put(left + index, row, glyph, VERMILION)
            elif progress >= threshold:
                out_glyph = rng.choice("░▒▓") if rng.random() < 0.25 else glyph
                canvas.put(left + index, row, out_glyph, rng.choice(TANUKURA_GLITCH_PALETTE))
            else:
                colour = RAMP[index * len(RAMP) // len(CAPTION)]
                canvas.put(left + index, row, glyph, colour)
        return

    if finale_tick < _HANKO_START:
        for index, glyph in enumerate(CAPTION):
            canvas.put(left + index, row, glyph, VERMILION)
        return

    if finale_tick < _FADEOUT_START:
        local = finale_tick - _HANKO_START
        mid = (len(CAPTION) - 1) / 2.0
        for index, glyph in enumerate(CAPTION):
            if glyph == " ":
                continue
            if local < 22:
                canvas.put(left + index, row, glyph, HANKO_RED)
            elif local < 50:
                # Caption cleanly catches fire from center outward as the bottom of the rice paper ignites.
                p_burn = (local - 22) / 27.0
                dist = abs(index - mid) / max(1.0, mid)
                delta = dist - (p_burn * 1.35)
                if delta > 0.22:
                    canvas.put(left + index, row, glyph, HANKO_RED)
                elif delta > 0.05:
                    canvas.put(left + index, row, glyph, PAPER_SCORCH)
                elif delta > -0.10:
                    canvas.put(left + index, row, glyph, FLAME_GOLD)
                elif delta > -0.24:
                    canvas.put(left + index, row, "▒", FLAME_ORANGE)
                elif delta > -0.38:
                    canvas.put(left + index, row, "·", EMBER_DARK)
            # After tick 50 the bottom has cleanly burned away; caption stays clear.
        return

    # During fadeout the caption has already burned away cleanly with the bottom of the rice paper.
    return


AUDIO_SAMPLE_RATE = 22050
"""22.05 kHz 16-bit mono PCM sample rate: crisp high-end transients, rich deep low end."""
AUDIO_PEAK = 0.56
"""Master gain for the finale (clean headroom via soft tanh limiting, zero harsh clipping)."""
INTRO_AUDIO_PEAK = 0.34
"""Lighter gain for Code Puppy's intro loop so the Tanukura takeover hits deeper & richer."""

_SOUND_LOCK = threading.Lock()
_INTRO_WAV: bytes | None = None
_FINALE_WAV: bytes | None = None
_ACTIVE_AUDIO_STOP: Callable[[], None] | None = None

# Playful C-major pentatonic 16-bit puppy bounce for Code Puppy's intro animation.
_INTRO_MELODY_HZ: tuple[float, ...] = (
    523.25,
    659.25,
    783.99,
    880.00,
    783.99,
    659.25,
    587.33,
    659.25,
    523.25,
    392.00,
    440.00,
    523.25,
    587.33,
    659.25,
    783.99,
    659.25,
)
_INTRO_BASS_HZ: tuple[float, ...] = (
    130.81,
    196.00,
    110.00,
    164.81,
    174.61,
    130.81,
    196.00,
    146.83,
)

# Dark Japanese In-sen (都節 / 陰旋法) descending plucks as TANUKURA letters land.
_CONVERGE_NOTES: tuple[float, ...] = (
    440.00,  # A4
    392.00,  # G4
    311.13,  # Eb4
    293.66,  # D4
    261.63,  # C4
    220.00,  # A3
    196.00,  # G3
    146.83,  # D3
)
# Frantic dark In-sen Shamisen plucks during the red & cream takeover storm.
_TAKEOVER_TEAR_NOTES: tuple[float, ...] = (
    146.83,  # D3
    155.56,  # Eb3
    196.00,  # G3
    220.00,  # A3
    311.13,  # Eb4
    293.66,  # D4
    155.56,  # Eb3
    146.83,  # D3
)


def _sound_enabled() -> bool:
    """Whether in-memory splash audio should play in this environment."""
    if os.environ.get("TANUKURA_NO_SPLASH_SOUND") or os.environ.get("TANUKURA_NO_SPLASH_TAKEOVER"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CI"):
        return False
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    return os.environ.get("TERM") != "dumb"


def _encode_wav(pcm: array.array[int], sample_rate: int) -> bytes:
    """Wrap a 16-bit signed mono PCM array into RIFF/WAVE bytes in memory."""
    if sys.byteorder == "big":
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm.tobytes())
    return buf.getvalue()


def synthesize_intro_wav(
    *,
    duration_seconds: float = 6.0,
    sample_rate: int = AUDIO_SAMPLE_RATE,
    peak: float = INTRO_AUDIO_PEAK,
) -> bytes:
    """Synthesize a playful 16-bit chiptune loop for Code Puppy's intro animation.

    Pure Python stdlib math — 25% duty pulse lead, stepped 4-bit triangle bass, and
    soft off-beat noise ticks — designed to contrast sharply when the dark Tanukura
    glitch rips through it.
    """
    exp = math.exp
    n_samples = max(1, int(round(duration_seconds * sample_rate)))
    inv_sr = 1.0 / sample_rate
    step_sec = 0.105  # ~143 BPM 16th-note arcade bounce
    bass_sec = step_sec * 2.0

    rng = random.Random(4242)
    pcm = array.array("h", [0]) * n_samples
    gain = int(max(0.0, min(1.0, peak)) * 32767)

    lead_phase = 0.0
    bass_phase = 0.0
    last_step = -1
    last_bass = -1
    lead_hz = _INTRO_MELODY_HZ[0]
    bass_hz = _INTRO_BASS_HZ[0]

    for i in range(n_samples):
        t = i * inv_sr
        step = int(t / step_sec)
        if step != last_step:
            last_step = step
            lead_hz = _INTRO_MELODY_HZ[step % len(_INTRO_MELODY_HZ)]
        dt_lead = t - step * step_sec

        b_step = int(t / bass_sec)
        if b_step != last_bass:
            last_bass = b_step
            bass_hz = _INTRO_BASS_HZ[b_step % len(_INTRO_BASS_HZ)]
        dt_bass = t - b_step * bass_sec

        lead_phase = (lead_phase + lead_hz * inv_sr) % 1.0
        bass_phase = (bass_phase + bass_hz * inv_sr) % 1.0

        # Warm 16-bit marimba/kalimba pluck (soft sine + gentle 2nd harmonic, not buzzy arcade).
        p_rad = math.tau * lead_phase
        lead_wave = 0.78 * math.sin(p_rad) + 0.22 * math.sin(p_rad * 2.0)
        lead_env = exp(-dt_lead * 22.0) * min(1.0, dt_lead * 400.0)
        lead = lead_wave * 0.40 * lead_env

        # Clean 16-bit warm bass (fundamental + gentle 2nd harmonic, no harsh step fuzz).
        b_rad = math.tau * bass_phase
        tri = 0.80 * math.sin(b_rad) + 0.20 * math.sin(b_rad * 2.0)
        bass_env = exp(-dt_bass * 7.5) * min(1.0, dt_bass * 240.0)
        bass = tri * 0.40 * bass_env

        # Light off-beat puppy-paw noise tick.
        hat = 0.0
        if (step & 1) == 1 and dt_lead < 0.018:
            hat = rng.uniform(-1.0, 1.0) * 0.14 * exp(-dt_lead * 160.0)

        sample = lead + bass + hat
        # Subtle 16-bit DAC warmth + anti-click fade edges.
        if i < 64:
            sample *= i / 64.0
        rem = n_samples - 1 - i
        if rem < 240:
            sample *= rem / 240.0

        if sample > 1.0:
            sample = 1.0
        elif sample < -1.0:
            sample = -1.0
        pcm[i] = int(sample * gain)

    return _encode_wav(pcm, sample_rate)


def synthesize_finale_wav(
    *,
    sample_rate: int = AUDIO_SAMPLE_RATE,
    peak: float = AUDIO_PEAK,
) -> bytes:
    """Synthesize a dark 16-bit Japanese PCM WAV synced to the 6 finale phases.

    Pure Python stdlib math — zero external dependencies, zero files on disk:
      1. Intro glitch: Kabuki hyōshigi wooden clapper + CRT static + low D2/Eb2 koto tension.
      2. Samurai slash: katana steel unsheathe & blade cut + metallic tsuba ring.
      3. Code Puppy converge: plucked shamisen/koto descending the Japanese In-sen scale.
      4. Red & cream takeover: surging CRT glitch static + rapid shamisen plucks + taiko roll
         + decisive hyōshigi clack right before a brief silence vacuum.
      5. Full-red TANUKURA hold: heavy Ōdaiko war-drum hanko stamp + breathy shakuhachi flute
         sliding Eb4 → D4 (*meri* bend) over warm temple resonance.
      6. Glitch fade-out: stuttering shakuhachi breath + final low shamisen pluck + cooling
         CRT static embers tapering cleanly to silence.
    """
    sin = math.sin
    exp = math.exp
    tanh = math.tanh
    tau = math.tau
    pi = math.pi

    total_seconds = FINALE_TICKS * FRAME_SECONDS
    n_samples = int(round(total_seconds * sample_rate))
    inv_sr = 1.0 / sample_rate

    t_slash = _SLASH_START * FRAME_SECONDS
    t_converge = _CONVERGE_START * FRAME_SECONDS
    t_takeover = _TAKEOVER_START * FRAME_SECONDS
    t_hold = _HOLD_START * FRAME_SECONDS
    t_hanko = _HANKO_START * FRAME_SECONDS
    t_fade = _FADEOUT_START * FRAME_SECONDS
    t_silent = (_FADEOUT_START + FADEOUT_TICKS - 2) * FRAME_SECONDS

    dur_slash = max(1e-6, t_converge - t_slash)
    dur_converge = max(1e-6, t_takeover - t_converge)
    dur_takeover = max(1e-6, t_hold - t_takeover)
    dur_hanko = max(1e-6, t_fade - t_hanko)
    dur_fade_active = max(1e-6, t_silent - t_fade)

    land_times = [
        (
            t_converge + (idx * STAGGER_TICKS + FLIGHT_TICKS) * FRAME_SECONDS,
            _CONVERGE_NOTES[idx % len(_CONVERGE_NOTES)],
        )
        for idx in range(len(WORD))
    ]
    takeover_plucks = [
        (t_takeover + 0.08 + idx * 0.088, _TAKEOVER_TEAR_NOTES[idx % len(_TAKEOVER_TEAR_NOTES)])
        for idx in range(8)
    ]
    taiko_roll = [
        t_takeover + 0.14,
        t_takeover + 0.30,
        t_takeover + 0.43,
        t_takeover + 0.54,
        t_takeover + 0.63,
        t_takeover + 0.70,
    ]
    clack_end_t = t_hold - 0.095

    # Authentic Kodo "O-Daiko" (大太鼓) deep keyaki drum & swung ji-uchi ostinato:
    # Offsets are seconds after `t_hold` (hanko stamp = +1.40s, obliteration shockwave = +2.33s, static fade = +4.00s).
    #   - "odaiko":    Giant front-head keyaki Ōdaiko (34-39 Hz monumental chest sub-bass + wood body + hide mode)
    #   - "odaiko_ji": Back-head Ōdaiko swung *don-tsuku* heartbeat pulse (56-62 Hz tight low gallop)
    #   - "shime":     Crisp rope-tensioned Shime-daiko swung *ji* ostinato (te-ke-TEN!)
    #   - "fuchi":     Dry keyaki wood-rim strike (`KA!`) — signature Kodo rim punctuation
    #   - "kane":      Subtle bronze Atarigane shimmer on climax downbeats
    war_drums: list[tuple[float, str, float, float, float]] = [
        # --- Phrase 1 (0.00..1.38s): Lone monumental Ōdaiko awakening -> swung ji-uchi lock-in ---
        (0.00, "odaiko", 1.05, 37.0, 0.0),      # Opening solitary giant Ōdaiko DOOOOON...
        (0.36, "fuchi", 0.42, 1120.0, 0.0),     # Quiet rim cue: ka-
        (0.58, "odaiko", 0.92, 38.0, 0.0),      # Front lead: DON!
        (0.80, "odaiko", 0.95, 37.0, 0.0),      # Front lead: DON!
        (1.02, "fuchi", 0.54, 1150.0, 0.0),     # Rim: KA!
        (1.13, "fuchi", 0.60, 1180.0, 0.0),     # Rim: KA!
        (1.22, "nagado", 0.68, 78.0, 0.0),      # Pickup: do-
        (1.30, "nagado", 0.78, 74.0, 0.0),      # Pickup: ko-
        # --- Phrase 2 (+1.40..2.31s): HANKO SEAL STAMP -> Kodo full-body accelerating Ōdaiko roll ---
        (1.40, "odaiko", 1.15, 35.0, 0.0),      # HANKO STAMP: Monumental giant Ōdaiko DOOOOOON!
        (1.40, "fuchi", 0.64, 1140.0, 0.0),     # Rim crack with stamp
        (1.40, "kane", 0.24, 1620.0, 0.0),      # Subtle Atarigane bronze glint
        (1.62, "odaiko", 0.88, 37.0, 0.0),      # Heavy downbeat DON!
        (1.76, "odaiko", 0.64, 39.0, 0.0),      # Double-arm roll begins: do-
        (1.88, "odaiko", 0.72, 38.0, 0.0),      # ro-
        (1.98, "odaiko", 0.78, 37.0, 0.0),      # do-
        (2.07, "odaiko", 0.84, 37.0, 0.0),      # ro-
        (2.14, "odaiko", 0.90, 36.0, 0.0),      # do-
        (2.20, "odaiko", 0.96, 36.0, 0.0),      # ro-
        (2.25, "odaiko", 1.02, 35.0, 0.0),      # do-
        (2.29, "fuchi", 0.72, 1200.0, 0.0),     # Sharp KA! pickup into detonation
        # --- Phrase 3 (+2.33..4.00s): INSIDE-OUTWARD OBLITERATION — Kodo syncopated O-Daiko climax ---
        (2.33, "odaiko", 1.22, 34.0, 0.0),      # OBLITERATION DETONATION: Earth-shaking 34Hz Ōdaiko!
        (2.33, "kane", 0.28, 1620.0, 0.0),      # Atarigane climax glint
        (2.55, "odaiko", 1.00, 36.0, 0.0),      # DON!
        (2.77, "odaiko", 1.04, 35.0, 0.0),      # DON!
        (2.91, "fuchi", 0.74, 1160.0, 0.0),     # KA-
        (2.99, "fuchi", 0.78, 1210.0, 0.0),     # KA!
        (3.09, "odaiko", 0.80, 38.0, 0.0),      # do-
        (3.17, "odaiko", 0.88, 37.0, 0.0),      # ko-
        (3.25, "odaiko", 1.12, 35.0, 0.0),      # DON!!
        (3.43, "odaiko", 0.98, 36.0, 0.0),      # DON!
        (3.55, "odaiko", 1.02, 35.0, 0.0),      # DON!
        (3.67, "fuchi", 0.76, 1180.0, 0.0),     # KA-
        (3.74, "fuchi", 0.80, 1230.0, 0.0),     # KA!
        (3.82, "odaiko", 0.86, 37.0, 0.0),      # do-
        (3.89, "odaiko", 0.94, 36.0, 0.0),      # ko-
        (3.96, "odaiko", 1.14, 35.0, 0.0),      # Final climax DON!!
        # --- Phrase 4 (+4.02..4.98s): Kodo Ma cut -> static embers -> final solitary giant Ōdaiko ---
        (4.06, "fuchi", 0.62, 1140.0, 0.0),     # Crisp rim cut: KA-
        (4.13, "fuchi", 0.56, 1190.0, 0.0),     # KA! (cuts ji-uchi into Ma silence)
        (4.32, "odaiko", 0.96, 35.0, 0.0),      # Final deep solitary giant keyaki Ōdaiko DOOOOOON...
    ]

    # Add Kodo's signature swung *don-tsuku* ji-uchi (back-head Ōdaiko + crisp Shime-daiko ostinato)
    # driving relentlessly from +0.44s until the Ma rim-cut at +4.02s!
    ji_beat = 0.217  # ~138 BPM driving Kodo O-Daiko pulse
    ji_t = 0.44
    ji_idx = 0
    while ji_t <= 3.98:
        swell = min(1.0, 0.48 + (ji_t - 0.44) / 2.20 * 0.52)
        accent = 1.12 if (ji_idx % 2 == 0) else 0.84
        # Back-head Ōdaiko heartbeat (DON - ko)
        war_drums.append((ji_t, "odaiko_ji", 0.52 * swell * accent, 57.0, 0.0))
        if ji_t + 0.145 <= 4.00:
            war_drums.append((ji_t + 0.145, "odaiko_ji", 0.34 * swell, 61.0, 0.0))
        # Crisp Shime-daiko swung *ji* (TEN - te-ke)
        war_drums.append((ji_t, "shime", 0.56 * swell * accent, 226.0, 0.0))
        if ji_t + 0.072 <= 4.00 and ji_t >= 1.40:
            war_drums.append((ji_t + 0.072, "shime", 0.32 * swell, 234.0, 0.0))
        if ji_t + 0.145 <= 4.00:
            war_drums.append((ji_t + 0.145, "shime", 0.44 * swell, 238.0, 0.0))
        ji_t += ji_beat
        ji_idx += 1

    rng = random.Random(1337)
    pcm = array.array("h", [0]) * n_samples
    gain = int(max(0.0, min(1.0, peak)) * 32767)

    # Pre-render the Kodo O-Daiko ensemble buffer via an inverted hit loop (crisp zero-mud mix!).
    drum_buf = array.array("f", [0.0]) * n_samples
    drum_rng = random.Random(4242)
    drum_dur_map = {
        "odaiko": 1.05,
        "odaiko_ji": 0.30,
        "nagado": 0.45,
        "shime": 0.16,
        "fuchi": 0.055,
        "kane": 0.16,
        "tsuzumi": 0.36,
    }

    def _drum_voice(dt: float, kind: str, vel: float, base_hz: float, bend: float, white: float) -> float:
        """Deep, rich keyaki Ōdaiko + back-head ji-uchi, Nagadō, Shime, fuchi rim, and Atarigane."""
        if dt < 0.0:
            return 0.0
        if kind == "odaiko":
            if dt >= 1.05:
                return 0.0
            # Monumental carved keyaki trunk Ōdaiko: deep 34-39 Hz sub-boom + warm wood octave + cowhide mode.
            ph = tau * (base_hz * dt + (58.0 / 24.0) * (1.0 - exp(-24.0 * dt)))
            body = (
                0.70 * sin(ph) * exp(-dt * 2.9)
                + 0.26 * sin(ph * 2.0) * exp(-dt * 5.8)
                + 0.16 * sin(ph * 1.59) * exp(-dt * 9.5)
                + 0.08 * sin(ph * 2.92) * exp(-dt * 16.0)
            )
            # Thick cypress bachi leather slap (punchy 12ms attack, zero muddy fizz).
            thump = (0.16 * sin(tau * 185.0 * dt) + 0.12 * white) * exp(-dt * 210.0) if dt < 0.018 else 0.0
            return (body + thump) * vel * min(1.0, dt * 650.0)
        if kind == "odaiko_ji":
            if dt >= 0.30:
                return 0.0
            # Tighter back-head Ōdaiko *ji-uchi* pulse — locks groove underneath without muddying sub-bass.
            ph = tau * (base_hz * dt + (44.0 / 32.0) * (1.0 - exp(-32.0 * dt)))
            body = (0.68 * sin(ph) + 0.24 * sin(ph * 2.0) * exp(-dt * 14.0)) * exp(-dt * 10.5)
            tap = white * 0.10 * exp(-dt * 280.0) if dt < 0.010 else 0.0
            return (body + tap) * vel * min(1.0, dt * 900.0)
        if kind == "nagado":
            if dt >= 0.45:
                return 0.0
            ph = tau * (base_hz * dt + (68.0 / 30.0) * (1.0 - exp(-30.0 * dt)))
            body = (
                0.66 * sin(ph)
                + 0.22 * sin(ph * 2.0) * exp(-dt * 12.0)
                + 0.18 * sin(ph * 1.59) * exp(-dt * 15.0)
            ) * exp(-dt * 7.2)
            stick = (0.18 * sin(tau * 1650.0 * dt) + 0.16 * white) * exp(-dt * 320.0) if dt < 0.012 else 0.0
            return (body + stick) * vel * min(1.0, dt * 950.0)
        if kind == "shime":
            if dt >= 0.16:
                return 0.0
            ph = tau * (base_hz * dt + (120.0 / 62.0) * (1.0 - exp(-62.0 * dt)))
            body = (
                0.56 * sin(ph)
                + 0.28 * sin(ph * 1.59) * exp(-dt * 28.0)
                + 0.18 * sin(ph * 2.30) * exp(-dt * 42.0)
            ) * exp(-dt * 22.0)
            snap = (0.24 * sin(tau * 2520.0 * dt) + 0.20 * white) * exp(-dt * 440.0) if dt < 0.008 else 0.0
            return (body + snap) * vel * min(1.0, dt * 1500.0)
        if kind == "fuchi":
            if dt >= 0.055:
                return 0.0
            # Authentic keyaki wood-rim strike (`KA!`): dry resonant hardwood clack.
            env = exp(-dt * 82.0) * min(1.0, dt * 2000.0)
            wood = (
                0.52 * sin(tau * base_hz * dt)
                + 0.34 * sin(tau * (base_hz * 1.68) * dt)
                + 0.20 * sin(tau * (base_hz * 2.58) * dt)
                + 0.14 * white * exp(-dt * 520.0)
            )
            return wood * env * vel
        if kind == "kane":
            if dt >= 0.16:
                return 0.0
            # Crisp bronze Atarigane hand-gong shimmer.
            env = exp(-dt * 22.0) * min(1.0, dt * 1600.0)
            bronze = (
                0.50 * sin(tau * base_hz * dt)
                + 0.32 * sin(tau * (base_hz * 1.53) * dt)
                + 0.20 * sin(tau * (base_hz * 2.29) * dt)
            )
            return bronze * env * vel
        if dt >= 0.36:
            return 0.0
        ph = tau * base_hz * ((1.0 + bend) * dt - (bend / 16.0) * (1.0 - exp(-16.0 * dt)))
        shell = (
            0.70 * sin(ph)
            + 0.22 * sin(ph * 1.48) * exp(-dt * 13.0)
            + 0.10 * sin(ph * 2.45) * exp(-dt * 26.0)
        ) * exp(-dt * 8.4)
        finger = (0.16 * sin(tau * 1950.0 * dt) + 0.14 * white) * exp(-dt * 380.0) if dt < 0.008 else 0.0
        return (shell + finger) * vel * min(1.0, dt * 1200.0)

    for d_off, d_kind, d_vel, d_hz, d_bend in war_drums:
        start_t = t_hold + d_off
        start_i = max(0, int(start_t * sample_rate))
        end_i = min(n_samples, int((start_t + drum_dur_map[d_kind]) * sample_rate))
        for j in range(start_i, end_i):
            w_noise = drum_rng.uniform(-1.0, 1.0) if (j - start_i) < 360 else 0.0
            drum_buf[j] += _drum_voice(j * inv_sr - start_t, d_kind, d_vel, d_hz, d_bend, w_noise)

    held_noise = 0.0
    hold_left = 0
    lp = 0.0
    breath_lp = 0.0
    slash_phase = 0.0
    flute_phase = 0.0
    conch_phase = 0.0
    fade_flute_phase = 0.0

    def _hyoshigi(dt: float) -> float:
        """Crisp hardwood Kabuki clapper strike (dry resonant wood block modes)."""
        if not (0.0 <= dt < 0.060):
            return 0.0
        env = exp(-dt * 68.0) * min(1.0, dt * 1800.0)
        return (
            0.52 * sin(tau * 1820.0 * dt)
            + 0.34 * sin(tau * 2760.0 * dt)
            + 0.20 * sin(tau * 4280.0 * dt)
        ) * env

    def _shamisen(dt: float, freq: float, decay: float = 11.5) -> float:
        """Clean plucked shamisen/koto note with crisp bachi bite & warm sawari shimmer."""
        if not (0.0 <= dt < 0.28):
            return 0.0
        env = exp(-dt * decay) * min(1.0, dt * 900.0)
        mod = 1.65 * exp(-dt * 24.0) + 0.22
        bend = 1.0 + 0.022 * exp(-dt * 60.0)
        ph = tau * freq * bend * dt
        return (0.76 * sin(ph + mod * sin(ph * 2.0)) + 0.22 * sin(ph * 3.0) * exp(-dt * 32.0)) * env

    for i in range(n_samples):
        t = i * inv_sr
        if t >= t_silent:
            continue

        raw_white = rng.uniform(-1.0, 1.0)
        breath_lp += 0.14 * (raw_white - breath_lp)
        if hold_left <= 0:
            held_noise = raw_white
            if t < t_slash:
                hold_left = 3 + (i // 420) % 3
            elif t < t_converge:
                hold_left = 2
            elif t < t_takeover:
                hold_left = 4
            elif t < t_hold:
                hold_left = 2 + (i // 260) % 3
            elif t < t_fade:
                hold_left = 3
            else:
                p_fade = min(1.0, (t - t_fade) / dur_fade_active)
                hold_left = 3 + int(p_fade * 6)
        hold_left -= 1
        lp += 0.38 * (held_noise - lp)

        sample = 0.0

        if t < t_slash:
            u = t / max(1e-6, t_slash)
            clack = _hyoshigi(t - 0.010) * 0.62
            static_env = 0.16 + 0.28 * u
            burst = 1.30 if ((i // 580) % 5) in (0, 2) else 0.85
            # Deep, rich clean D2 resonance (no muddy dissonance).
            drone = (
                0.20 * sin(tau * 73.42 * t)
                + 0.10 * sin(tau * 146.83 * t)
                + 0.06 * sin(tau * 110.00 * t)
            ) * (0.30 + 0.70 * u)
            sample = clack + lp * static_env * burst + drone

        elif t < t_converge:
            u = (t - t_slash) / dur_slash
            freq = 1650.0 * (0.095**u)
            slash_phase += tau * freq * inv_sr
            whoosh_env = sin(pi * u) ** 0.65
            steel = sin(slash_phase + 2.1 * sin(slash_phase * 2.73)) * 0.38 * whoosh_env
            wind_cut = lp * 0.38 * whoosh_env
            tsuba_ring = 0.0
            if u > 0.72:
                dt_ring = t - (t_slash + 0.72 * dur_slash)
                tsuba_ring = (
                    0.24 * sin(tau * 293.66 * dt_ring + 1.3 * sin(tau * 810.0 * dt_ring))
                    + 0.12 * sin(tau * 587.33 * dt_ring)
                ) * exp(-dt_ring * 15.0)
            sample = steel + wind_cut + tsuba_ring

        elif t < t_takeover:
            u = (t - t_converge) / dur_converge
            low_drone = (0.04 + 0.08 * (u * u)) * sin(tau * 73.42 * t)
            sample = lp * (0.025 + 0.04 * u) + low_drone
            for land_t, note_hz in land_times:
                dt = t - land_t
                if 0.0 <= dt < 0.24:
                    sample += _shamisen(dt, note_hz, decay=13.5) * 0.34

        elif t < t_hold:
            u = (t - t_takeover) / dur_takeover
            chaos = sin(pi * u) ** 0.72
            if u < 0.90:
                static_part = lp * (0.16 + 0.42 * chaos)
                pluck_sum = 0.0
                for p_t, note_hz in takeover_plucks:
                    dt = t - p_t
                    if 0.0 <= dt < 0.20:
                        pluck_sum += _shamisen(dt, note_hz, decay=14.5) * 0.34
                roll_sum = 0.0
                for hit_t in taiko_roll:
                    dt = t - hit_t
                    if 0.0 <= dt < 0.12:
                        roll_sum += _drum_voice(dt, "nagado", 0.36, 82.0, 0.0, raw_white)
                clack = _hyoshigi(t - clack_end_t) * 0.65
                sample = static_part + pluck_sum + roll_sum + clack
            else:
                tail = max(0.0, 1.0 - (u - 0.90) / 0.05)
                sample = _hyoshigi(t - clack_end_t) * 0.65 + lp * 0.14 * (tail * tail)

        elif t < t_hanko:
            dt = t - t_hold
            # Jin-daiko army war-march begins over subtle Shakuhachi & Orin bell shadow.
            vib = 1.6 * sin(tau * 5.0 * dt) * min(1.0, dt * 2.5)
            flute_freq = 293.66 + 17.47 * exp(-dt * 14.0) + vib
            flute_phase += tau * flute_freq * inv_sr
            flute_env = (1.0 - exp(-dt * 10.0)) * exp(-dt * 0.65)
            flute_shadow = (0.72 * sin(flute_phase) + 0.18 * sin(flute_phase * 2.0) + 0.12 * breath_lp) * 0.11 * flute_env
            bell = (0.04 * sin(tau * 587.33 * dt) + 0.03 * sin(tau * 589.80 * dt)) * exp(-dt * 1.5) * min(1.0, dt * 100.0)
            sample = drum_buf[i] + flute_shadow + bell

        elif t < t_fade:
            dt_h = t - t_hanko
            u_h = dt_h / dur_hanko
            # Distant samurai Horagai (war conch shell) swelling under the Hanko stamp & battle charge.
            conch_env = sin(pi * min(1.0, u_h / 0.52)) ** 1.4 if u_h < 0.52 else 0.0
            conch_hz = 146.83 * (1.0 + 0.014 * sin(tau * 3.8 * dt_h))
            conch_phase += tau * conch_hz * inv_sr
            conch = (
                0.55 * sin(conch_phase)
                + 0.30 * sin(conch_phase * 2.0)
                + 0.18 * sin(conch_phase * 3.0)
                + 0.08 * breath_lp
            ) * 0.12 * conch_env
            stamp_clack = _hyoshigi(dt_h) * 0.55
            # Inside-outward obliteration shockwave static blooms cleanly from u_h >= 0.36 onward.
            blast_static = 0.0
            if u_h >= 0.35:
                u_blast = (u_h - 0.35) / 0.65
                blast_env = (0.08 + 0.24 * sin(pi * min(1.0, u_blast * 1.15)) ** 0.7) * (0.75 + 0.25 * u_blast)
                blast_static = lp * blast_env
            sample = drum_buf[i] + conch + stamp_clack + blast_static

        else:
            p = min(1.0, (t - t_fade) / dur_fade_active)
            # Obliterated static cools smoothly into dark embers while final Tsuzumi & solitary Ōdaiko resonate.
            fade_flute_phase += tau * 293.66 * (1.0 - 0.02 * p * p) * inv_sr
            flute_tail = (0.06 * sin(fade_flute_phase) + 0.04 * breath_lp) * ((1.0 - p) ** 1.8)
            ember_env = ((1.0 - p) ** 1.5) * 0.24
            ember_gate = 1.0 if (p < 0.35 or abs(held_noise) > 0.40 + p * 0.45) else 0.0
            sample = drum_buf[i] + flute_tail + lp * ember_env * ember_gate

        # Full clean 16-bit dynamic range with warm analog soft-saturation (no 5-bit quantization fuzz!).
        sample = tanh(sample * 1.10)
        if i < 88:
            sample *= i / 88.0
        rem = t_silent - t
        if rem < 0.045:
            sample *= max(0.0, rem / 0.045)
        pcm[i] = int(sample * gain)

    return _encode_wav(pcm, sample_rate)


def _get_intro_wav() -> bytes:
    """Return the cached in-memory Code Puppy intro WAV bytes."""
    global _INTRO_WAV
    if _INTRO_WAV is not None:
        return _INTRO_WAV
    wav = synthesize_intro_wav()
    with _SOUND_LOCK:
        if _INTRO_WAV is None:
            _INTRO_WAV = wav
        return _INTRO_WAV


def _get_finale_wav() -> bytes:
    """Return the cached in-memory Tanukura finale WAV bytes."""
    global _FINALE_WAV
    if _FINALE_WAV is not None:
        return _FINALE_WAV
    wav = synthesize_finale_wav()
    with _SOUND_LOCK:
        if _FINALE_WAV is None:
            _FINALE_WAV = wav
        return _FINALE_WAV


def _prewarm_finale_sound() -> None:
    """Pre-synthesize the finale WAV on a daemon thread during Code Puppy's intro."""
    if not _sound_enabled() or _FINALE_WAV is not None:
        return
    try:
        threading.Thread(target=_get_finale_wav, name="tanukura-splash-synth", daemon=True).start()
    except RuntimeError:
        pass


def _start_winmm_pcm(wav_bytes: bytes) -> Callable[[], None] | None:
    """Stream in-memory WAV PCM via Windows ``winmm.dll`` with instant reset support.

    Unlike ``winsound.PlaySound(SND_MEMORY)``, ``waveOutWrite`` plays asynchronously
    straight from RAM AND lets ``waveOutReset`` cut off the intro audio in ~5ms the
    instant the Tanukura takeover begins. Zero files on disk.
    """
    import ctypes
    from ctypes import wintypes

    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        pcm_data = wf.readframes(wf.getnframes())

    class _WaveFormatEx(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    class _WaveHdr(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_size_t),
        ]

    winmm = ctypes.WinDLL("winmm")
    hwo = ctypes.c_void_p()
    block_align = channels * sampwidth
    wfx = _WaveFormatEx(
        1,
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        sampwidth * 8,
        0,
    )
    if winmm.waveOutOpen(ctypes.byref(hwo), 0xFFFFFFFF, ctypes.byref(wfx), 0, 0, 0) != 0:
        return None

    cancel = threading.Event()
    handle_lock = threading.Lock()
    closed = [False]

    def _run() -> None:
        buf = ctypes.create_string_buffer(pcm_data, len(pcm_data))
        hdr = _WaveHdr(
            ctypes.cast(buf, ctypes.c_char_p),
            len(pcm_data),
            0,
            0,
            0,
            0,
            None,
            0,
        )
        try:
            if winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                return
            try:
                if winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                    return
                while not cancel.is_set() and (hdr.dwFlags & 0x00000001) == 0:
                    cancel.wait(0.01)
            finally:
                with handle_lock:
                    if not closed[0]:
                        winmm.waveOutReset(hwo)
                        winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
        except Exception:  # noqa: BLE001 - best-effort audio cleanup
            pass
        finally:
            with handle_lock:
                if not closed[0]:
                    closed[0] = True
                    winmm.waveOutClose(hwo)

    def _stop() -> None:
        cancel.set()
        with handle_lock:
            if not closed[0]:
                try:
                    winmm.waveOutReset(hwo)
                except Exception:  # noqa: BLE001 - best-effort interrupt
                    pass

    threading.Thread(target=_run, name="tanukura-splash-winmm", daemon=True).start()
    return _stop


def _play_wav_bytes(wav: bytes) -> bool:
    """Play in-memory WAV bytes non-blockingly, interrupting any prior splash audio."""
    global _ACTIVE_AUDIO_STOP
    _stop_finale_sound()
    try:
        if sys.platform == "win32":
            stopper = _start_winmm_pcm(wav)
            if stopper is not None:
                _ACTIVE_AUDIO_STOP = stopper
                return True
            import winsound

            def _play_win(data: bytes) -> None:
                try:
                    winsound.PlaySound(data, winsound.SND_MEMORY)
                except Exception:  # noqa: BLE001 - best-effort audio
                    pass

            threading.Thread(
                target=_play_win,
                args=(wav,),
                name="tanukura-splash-audio",
                daemon=True,
            ).start()
            def _stop_winsound() -> None:
                winsound.PlaySound(None, 0)

            _ACTIVE_AUDIO_STOP = _stop_winsound
            return True

        if sys.platform.startswith("linux"):
            player = shutil.which("paplay") or shutil.which("aplay")
            if not player:
                return False
            cmd = [player, "-q", "-"] if os.path.basename(player) == "aplay" else [player]
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            def _feed(p: subprocess.Popen[bytes], data: bytes) -> None:
                try:
                    if p.stdin is not None:
                        p.stdin.write(data)
                        p.stdin.close()
                except OSError:
                    pass

            threading.Thread(
                target=_feed,
                args=(proc, wav),
                name="tanukura-splash-audio",
                daemon=True,
            ).start()
            _ACTIVE_AUDIO_STOP = proc.terminate
            return True
    except Exception:  # noqa: BLE001 - audio is best-effort and must never break startup
        return False
    return False


def _play_intro_sound() -> bool:
    """Start Code Puppy's playful 16-bit intro loop asynchronously from RAM."""
    if not _sound_enabled():
        return False
    try:
        return _play_wav_bytes(_get_intro_wav())
    except Exception:  # noqa: BLE001 - audio is best-effort
        return False


def _play_finale_sound() -> bool:
    """Interrupt any intro audio and play the dark 16-bit Tanukura finale from RAM."""
    if not _sound_enabled():
        return False
    try:
        return _play_wav_bytes(_get_finale_wav())
    except Exception:  # noqa: BLE001 - audio is best-effort
        return False


def _stop_finale_sound() -> None:
    """Stop any currently playing splash audio cleanly."""
    global _ACTIVE_AUDIO_STOP
    stopper = _ACTIVE_AUDIO_STOP
    _ACTIVE_AUDIO_STOP = None
    if stopper is None:
        return
    try:
        stopper()
    except Exception:  # noqa: BLE001 - best-effort cleanup
        pass


def _wall_tick(splash: object, tick: int, *, clock: Callable[[], float] = time.monotonic) -> int:
    """The frame to animate on: the wall clock's, never behind the splash's own count.

    Code Puppy waits a fixed `FRAME_SECONDS` *after* painting each frame, so its real cadence
    is slower than 30 fps and a frame-counted scene drags — and a finale measured in frames
    overruns the launch. Counting on the clock keeps both on time; `max` keeps ticks monotonic.
    """
    started = getattr(splash, "_tanukura_started_at", None)
    if started is None:
        started = clock()
        splash._tanukura_started_at = started  # type: ignore[attr-defined]
        splash._tanukura_tick_offset = tick  # type: ignore[attr-defined]
    offset = getattr(splash, "_tanukura_tick_offset", 0)
    return max(tick, offset + int((clock() - started) / FRAME_SECONDS))


def _intro_duration_ticks(
    scene: object,
    columns: int,
    lines: int,
    *,
    default: int = INTRO_TICKS,
) -> int:
    """Ticks needed for one full cycle of Code Puppy's randomly chosen scene.

    Uses only the scene's ``__name__`` and terminal geometry so we never touch or
    enumerate ``code_puppy.splash.SCENES`` — any new scenes upstream adds play at
    random automatically and get the full ``default`` duration.
    """
    width = max(1, columns - 1)
    stage = max(1, lines - CAPTION_ROWS)
    name = getattr(scene, "__name__", "")
    if name == "paw_trail":
        # Full pass of paw prints stamping across the stage and fading cleanly down the ramp.
        steps = max(1, (width - 5) // 7 + 1)
        ticks = steps * 4 + 72
    elif name == "kibble_rain":
        # Full kibble rain revealing the giant glinting paw with a beat to admire it.
        ticks = int(round(stage * 3.2)) + 48
    elif name == "sniff":
        # Full sonar wave sweeping all treats with an extra beat before hijack.
        reach = math.hypot(width / 4.0, stage / 2.0)
        ticks = int(round(reach / 0.4)) + 52
    else:
        ticks = default
    return max(MIN_INTRO_TICKS, min(MAX_INTRO_TICKS, ticks))


def install_splash_takeover(
    *,
    intro_ticks: int | None = None,
    min_intro_ticks: int = MIN_INTRO_TICKS,
) -> bool:
    """Patch Code Puppy's splash so the launch ends in the Tanukura handoff.

    Leaves ``code_puppy.splash.SCENES`` untouched so Code Puppy keeps choosing from
    all of its scenes at random (including any added upstream), lets the full intro
    animation play, and then glitches directly over it into the Tanukura finale.

    Safe to call when the splash is already painting: ``frame`` and ``stop`` are
    patched on the class, so the running instance picks them up on its next
    frame. Returns ``False`` when Code Puppy is not installed, or when
    ``TANUKURA_NO_SPLASH_TAKEOVER`` is set (the vanilla launch).
    """
    if os.environ.get("TANUKURA_NO_SPLASH_TAKEOVER"):
        return False
    try:
        from code_puppy import splash as splash_module
    except Exception:  # noqa: BLE001
        return False
    try:
        _register_basic_colours()
    except Exception:  # noqa: BLE001
        pass
    splash_class = getattr(splash_module, "Splash", None)
    if not isinstance(splash_class, type):
        return False
    if getattr(splash_class, "_tanukura_takeover", False):
        return True

    original_frame = getattr(splash_class, "frame", None)
    original_stop = getattr(splash_class, "stop", None)
    if not callable(original_frame) or not callable(original_stop):
        return False
    _STATE["caption"] = getattr(splash_module, "caption", None)

    def _adopt(splash: object, tick: int, columns: int, lines: int) -> None:
        """Swap the running splash's scene for the dispatcher, once."""
        if getattr(splash, "_tanukura_intro", None) is not None:
            return
        if not hasattr(splash, "_scene"):
            return
        _STATE["finale"] = False
        _STATE["finale_tick"] = None
        splash._tanukura_intro = splash._scene
        splash._tanukura_tick = tick
        full_intro = (
            intro_ticks
            if intro_ticks is not None
            else _intro_duration_ticks(splash._scene, columns, lines)
        )
        splash._tanukura_finale_at = max(full_intro, tick + min_intro_ticks)
        splash._tanukura_sound_started = False
        splash._scene = _dispatcher(splash)
        if tick < splash._tanukura_finale_at:
            _play_intro_sound()
        _prewarm_finale_sound()

    def _dispatcher(splash: object):
        """Code Puppy's full scene, seamlessly glitched over into the Tanukura finale."""

        def scene(canvas: object, tick: int) -> None:
            if tick < splash._tanukura_finale_at:
                splash._tanukura_intro(canvas, tick)
                return
            finale_tick = tick - splash._tanukura_finale_at
            _STATE["finale"] = True
            _STATE["finale_tick"] = finale_tick
            if not getattr(splash, "_tanukura_sound_started", False):
                splash._tanukura_sound_started = True
                _play_finale_sound()
            if finale_tick < GLITCH_TICKS:
                # Paint Code Puppy's live scene underneath so the glitch visibly tears over it.
                splash._tanukura_intro(canvas, tick)
            tanukura_finale(canvas, finale_tick)

        return scene

    def frame(self, tick: int, columns: int, lines: int) -> str:
        wall_tick = _wall_tick(self, tick)
        _adopt(self, wall_tick, columns, lines)
        self._tanukura_tick = wall_tick
        return original_frame(self, wall_tick, columns, lines)

    def stop(self) -> None:
        """Let the full Code Puppy scene and Tanukura finale finish, then hand the screen back."""
        finished_naturally = True
        if getattr(self, "_tanukura_intro", None) is not None and getattr(self, "_thread", None) is not None:
            target = self._tanukura_finale_at + FINALE_TICKS
            deadline = time.monotonic() + MAX_FINALE_SECONDS
            while self._tanukura_tick < target and time.monotonic() < deadline:
                if not self._thread.is_alive():
                    break
                time.sleep(FRAME_SECONDS)
            finished_naturally = self._tanukura_tick >= target
        if not finished_naturally:
            _stop_finale_sound()
        return original_stop(self)

    splash_class.frame = frame
    splash_class.stop = stop
    splash_class._tanukura_takeover = True
    splash_module.caption = tanukura_caption
    return True
