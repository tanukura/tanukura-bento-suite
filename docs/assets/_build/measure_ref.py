"""Measure the reference logo raster so the SVG rebuild matches it.

Samples the cream ground, the ink navy, the vermilion, and reports the
bounding boxes of each colour region in the 1200x630 reference frame.
"""

from collections import Counter
from pathlib import Path

from PIL import Image

REF = Path(__file__).resolve().parent / "reference.png"


def classify(px):
    r, g, b = px[:3]
    if r > 235 and g > 225 and b > 205:
        return "cream"
    if r < 70 and g < 70 and b < 90:
        return "ink"
    if r > 140 and g < 90 and b < 80:
        return "red"
    return "other"


def main():
    im = Image.open(REF).convert("RGB")
    w, h = im.size
    print("size:", w, h)
    px = im.load()

    counts = Counter()
    boxes = {}
    for y in range(h):
        for x in range(w):
            kind = classify(px[x, y])
            counts[kind] += 1
            if kind in ("ink", "red"):
                bx = boxes.setdefault(kind, [x, y, x, y])
                bx[0] = min(bx[0], x)
                bx[1] = min(bx[1], y)
                bx[2] = max(bx[2], x)
                bx[3] = max(bx[3], y)

    print("counts:", counts.most_common())
    for kind, bx in boxes.items():
        print(f"{kind} bbox: x {bx[0]}..{bx[2]}  y {bx[1]}..{bx[3]}")

    # Dominant exact colours
    exact = Counter(im.getdata())
    print("top colours:", exact.most_common(6))


if __name__ == "__main__":
    main()
