"""Render the e-mail wordmarks ``zdravomat.`` and ``oncofiles.`` as PNG.

Dev tool only, never an app dependency (the installed Chrome is used):

    uv run --no-project --with playwright python scripts/mail_images/wordmark.py \
        --out src/oncofiles/mail_images

White Outfit Bold with the coral dot on the navy of the mail header (the
landing's tokens), drawn at twice the size the mail shows (``SCALE``), from
our own self-hosted font files: no network. The navy is part of the picture,
so a client that darkens or inverts the header keeps the mark readable.
``mail_assets.MAIL_LOGOS`` is the allowlist that serves them.
"""

from __future__ import annotations

import argparse
import base64
from pathlib import Path

from playwright.sync_api import sync_playwright

FONTS = Path(__file__).resolve().parents[2] / "src" / "oncofiles" / "fonts"
NAVY, CORAL, WHITE = "#000059", "#ff4646", "#ffffff"  # mail_kit tokens
SIZE = 28  # px, the wordmark's font size in the mail
SCALE = 2
WORDS = {"sk": "zdravomat", "en": "oncofiles"}

PAGE = """<!doctype html><html><head><meta charset="utf-8"><style>
@font-face {{ font-family: Outfit; font-weight: 700;
  src: url("{latin}") format("woff2"); unicode-range: U+0000-00FF; }}
@font-face {{ font-family: Outfit; font-weight: 700;
  src: url("{ext}") format("woff2"); unicode-range: U+0100-024F; }}
html, body {{ margin: 0; background: {navy}; }}
#mark {{ display: inline-block; padding: 4px 2px; font: 700 {size}px/1 Outfit;
  letter-spacing: -0.5px; color: {white}; background: {navy}; }}
#mark span {{ color: {coral}; }}
</style></head><body><div id="mark">{word}<span>.</span></div></body></html>"""


def _data_uri(name: str) -> str:
    # a page set by set_content may not read file:// URLs
    return "data:font/woff2;base64," + base64.b64encode((FONTS / name).read_bytes()).decode()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    out = Path(ap.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(device_scale_factor=SCALE)
        for lang, word in WORDS.items():
            page.set_content(
                PAGE.format(
                    latin=_data_uri("outfit-v15-latin-700.woff2"),
                    ext=_data_uri("outfit-v15-latin-ext-700.woff2"),
                    navy=NAVY,
                    coral=CORAL,
                    white=WHITE,
                    size=SIZE,
                    word=word,
                )  # fmt: skip
            )
            page.evaluate("document.fonts.ready")
            assert page.evaluate("document.fonts.check('700 28px Outfit')"), "font not loaded"
            box = page.locator("#mark").bounding_box()
            path = out / f"logo-{lang}.png"
            page.locator("#mark").screenshot(path=str(path))
            print(path.name, round(box["width"]), round(box["height"]), path.stat().st_size)
        browser.close()


if __name__ == "__main__":
    main()
