"""Extract a CJK glyph from a system font as an SVG path.

Hand-authoring kanji outlines is a losing game -- the strokes are too intricate
to fake convincingly. This pulls the real glyph from MS Gothic and emits a
path, so the seal renders identically on every machine with no font dependency.

Usage:
    python glyph_to_path.py 狸 --size 128 --out glyph.txt
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# The Windows console is cp1252; kanji would raise on print.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont, TTCollection

# MS Gothic ships with every Windows install and has full CJK coverage.
FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msgothic.ttc",
    r"C:\Windows\Fonts\YuGothB.ttc",
    r"C:\Windows\Fonts\YuGothM.ttc",
)


def load_font() -> TTFont:
    """Open the first available CJK font, preferring the boldest weight."""
    for candidate in FONT_CANDIDATES:
        path = Path(candidate)
        if not path.exists():
            continue
        if path.suffix.lower() == ".ttc":
            collection = TTCollection(str(path))
            # Prefer a face that actually has the glyph; index 0 is fine for
            # MS Gothic, which is a single-face collection.
            return collection.fonts[0]
        return TTFont(str(path))
    raise FileNotFoundError("No CJK font found in the candidate list")


def glyph_path(char: str, size: int, font: TTFont) -> tuple[str, float, float]:
    """Return (svg path data, advance width, units per em) for one character."""
    cmap = font.getBestCmap()
    codepoint = ord(char)
    if codepoint not in cmap:
        raise ValueError(f"{char!r} not present in font cmap")

    glyph_name = cmap[codepoint]
    glyph_set = font.getGlyphSet()
    glyph = glyph_set[glyph_name]

    pen = SVGPathPen(glyph_set)
    # Flip Y: font space is Y-up, SVG is Y-down.
    transform = TransformPen(pen, (1, 0, 0, -1, 0, 0))
    glyph.draw(transform)

    units_per_em = font["head"].unitsPerEm
    advance = glyph.width
    return pen.getCommands(), advance, units_per_em


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("char", help="character to extract")
    parser.add_argument("--size", type=int, default=128, help="target box size in px")
    parser.add_argument("--out", type=Path, default=None, help="write path data here")
    args = parser.parse_args()

    font = load_font()
    path_data, advance, upem = glyph_path(args.char, args.size, font)

    scale = args.size / upem
    print(f"char={args.char} upem={upem} advance={advance} scale={scale:.4f}")
    print(f"path length: {len(path_data)} chars")

    if args.out:
        args.out.write_text(path_data, encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(path_data[:400] + ("..." if len(path_data) > 400 else ""))

    return 0


if __name__ == "__main__":
    sys.exit(main())
