"""Extract the 狸 glyph outline from MS Gothic as a single SVG path.

Mirrors the technique already used in tanukura-hanko-only.svg: pull the
TrueType outline, flip the y axis (font units are y-up, SVG is y-down),
and emit one absolute path with even-odd fill so the counters punch out.
"""

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont, TTCollection

FONT = r"C:\Windows\Fonts\msgothic.ttc"
CHAR = "\u72f8"  # 狸


def load_glyph():
    collection = TTCollection(FONT)
    # Index 0 of msgothic.ttc is MS Gothic regular.
    font = collection.fonts[0]
    cmap = font.getBestCmap()
    glyph_name = cmap[ord(CHAR)]
    glyph_set = font.getGlyphSet()
    return font, glyph_name, glyph_set


def main():
    font, glyph_name, glyph_set = load_glyph()
    upem = font["head"].unitsPerEm
    glyph = glyph_set[glyph_name]

    # y-up -> y-down, then normalise so the glyph sits in a 1000-unit box.
    pen = SVGPathPen(glyph_set)
    transform = TransformPen(pen, (1, 0, 0, -1, 0, 0))
    glyph.draw(transform)
    path = pen.getCommands()

    print("upem:", upem)
    print("glyph:", glyph_name)
    print("path length:", len(path))
    print("path:", path)


if __name__ == "__main__":
    main()
