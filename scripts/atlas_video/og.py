"""Render the link-preview cards of the movement-atlas pages (#1645, U-150).

    uv run --no-project --with playwright python scripts/atlas_video/og.py

1200x630, the size ``summary_large_image`` shows uncropped (the square intro
poster was cut). Same words as the video's intro card (``COPY`` in render.py),
same palette and font as the site's ``og-image.svg``. Text only: no scene, no
person, no value. Output: ``src/oncofiles/atlas/og-{sk,en}.jpg``.
"""

from __future__ import annotations

import base64
from pathlib import Path

from playwright.sync_api import sync_playwright
from render import COPY

PKG = Path(__file__).resolve().parents[2] / "src" / "oncofiles"
BRAND = {"sk": "zdravomat", "en": "oncofiles"}


def _font(name: str) -> str:
    data = base64.b64encode((PKG / "fonts" / name).read_bytes()).decode()
    return f"url(data:font/woff2;base64,{data}) format('woff2')"


def html(lang: str) -> str:
    title, line1, line2 = COPY[lang]["intro"]
    title = title.replace(" k ", " k&nbsp;")  # no one-letter word at a line end
    faces = "".join(
        f"@font-face{{font-family:Outfit;font-weight:{weight};src:{_font(name)};"
        f"unicode-range:{chars}}}"
        for weight in (300, 700)
        for name, chars in (
            (f"outfit-v15-latin-{weight}.woff2", "U+0000-00FF,U+2000-206F"),
            (f"outfit-v15-latin-ext-{weight}.woff2", "U+0100-02BA"),
        )
    )
    return f"""<!DOCTYPE html><html lang="{lang}"><meta charset="utf-8"><style>{faces}
      body{{margin:0;width:1200px;height:630px;background:#000059;color:#fff;overflow:hidden;
        position:relative;font-family:Outfit,Arial,sans-serif}}
      i{{position:absolute;border-radius:50%;width:460px;height:460px;right:-190px;bottom:-200px;
        background:#33d6d6}}
      .b{{position:absolute;left:80px;top:70px;font-size:46px;font-weight:700;
        letter-spacing:-1.5px}}
      .b span{{color:#ff4646}}
      h1{{position:absolute;left:80px;top:178px;width:960px;margin:0;font-size:70px;
        line-height:1.08;letter-spacing:-1.6px;font-weight:700}}
      p{{position:absolute;left:80px;bottom:72px;margin:0;font-size:32px;line-height:1.4;
        font-weight:300;color:#d6dcf0}}
    </style><i></i><div class="b">{BRAND[lang]}<span>.</span></div><h1>{title}</h1>
    <p>{line1}<br>{line2}</p></html>"""


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": 1200, "height": 630})
        for lang in ("sk", "en"):
            page.set_content(html(lang))
            page.evaluate("document.fonts.ready.then(() => true)")
            page.screenshot(path=PKG / "atlas" / f"og-{lang}.jpg", type="jpeg", quality=88)
        browser.close()


if __name__ == "__main__":
    main()
