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
    light = _block(".art-mock, .phone-screen")
    for name in ("--ink", "--ink-2", "--ink-3"):
        assert _var(light, name)
    # the jigsaw diagram on /ask is gone (#1645, U-089): no puzzle tokens remain
    assert ".pz-" not in CSS and ".puzzle" not in CSS


NON_TEXT_MIN = 3.0  # WCAG 1.4.11 non-text contrast
# art-mock, chat answer, phone screen, user bubble
MOCK_BACKGROUNDS = (
    "#f8fafc",
    "#ffffff",
    "#f6f3ea",
    "#ebe5d6",
)
BAND_RULE = "var(--rule-2), inset"


def test_focus_ring_is_visible_on_fixed_light_surfaces():
    """U-151: dark mode sets a turquoise ring; links inside the light mocks get
    the navy ring of the light surface (non-text contrast at least 3:1)."""
    light = _block(".art-mock, .phone-screen")
    ring = _var(light, "--focus")
    for bg in MOCK_BACKGROUNDS:
        assert ratio(ring, bg) >= NON_TEXT_MIN, bg


def test_mock_surfaces_pass_aa_with_generic_paragraph_colour():
    light = _block(".art-mock, .phone-screen")
    ink2 = _var(light, "--ink-2")
    for bg in MOCK_BACKGROUNDS:
        assert ratio(ink2, bg) >= 4.5, bg


def test_coming_soon_is_neutral_and_dark_navy_bands_keep_their_edges():
    """U-128: "coming soon" never borrows the orange of "unverified"; U-130: in
    dark mode a navy band gets a rule so its edges stay visible."""
    assert ".soon-line .soon { color: var(--ink-3); }" in CSS
    assert CSS.count(BAND_RULE) >= 2


def test_sheet_line_numbers_pass_aa_on_the_highlight():
    colour = re.search(r"\.sheet \.no \{ color: (#[0-9a-fA-F]{6})", CSS).group(1)
    assert ratio(colour, "#ffd0a8") >= 4.5
    assert ".cw .dev-note .cw-note { color: inherit; }" in CSS
