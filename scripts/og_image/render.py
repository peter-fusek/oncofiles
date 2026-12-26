"""Render both link cards from their SVG (#849, #1645).

    uv run --with playwright --with pillow --with "fonttools[woff]" \
        python scripts/og_image/render.py

``og-image.svg`` / ``og-image-sk.svg`` are the source; this script embeds the
Outfit glyphs their text needs (a subset of ``src/oncofiles/fonts``) and writes
``og-image.png`` / ``og-image-sk.png``, so each pair stays in step. A dev tool
with the installed Chrome, never an app dependency.
"""

from __future__ import annotations

import base64
import io
import re
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont
from PIL import Image
from playwright.sync_api import sync_playwright

PKG = Path(__file__).resolve().parents[2] / "src" / "oncofiles"


def _faces(text: str) -> str:
    out = []
    for weight in (700, 300):
        for part in ("latin", "latin-ext"):
            font = TTFont(PKG / "fonts" / f"outfit-v15-{part}-{weight}.woff2")
            chars = sorted(set(text) & {chr(c) for c in font.getBestCmap()})
            if not chars:
                continue
            options = subset.Options()
            options.flavor = "woff2"
            sub = subset.Subsetter(options)
            sub.populate(text="".join(chars))
            sub.subset(font)
            buf = io.BytesIO()
            font.flavor = "woff2"
            font.save(buf)
            data = base64.b64encode(buf.getvalue()).decode()
            ranges = ",".join(f"U+{ord(c):04X}" for c in chars)
            out.append(
                f"@font-face{{font-family:'Outfit';font-weight:{weight};"
                f"src:url(data:font/woff2;base64,{data}) format('woff2');unicode-range:{ranges}}}"
            )
    return "\n".join(out)


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1200, "height": 630})
        for stem in ("og-image", "og-image-sk"):
            path = PKG / f"{stem}.svg"
            svg = path.read_text(encoding="utf-8")
            body = svg[svg.index("</style>") :]
            faces = "<style>" + _faces(re.sub(r"<[^>]+>", "", body))
            start, end = svg.index("<style>"), svg.index("\n    .w {")
            svg = svg[:start] + faces + svg[end:]
            path.write_text(svg, encoding="utf-8")
            page.set_content(f'<body style="margin:0">{svg}</body>')
            page.evaluate("document.fonts.ready.then(() => true)")
            page.wait_for_timeout(300)
            image = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
            image.save(PKG / f"{stem}.png", optimize=True)
        browser.close()


if __name__ == "__main__":
    main()
