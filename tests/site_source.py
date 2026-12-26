"""The public site as a browser gets it, for the landing locks (landing-v2).

The single landing was split into the home page and seven subpages of one
shared shell (``site_pages``). Includes, link macros, the release strip and
the JSON-LD are resolved; ``/site.css`` and ``/site.js`` are inlined in place
of their ``<link>`` / ``<script src>`` so a lock that reads styles or scripts
keeps working on the text that actually ships.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
CSS = (SRC / "site.css").read_text(encoding="utf-8")
JS = (SRC / "site.js").read_text(encoding="utf-8")


def _inline_assets(html: str) -> str:
    html = re.sub(
        r'<link rel="stylesheet" href="/site\.css\?v=[^"]*">',
        lambda _m: f"<style>{CSS}</style>",
        html,
    )
    return re.sub(
        r'<script src="/site\.js\?v=[^"]*" defer></script>',
        lambda _m: f"<script>{JS}</script>",
        html,
    )


@lru_cache(maxsize=1)
def landing() -> str:
    """The home page (includes resolved, assets inlined)."""
    from oncofiles import site_pages

    raw = (SRC / "landing.html").read_text(encoding="utf-8")
    return _inline_assets(site_pages.render_landing(raw, "test"))


@lru_cache(maxsize=16)
def page(key: str) -> str:
    """One subpage of the shared shell (assets inlined)."""
    from oncofiles import site_pages

    return _inline_assets(site_pages.render(key))


def subpages() -> dict[str, str]:
    from oncofiles import site_pages

    return {key: page(key) for key in site_pages.SHELL_PAGES}


@lru_cache(maxsize=1)
def everything() -> str:
    """Home + every subpage, one text (for "is it still on the site" locks)."""
    return landing() + "\n".join(subpages().values())


def main_of(html: str) -> str:
    """What a page of the shared shell says itself: its ``<main>`` (band and
    body), without the shared header, footer and dialogs."""
    return html[html.index('<main id="main">') : html.index("</main>")]
