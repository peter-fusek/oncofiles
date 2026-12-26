"""Render the PNG and ICO icons of both brands from their SVG marks (#1645).

    uv run --with playwright --with pillow python scripts/site_icons/render.py

Source: ``src/oncofiles/favicon.svg`` (Oncofiles) and ``favicon-sk.svg``
(Zdravomat). A dev tool with the installed Chrome, never an app dependency.

- ``icon-256*.png``: the mark as drawn, rounded corners (connector directories);
- ``icon-192*.png``, ``icon-512*.png``, ``apple-touch-icon*.png``: full navy
  square with the mark inside the maskable safe zone (the phone cuts the shape);
- ``favicon*.ico``: 16, 32 and 48 px for browsers that ask for /favicon.ico.
"""

from __future__ import annotations

import io
import re
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

PKG = Path(__file__).resolve().parents[2] / "src" / "oncofiles"
NAVY = "#000059"
SAFE = 0.78  # share of the square the 32-unit mark takes on a maskable icon


def _maskable(svg: str) -> str:
    inner = re.search(r"<svg[^>]*>(.*)</svg>", svg, re.S).group(1)
    inner = re.sub(r"<rect[^>]*/>", "", inner)
    # the mark's own box is centred on (16.3, 16): keep it in the middle
    move = 16 - 16.3 * SAFE, 16 - 16 * SAFE
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        f'<rect width="32" height="32" fill="{NAVY}"/>'
        f'<g transform="translate({move[0]:.3f} {move[1]:.3f}) scale({SAFE})">{inner}</g></svg>'
    )


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")

        def shot(svg: str, size: int) -> bytes:
            page = browser.new_page(viewport={"width": size, "height": size})
            sized = svg.replace("<svg ", f'<svg width="{size}" height="{size}" ', 1)
            page.set_content(f'<body style="margin:0">{sized}</body>')
            data = page.screenshot(omit_background=True)
            page.close()
            return data

        def save(name: str, data: bytes, *, alpha: bool) -> None:
            image = Image.open(io.BytesIO(data))
            (image if alpha else image.convert("RGB")).save(PKG / name, optimize=True)

        for suffix in ("", "-sk"):
            svg = (PKG / f"favicon{suffix}.svg").read_text(encoding="utf-8")
            if suffix:  # icon-256.png is the published registry icon, unchanged
                save(f"icon-256{suffix}.png", shot(svg, 256), alpha=True)
            full = _maskable(svg)
            for name, size in (("icon-192", 192), ("icon-512", 512), ("apple-touch-icon", 180)):
                save(f"{name}{suffix}.png", shot(full, size), alpha=False)
            big = Image.open(io.BytesIO(shot(svg, 48)))
            small = [Image.open(io.BytesIO(shot(svg, n))) for n in (16, 32)]
            big.save(
                PKG / f"favicon{suffix}.ico",
                sizes=[(16, 16), (32, 32), (48, 48)],
                append_images=small,
            )
        browser.close()


if __name__ == "__main__":
    main()
