"""#910: small wizard / landing UX defects stay fixed (static checks of the shipped assets)."""

from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"


def test_every_dashboard_placeholder_has_both_languages():
    html = (SRC / "dashboard.html").read_text(encoding="utf-8")
    missing = []
    for tag in re.findall(r"<(?:input|textarea)\b[^>]*>", html):
        ph = re.search(r'\splaceholder="([^"]*)"', tag)
        if not ph or ph.group(1).startswith("https://"):
            continue  # a URL example is the same in both languages
        if "data-sk-placeholder=" not in tag or "data-en-placeholder=" not in tag:
            missing.append(tag[:80])
    assert not missing, missing


def test_wizard_step_change_scrolls_the_panel_to_the_top():
    js = (SRC / "dashboard.js").read_text(encoding="utf-8")
    _, _, rest = js.partition("function wizardGoToStep(step) {")
    body, _, _ = rest.partition("\n    }\n")
    assert "wizardScrollTop();" in body
    assert "panel.scrollTop = 0" in js


def test_header_is_one_row_with_wordmark_patient_assistant_and_menu():
    """#1645 U-001: four things fit one row at every width, so nothing runs into
    the account block; the phone keeps the assistant button in the menu."""
    html = (SRC / "dashboard.html").read_text(encoding="utf-8")
    header = html[html.index('<header class="tone-navy">') : html.index("</header>")]
    outside = header[: header.index('id="account-menu"')]
    assert outside.count("<button") == 2 and outside.count("<select") == 1
    css = (SRC / "dashboard.css").read_text(encoding="utf-8")
    phone = css[css.index("/* #1645 WP7: one header row") :]
    phone = phone[phone.index("@media (max-width: 768px)") :][:200]
    assert ".header-top .connect-btn { display: none; }" in phone
    assert ".menu-item.menu-phone-only { display: flex; }" in phone


def test_landing_decorative_bands_cannot_be_scrolled_sideways():
    html = (SRC / "site.css").read_text(encoding="utf-8")  # landing-v2: one stylesheet
    for selector in (".join-band", ".hero", "#photos", ".page-band", ".closing"):
        rule = re.search(re.escape(selector) + r" \{[^}]*\}", html).group(0)
        assert "overflow: clip" in rule, selector
