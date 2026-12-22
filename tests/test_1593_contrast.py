"""Contrast locks for the split site (#1593).

A headless Chrome audit (WCAG ratio of every visible text node against its
effective background, SK and EN, desktop and phone, light and dark scheme)
found text that generic rules (``.sub-sec p``, ``h3``) recoloured on surfaces
whose colour is fixed. Fixed surfaces now carry their own text tokens; these
static checks keep the ratios of the rules that were changed at AA.
"""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

CSS = (Path(__file__).resolve().parents[1] / "src" / "oncofiles" / "site.css").read_text()


# WCAG 2.x relative luminance: sRGB channel threshold, slope and offset.
_THRESHOLD, _SLOPE, _OFFSET, _SCALE, _GAMMA = 0.03928, 12.92, 0.055, 1.055, 2.4


def _linear(v: float) -> float:
    return v / _SLOPE if v <= _THRESHOLD else ((v + _OFFSET) / _SCALE) ** _GAMMA


def _lum(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    channels = [int(pair, 16) / 255 for pair in textwrap.wrap(h, 2)]
    out = [_linear(v) for v in channels]
    return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]


def ratio(a: str, b: str) -> float:
    x, y = _lum(a), _lum(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


def _block(selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert m, selector
    return m.group(1)


def _var(block: str, name: str) -> str:
    m = re.search(rf"{re.escape(name)}:\s*(#[0-9a-fA-F]{{3,6}})", block)
    assert m, name
    return m.group(1)


def test_fixed_surfaces_carry_their_own_text_tokens():
    light = _block(".art-mock, .phone-screen, .pz-chat, .pz-docs, .pz-std")
    core = [b for b in re.findall(r"\.pz-core\s*\{([^}]*)\}", CSS) if "--ink-2" in b]
    assert len(core) == 1  # the token block, apart from the layout rule
    for name in ("--ink", "--ink-2", "--ink-3"):
        assert _var(light, name)
        assert _var(core[0], name)


def test_puzzle_text_passes_aa_on_every_piece():
    light = _block(".art-mock, .phone-screen, .pz-chat, .pz-docs, .pz-std")
    core = [b for b in re.findall(r"\.pz-core\s*\{([^}]*)\}", CSS) if "--ink-2" in b]
    assert len(core) == 1
    for piece in (".pz-chat", ".pz-docs", ".pz-std"):
        bg = _var(_block(piece), "--pz-bg")
        for name in ("--ink", "--ink-2", "--ink-3"):
            assert ratio(_var(light, name), bg) >= 4.5, (piece, name)
    for name in ("--ink", "--ink-2", "--ink-3"):
        assert ratio(_var(core[0], name), "#000059") >= 4.5, name
    # The rules use the tokens, never a fixed colour that ignores the scope.
    assert ".pz h3, .pz h4 { color: var(--ink); }" in CSS
    assert ".pz p {" in CSS and "color: var(--ink-2)" in _block(".pz p")


def test_mock_surfaces_pass_aa_with_generic_paragraph_colour():
    light = _block(".art-mock, .phone-screen, .pz-chat, .pz-docs, .pz-std")
    ink2 = _var(light, "--ink-2")
    # art-mock, chat answer, phone screen, user bubble
    backgrounds = (
        "#f8fafc",
        "#ffffff",
        "#f6f3ea",
        "#ebe5d6",
    )
    for bg in backgrounds:
        assert ratio(ink2, bg) >= 4.5, bg


def test_sheet_line_numbers_pass_aa_on_the_highlight():
    colour = re.search(r"\.sheet \.no \{ color: (#[0-9a-fA-F]{6})", CSS).group(1)
    assert ratio(colour, "#ffd0a8") >= 4.5
    assert ".cw .dev-note .cw-note { color: inherit; }" in CSS
