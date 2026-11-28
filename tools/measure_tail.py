"""Measure the tanuki tail geometry from the source lockup.

Scans the navy pixels in tanukura-logo.jpg and reports the pipe bands and the
eye ring, so the SVG can be traced from real numbers instead of eyeballed.
"""

from __future__ import annotations

import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from pathlib import Path

import numpy as np
from PIL import Image

SOURCE = Path(__file__).resolve().parents[2] / "tanukura-web" / "tanukura-logo.jpg"

# Navy is #1C2333; cream is #FBF4E8. Classify by distance.
NAVY = np.array([28, 35, 51])
CREAM = np.array([251, 243, 232])


def main() -> int:
    image = Image.open(SOURCE).convert("RGB")
    pixels = np.asarray(image, dtype=np.int16)
    print(f"source: {image.width}x{image.height}")

    navy_dist = np.linalg.norm(pixels - NAVY, axis=2)
    cream_dist = np.linalg.norm(pixels - CREAM, axis=2)
    is_navy = navy_dist < 60
    is_cream = cream_dist < 40

    # The tail lives in the top band of the lockup.
    tail_rows = slice(0, 200)
    navy_tail = is_navy[tail_rows, :]

    # For a column well right of the eye, report the navy runs (pipe bands).
    for column in (60, 300, 600, 850):
        runs = []
        start = None
        for y in range(navy_tail.shape[0]):
            if navy_tail[y, column]:
                if start is None:
                    start = y
                end = y
            elif start is not None:
                runs.append((start, end))
                start = None
        if start is not None:
            runs.append((start, end))
        print(f"column x={column}: navy runs {runs}")

    # Find the eye: the column where a cream disc sits inside navy.
    print("\nscanning for the eye (cream island inside navy):")
    for column in range(100, 260, 10):
        column_navy = navy_tail[:, column]
        column_cream = is_cream[tail_rows, column]
        # count cream pixels that are vertically between navy pixels
        navy_indices = np.where(column_navy)[0]
        cream_indices = np.where(column_cream)[0]
        if len(navy_indices) and len(cream_indices):
            inside = cream_indices[
                (cream_indices > navy_indices.min()) & (cream_indices < navy_indices.max())
            ]
            if len(inside) > 4:
                print(
                    f"  x={column}: cream island y {inside.min()}..{inside.max()} "
                    f"({len(inside)} px)"
                )

    return 0


if __name__ == "__main__":
    sys.exit(main())
