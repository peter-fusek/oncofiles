"""The topic pages /oncology + /onkologia and /eu + /slovensko (#1645, B1).

Rebuilt in the shared shell from what production does. The lock on what they
may claim is ``tests/test_site_truth.py`` (they are shell pages like the rest);
this file keeps the invented and unprovable claims of the old pages out.
"""

from __future__ import annotations

import pytest

from oncofiles import site_pages
from oncofiles.site_lang import PAGE_BY_KEY
from tests import site_source
from tests.test_redirect_location import production_http_app
from tests.test_site_lang import EN_URL, SK_URL, get, on  # noqa: F401

TOPICS = ("oncology", "eu")


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


@pytest.mark.parametrize("key", TOPICS)
def test_no_competitor_or_unprovable_claim_in_either_language(key):
    text = site_source.page(key)
    for word in (
        "ChatGPT Health",
        "HealthEx",
        "Gemini",
        "Switzerland",
        "Švajčiarsk",
        "Why this matters",
        "Prečo teraz",
        "OnkoAsist",
        "peter.fusek@",
        "already holds",
        "v ktorom už správy máte",
        "priečinka Inbox",
        "the Inbox",
        "eyebrow",
        "<table",
    ):
        assert word not in text, (key, word)


@pytest.mark.parametrize("key", TOPICS)
def test_approved_sentences_are_there_word_for_word(key):
    text = site_source.page(key)
    for sentence in (
        "You ask in the chat on the web, no other AI app needed, or in Claude once you connect it."
        " ChatGPT is coming soon. Every answer shows its source.",
        "Pýtate sa v chate na webe, bez ďalšej AI aplikácie, alebo v Claude, keď ho pripojíte."
        " ChatGPT pripravujeme. Pri každej odpovedi uvidíte zdroj.",
        "you can use your own folder only if it has no subfolders. Oncofiles does not replace"
        " your doctor, does not diagnose and does not propose treatment.",
        "vlastný priečinok môžete použiť, len ak v ňom nie sú podpriečinky. Zdravomat nenahrádza"
        " lekára, nestanovuje diagnózy a nenavrhuje liečbu.",
    ):
        assert sentence in text, (key, sentence)
    assert "00-inbox" in text


async def test_each_host_serves_its_language_and_redirects_the_other(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    for key in TOPICS:
        page = PAGE_BY_KEY[key]
        for host, path, lang, base in (
            ("oncofiles.com", page.en, "en", EN_URL),
            ("zdravomat.sk", page.sk, "sk", SK_URL),
        ):
            r = await get(app, host, path)
            assert r.status_code == 200 and f'<html lang="{lang}"' in r.text
            assert f'<link rel="canonical" href="{base}{path}">' in r.text
            heading = dict(zip(("sk", "en"), site_pages.SHELL_PAGES[key].h1, strict=True))[lang]
            assert f">{heading}</h" in r.text
        r = await get(app, "zdravomat.sk", page.en)
        assert (r.status_code, r.headers["location"]) == (301, EN_URL + page.en)
        r = await get(app, "oncofiles.com", page.route_sk or page.sk)
        assert (r.status_code, r.headers["location"]) == (301, SK_URL + page.sk)
