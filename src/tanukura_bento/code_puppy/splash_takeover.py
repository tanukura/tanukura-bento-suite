"""Take over Code Puppy's startup splash and hand the screen to the Tanukura TUI.

Code Puppy paints one of its own scenes while the runtime imports, then pax calls
``Splash.stop()`` and the screen goes back to the terminal. This module patches
that splash *live* — the plugin loads while the animation is already running, so
the class-level patch is picked up on the next frame — and plays a finale on the
way out:

    glitch → samurai cut → "TANUKURA" flies in from the canvas centre → settle

A scene is a pure function of ``(canvas, tick)``, so every frame can be drawn and
tested on its own. Colours are Code Puppy's own hex values (``code_puppy.colors``),
which is what makes them work on 16-colour terminals too.
"""

from __future__ import annotations

import os
import random
import time
from collections.abc import Callable
from typing import NamedTuple

try:  # Code Puppy's palette; mirrored below so the suite's tests need no puppy.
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
    BLUE, CYAN, GREEN = "#0087FF", "#0097A7", "#3A9A3A"
    YELLOW, RED, ORCHID = "#A88400", "#E5484D", "#CC55CC"
    GREY, CHARCOAL, GRAPHITE = "#808080", "#3A3A3A", "#5F5F5F"

try:  # How many rows the splash keeps for its caption.
    from code_puppy.splash.scenes import CAPTION_ROWS
except ImportError:  # pragma: no cover - only when Code Puppy is not installed
    CAPTION_ROWS = 3

__all__ = [
    "CONVERGE_TICKS",
    "FINALE_TICKS",
    "GLITCH_TICKS",
    "HOLD_TICKS",
    "SLASH_TICKS",
    "WORD",
    "install_splash_takeover",
    "tanukura_caption",
    "tanukura_finale",
]

WORD = "TANUKURA"
CAPTION = "t a n u k u r a"
FRAME_SECONDS = 1 / 30
"""The cadence Code Puppy's splash aims for — and the tick rate Tanukura animates at."""

INTRO_TICKS = 45
"""How long Code Puppy's own scene plays before the finale, on a slow import."""
MIN_INTRO_TICKS = 18
"""How much of that scene to keep when the patch lands mid-animation."""
MAX_FINALE_SECONDS = 6.0
"""Never hold a launch hostage to the finale."""

GLITCH_TICKS = 16
SLASH_TICKS = 14
CONVERGE_TICKS = 30
HOLD_TICKS = 20
FINALE_TICKS = GLITCH_TICKS + SLASH_TICKS + CONVERGE_TICKS + HOLD_TICKS
"""80 frames, about 2.7 seconds."""

RAMP = (BLUE, CYAN, GREEN)
"""Code Puppy's banner ramp, so the wordmark hands over to the banner seamlessly."""

NOISE = "░▒▓▚▞╱╲|/\\<>[]{}01#"
LETTER_HEIGHT = 5
FLIGHT_TICKS = 18
STAGGER_TICKS = 1.5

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


_STATE: dict[str, object] = {"finale": False, "caption": None}
"""What ``Splash.frame`` cannot see from a scene: whether the finale is on, and
the caption to restore. Module state because the splash calls ``caption`` as a
module global."""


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
    colour: str,
    rng: random.Random,
    *,
    corrupt: float = 0.0,
) -> None:
    """Paint one block letter, glitched and clamped to the stage."""
    stage = _stage_height(canvas)
    y = max(0, min(y, stage - LETTER_HEIGHT))
    for row, glyphs in enumerate(mark.glyphs[letter]):
        for column, glyph in enumerate(glyphs):
            if glyph == " ":
                continue
            if corrupt and rng.random() < corrupt * 0.35:
                glyph = rng.choice("░▒▓")
            canvas.put(x + column, y + row, glyph, colour)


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
    """Every letter flies in from the canvas centre, glitching until it lands."""
    mark = _wordmark(canvas)
    if mark is None:
        _glitch(canvas, tick, density=0.02)
        return
    stage = _stage_height(canvas)
    centre_x = max(0, (canvas.width - mark.letter_width) // 2)
    centre_y = max(0, (stage - LETTER_HEIGHT) // 2)
    for index, letter in enumerate(WORD):
        elapsed = tick - index * STAGGER_TICKS
        if elapsed < 0:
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
        landed = arrived and elapsed < FLIGHT_TICKS + 2
        colour = YELLOW if landed else RAMP[index * len(RAMP) // len(WORD)]
        _letter(canvas, mark, letter, x, y, colour, rng, corrupt=1 - eased)


def _settled(canvas: object, tick: int) -> None:
    """The wordmark, underlined, with a golden glint sweeping through it."""
    mark = _wordmark(canvas)
    if mark is None:
        return
    for index, letter in enumerate(WORD):
        sweep = (index * mark.letter_width - tick) % 24 < 2
        colour = YELLOW if sweep else RAMP[index * len(RAMP) // len(WORD)]
        x = mark.left + index * (mark.letter_width + mark.gap)
        _letter(canvas, mark, letter, x, mark.top, colour, random.Random(0))
    rule_row = mark.top + LETTER_HEIGHT + 1
    if rule_row < _stage_height(canvas):
        for x in range(mark.left, mark.left + mark.width):
            canvas.put(x, rule_row, "─", GRAPHITE)


def tanukura_finale(canvas: object, tick: int) -> None:
    """Frame ``tick`` of the finale: glitch, cut, fly-in, settle.

    A pure function of the canvas size and the frame number, like every Code
    Puppy splash scene, so any frame can be drawn on its own.
    """
    if tick < GLITCH_TICKS:
        _glitch(canvas, tick, density=0.03 + 0.05 * tick / GLITCH_TICKS)
    elif tick < GLITCH_TICKS + SLASH_TICKS:
        _slash(canvas, tick - GLITCH_TICKS)
    elif tick < GLITCH_TICKS + SLASH_TICKS + CONVERGE_TICKS:
        _converge(canvas, tick - GLITCH_TICKS - SLASH_TICKS)
    else:
        _settled(canvas, tick - GLITCH_TICKS - SLASH_TICKS - CONVERGE_TICKS)


def tanukura_caption(canvas: object, tick: int) -> None:
    """``WORD`` in the ramp's colours with a golden glint, once the finale starts.

    Before that it delegates to Code Puppy's own caption, so its scene keeps its
    ``c o d e   p u p p y``.
    """
    original = _STATE["caption"]
    if not _STATE["finale"] and callable(original):
        original(canvas, tick)
        return
    left = (canvas.width - len(CAPTION)) // 2
    for index, glyph in enumerate(CAPTION):
        glint = (index - tick // 2) % 30 < 2
        colour = YELLOW if glint else RAMP[index * len(RAMP) // len(CAPTION)]
        canvas.put(left + index, canvas.height - 2, glyph, colour)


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


def install_splash_takeover(
    *,
    intro_ticks: int = INTRO_TICKS,
    min_intro_ticks: int = MIN_INTRO_TICKS,
) -> bool:
    """Patch Code Puppy's splash so the launch ends in the Tanukura handoff.

    Safe to call when the splash is already painting: ``frame`` and ``stop`` are
    patched on the class, so the running instance picks them up on its next
    frame. Returns ``False`` when Code Puppy is not installed, or when
    ``TANUKURA_NO_SPLASH_TAKEOVER`` is set (the vanilla launch).
    """
    if os.environ.get("TANUKURA_NO_SPLASH_TAKEOVER"):
        return False
    try:
        from code_puppy import splash as splash_module
    except ImportError:
        return False
    splash_class = splash_module.Splash
    if getattr(splash_class, "_tanukura_takeover", False):
        return True

    original_frame = splash_class.frame
    original_stop = splash_class.stop
    _STATE["caption"] = getattr(splash_module, "caption", None)

    def _adopt(splash: object, tick: int) -> None:
        """Swap the running splash's scene for the dispatcher, once."""
        if getattr(splash, "_tanukura_intro", None) is not None:
            return
        _STATE["finale"] = False
        splash._tanukura_intro = splash._scene
        splash._tanukura_tick = tick
        splash._tanukura_finale_at = max(intro_ticks, tick + min_intro_ticks)
        splash._scene = _dispatcher(splash)

    def _dispatcher(splash: object):
        """Code Puppy's scene until the finale, then the finale."""

        def scene(canvas: object, tick: int) -> None:
            if tick < splash._tanukura_finale_at:
                splash._tanukura_intro(canvas, tick)
                return
            _STATE["finale"] = True
            tanukura_finale(canvas, tick - splash._tanukura_finale_at)

        return scene

    def frame(self, tick: int, columns: int, lines: int) -> str:
        wall_tick = _wall_tick(self, tick)
        _adopt(self, wall_tick)
        self._tanukura_tick = wall_tick
        return original_frame(self, wall_tick, columns, lines)

    def stop(self) -> None:
        """Let the finale finish, then hand the screen back."""
        if getattr(self, "_tanukura_intro", None) is not None and getattr(self, "_thread", None) is not None:
            self._tanukura_finale_at = min(self._tanukura_finale_at, self._tanukura_tick)
            target = self._tanukura_finale_at + FINALE_TICKS
            deadline = time.monotonic() + MAX_FINALE_SECONDS
            while self._tanukura_tick < target and time.monotonic() < deadline:
                if not self._thread.is_alive():
                    break
                time.sleep(FRAME_SECONDS)
        return original_stop(self)

    splash_class.frame = frame
    splash_class.stop = stop
    splash_class._tanukura_takeover = True
    splash_module.caption = tanukura_caption
    return True
