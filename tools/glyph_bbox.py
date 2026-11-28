"""Report the exact bounding box of a glyph so it can be centred in a seal."""

from __future__ import annotations

import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fontTools.pens.boundsPen import BoundsPen
from fontTools.ttLib import TTCollection, TTFont
from pathlib import Path


def load_font() -> TTFont:
    for candidate in (r"C:\Windows\Fonts\msgothic.ttc", r"C:\Windows\Fonts\YuGothB.ttc"):
        path = Path(candidate)
        if not path.exists():
            continue
        if path.suffix.lower() == ".ttc":
            return TTCollection(str(path)).fonts[0]
        return TTFont(str(path))
    raise FileNotFoundError("no CJK font")


def main() -> int:
    char = sys.argv[1] if len(sys.argv) > 1 else "狸"
    font = load_font()
    cmap = font.getBestCmap()
    glyph_name = cmap[ord(char)]
    glyph_set = font.getGlyphSet()
    glyph = glyph_set[glyph_name]

    pen = BoundsPen(glyph_set)
    glyph.draw(pen)

    upem = font["head"].unitsPerEm
    x_min, y_min, x_max, y_max = pen.bounds
    print(f"char={char} upem={upem}")
    print(f"bounds: x {x_min}..{x_max}  y {y_min}..{y_max}")
    print(f"width={x_max - x_min}  height={y_max - y_min}")
    print(f"advance={glyph.width}")

    # Suggest a transform that maps the glyph into a target box.
    box = 96.0
    scale = box / max(x_max - x_min, y_max - y_min)
    # SVG is Y-down; font is Y-up. Flip, then shift so the glyph sits in box.
    tx = (128 - (x_max - x_min) * scale) / 2 - x_min * scale
    ty = (128 + (y_max - y_min) * scale) / 2 + y_min * scale
    print(f"suggested: translate({tx:.2f} {ty:.2f}) scale({scale:.5f} -{scale:.5f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
