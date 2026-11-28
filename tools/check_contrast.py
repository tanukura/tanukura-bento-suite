"""WCAG contrast check for the brand marks against the console rail."""

from __future__ import annotations

import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def luminance(hex_colour: str) -> float:
    value = hex_colour.lstrip("#")
    channels = [int(value[i : i + 2], 16) / 255 for i in (0, 2, 4)]

    def linearise(channel: float) -> float:
        return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4

    r, g, b = (linearise(c) for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def ratio(foreground: str, background: str) -> float:
    a, b = luminance(foreground), luminance(background)
    high, low = max(a, b), min(a, b)
    return (high + 0.05) / (low + 0.05)


RAIL = "#0D0C0A"
CANDIDATES = {
    "navy (source)": "#1C2333",
    "ink": "#F2EBDD",
    "gold": "#D9B978",
    "gold_hi": "#E8C98A",
    "ink_mid": "#B5AC9C",
    "vermilion_hi": "#D9533C",
}

print(f"background: rail {RAIL}\n")
for name, colour in CANDIDATES.items():
    value = ratio(colour, RAIL)
    verdict = "PASS AA" if value >= 4.5 else ("large-only" if value >= 3.0 else "FAIL")
    print(f"  {name:16s} {colour}  {value:5.2f}:1  {verdict}")
