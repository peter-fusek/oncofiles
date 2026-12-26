"""The public site's stylesheet keeps to its tokens and holds no dead rules (#1645).

``site.css`` names its type steps, spacing steps and corner radii in ``:root``.
Literals from before the tokens are counted here, and the count may only fall:
a new rule uses the tokens (U-065, U-137). A class that no page uses is a
leftover of a removed pattern and invites its reuse (U-138).
"""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).parents[1] / "src" / "oncofiles"
CSS = re.sub(r"/\*.*?\*/", "", (SRC / "site.css").read_text(encoding="utf-8"), flags=re.S)
ROOT, REST = CSS[: CSS.index("}")], CSS[CSS.index("}") :]


def test_the_tokens_exist():
    for name in ("meta", "body", "base", "title", "h2", "h1"):
        assert f"--fs-{name}:" in ROOT, name
    for n in range(1, 8):
        assert f"--sp-{n}:" in ROOT
    for name in ("s", "m", "l", "pill"):
        assert f"--r-{name}:" in ROOT


# May only shrink. Mocks (the drawn phone, sheet and chat) keep their own sizes.
MAX_FONT_SIZE_LITERALS = 16
MAX_RADIUS_LITERALS = 22


def test_no_new_literal_type_size_or_radius():
    sizes = re.findall(r"(?:font-size:\s*|font:[^;{}]*?\s)([\d.]+r?em)", REST)
    radii = [
        r for r in re.findall(r"border-radius:\s*([^;}]+)", REST) if re.search(r"[1-9]\d*px", r)
    ]
    assert len(sizes) <= MAX_FONT_SIZE_LITERALS, len(sizes)
    assert len(radii) <= MAX_RADIUS_LITERALS, len(radii)


def test_every_class_of_the_stylesheet_is_used_by_a_page():
    sources = [SRC / "landing.html", SRC / "site.js", SRC / "consent.js"]
    sources += (SRC / "site").rglob("*.html")
    # the page renderers; demo.html has its own sheet (demo.css)
    sources += SRC.glob("*.py")
    text = "\n".join(p.read_text(encoding="utf-8") for p in sources)
    words = set(re.findall(r"[A-Za-z][\w-]*", text))
    selectors = " ".join(re.findall(r"([^{}]+)\{", CSS))
    classes = set(re.findall(r"\.([A-Za-z][\w-]*)", selectors))
    assert not sorted(classes - words)
