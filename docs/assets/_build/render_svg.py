"""Render an SVG file to PNG with headless Chromium (Playwright).

CairoSVG is unavailable on this box (no libcairo), so Chromium is the
renderer of record for visual verification.
"""

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright


def render(svg_path: Path, png_path: Path, width: int, height: int) -> None:
    svg_markup = svg_path.read_text(encoding="utf-8")
    html = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>html,body{margin:0;padding:0;background:#FBF4E8;}"
        f"svg{{display:block;width:{width}px;height:{height}px;}}</style>"
        f"</head><body>{svg_markup}</body></html>"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.set_content(html)
        page.wait_for_timeout(250)
        page.screenshot(path=str(png_path), full_page=False)
        browser.close()


def main() -> None:
    svg_path = Path(sys.argv[1])
    png_path = Path(sys.argv[2])
    width = int(sys.argv[3]) if len(sys.argv) > 3 else 1200
    height = int(sys.argv[4]) if len(sys.argv) > 4 else 630
    render(svg_path, png_path, width, height)
    print(f"rendered {svg_path.name} -> {png_path} ({width}x{height})")


if __name__ == "__main__":
    main()
