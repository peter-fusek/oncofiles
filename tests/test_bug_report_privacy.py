""" "Report a problem" shows the support address; no free text goes to GitHub (#621, #1686)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from oncofiles import config, server

SRC = Path(server.__file__).parent
SK = "Napíšte nám e-mail. Neposielajte v ňom, prosím, zdravotné údaje ani dokumenty."
EN = "Send us an e-mail. Please do not include health data or documents."


def _read(name: str) -> str:
    return (SRC / name).read_text(encoding="utf-8")


def _overlay(name: str) -> str:
    html = _read(name)
    start = html.index('id="bug-overlay"')
    return html[start : start + 2500]


@pytest.mark.parametrize("name", ["dashboard.html", "site/_chrome.html"])
def test_both_dialogs_show_the_sentence_and_the_support_address(name):
    part = _overlay(name)
    assert f'data-sk="{SK}"' in part and f'data-en="{EN}"' in part
    link = re.search(r'<a [^>]*id="bug-mail"[^>]*>|<a id="bug-mail"[^>]*>', part).group(0)
    assert "mailto:podpora@zdravomat.sk" in link and "mailto:support@oncofiles.com" in link
    assert "?" not in link  # nothing is prefilled
    assert "bug-desc" not in part and "<textarea" not in part  # no free text field


def test_no_page_or_route_sends_text_to_github():
    for path in [*SRC.rglob("*.py"), *SRC.rglob("*.js"), *SRC.rglob("*.html")]:
        text = path.read_text(encoding="utf-8")
        for gone in ("/issues/new", "api.github.com", "/api/bug-report"):
            assert gone not in text, f"{path.name}: {gone}"
    assert not hasattr(server, "api_bug_report")
    assert not hasattr(config, "GITHUB_TOKEN")
