"""One look for the small server-rendered pages (#1262).

The pages a person reaches from an e-mail link or from an assistant's
connection flow (the ``/q`` confirm and result pages, the consent page, the
read-only link page) carry the same look as the mails of ``mail_kit``: the
page background, a white card with the navy band and the text wordmark, navy
headings, a coral button with navy text.

Pure and stdlib only: no request, no DB, no import of another oncofiles
module (``public_links`` and the capability-link routes use it). The fonts
are our own files under ``/fonts/``; a page that uses this shell adds
``font-src 'self'`` to its own policy (``FONT_SRC``), nothing else. Without
it the text falls back to Arial and the page still reads.

No script, no image, no link: a page adds its own links in ``inner``.
"""

from __future__ import annotations

import html
import re
from pathlib import Path

# the tokens of ``mail_kit`` and of ``site.css`` (same names and values; a
# test compares them with ``mail_kit``)
NAVY = "#000059"
CORAL = "#ff4646"
SLATE = "#475569"
MUTED = "#5b6b82"
RULE = "#e2e8f0"
PAGE = "#f8fafc"
WHITE = "#ffffff"
FONT_DISPLAY = "Outfit,'DM Sans',Arial,Helvetica,sans-serif"
FONT_TEXT = "'DM Sans',Arial,Helvetica,sans-serif"
FONT_MONO = "Menlo,Consolas,'Courier New',monospace"

# what a page's Content-Security-Policy needs for the fonts, and only that
FONT_SRC = "font-src 'self'"

# the wordmark of each brand name (lower case, the coral dot is added)
WORDMARK = {"Zdravomat": "zdravomat", "Oncofiles": "oncofiles"}
BRAND = {"sk": "Zdravomat", "en": "Oncofiles"}

_FONT_FACE = re.compile(r"@font-face\s*\{[^}]*\}")
# (family, weight as declared) of the faces these pages use: the display
# face in bold for the wordmark and headings, the text face for the rest
_USED_FACES = (("'Outfit'", "700"), ("'DM Sans'", "400 800"))


def _font_faces() -> str:
    """The ``@font-face`` rules of the faces above, taken from the site's
    ``fonts/fonts.css`` so the file names never drift apart."""
    css = (Path(__file__).parent / "fonts" / "fonts.css").read_text(encoding="utf-8")
    out = []
    for block in _FONT_FACE.findall(css):
        if "font-style: normal" not in block:
            continue
        for family, weight in _USED_FACES:
            if f"font-family: {family};" in block and f"font-weight: {weight};" in block:
                out.append(re.sub(r"\s+", " ", block))
    return "".join(out)


FONT_FACES = _font_faces()

STYLE = (
    FONT_FACES + f"body{{margin:0;padding:24px 12px;background:{PAGE};color:{SLATE};"
    f"font:16px/1.6 {FONT_TEXT}}}"
    f".bp-card{{max-width:34rem;margin:0 auto;background:{WHITE};border:1px solid {RULE};"
    "border-radius:12px;overflow:hidden}"
    f".bp-head{{background:{NAVY};padding:22px 28px}}"
    f".bp-logo{{font:700 28px/1 {FONT_DISPLAY};letter-spacing:-.5px;color:{WHITE}}}"
    f".bp-logo span{{color:{CORAL}}}"
    ".bp-body{padding:28px 28px 12px}"
    f"h1{{font:700 1.45rem/1.25 {FONT_DISPLAY};color:{NAVY};margin:0 0 .75rem}}"
    "p{margin:0 0 1rem}"
    f"a{{color:{NAVY}}}"
    f"button{{font:700 1rem/1.2 {FONT_TEXT};padding:.85rem 1.5rem;border:0;border-radius:8px;"
    f"background:{CORAL};color:{NAVY};cursor:pointer}}"
    f"button:focus-visible,a:focus-visible{{outline:3px solid {NAVY};outline-offset:2px}}"
    f"code,.sender{{font-family:{FONT_MONO};font-size:.95em;color:{NAVY};"
    "overflow-wrap:anywhere;word-break:break-all}"
    f".warn{{border:1px solid {NAVY};border-radius:8px;padding:.6rem .75rem;color:{NAVY}}}"
    "@media (max-width:480px){body{padding:12px 8px}.bp-head{padding:18px 20px}"
    ".bp-body{padding:22px 20px 8px}}"
)


def wordmark(brand: str) -> str:
    """The text wordmark of ``brand`` ("Zdravomat" | "Oncofiles"): lower case
    with the coral dot, as in the mails and on the site."""
    name = WORDMARK.get(brand, WORDMARK["Oncofiles"])
    return f'<span class="bp-logo">{name}<span>.</span></span>'


def header(brand: str) -> str:
    return f'<div class="bp-head">{wordmark(brand)}</div>'


def page(
    lang: str,
    title: str,
    inner: str,
    *,
    brand: str | None = None,
    head: str = "",
    css: str = "",
    robots: str = "noindex, nofollow",
) -> str:
    """A whole page: ``inner`` (trusted HTML built by the caller) inside the
    card under the wordmark. ``title`` is escaped here; ``head`` (further
    ``<meta>`` tags) and ``css`` (rules after the shared ones) are the
    caller's own literals."""
    lang = "sk" if lang == "sk" else "en"
    brand = brand if brand in WORDMARK else BRAND[lang]
    return (
        f'<!doctype html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta name="robots" content="{robots}">'
        # light only, like the mails and the dashboard
        '<meta name="color-scheme" content="light">'
        f"{head}<title>{html.escape(title)}</title><style>{STYLE}{css}</style></head>"
        f'<body><main class="bp-card">{header(brand)}'
        f'<div class="bp-body">{inner}</div></main></body></html>'
    )
