"""The EZK guide page pair (#1248, item 1): /navody/ezk (SK) + /guides/ezk (EN).

Locks: both routes serve with the feature off and on (each on its own host,
the other host redirects), the hreflang pair, honest wording (no integration
or interoperability claim, #722), no inline handlers, no external script or
style host, invented examples only, and the links from the landing FAQ and the
dashboard's First steps card.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from oncofiles import ezk_guide, site_lang
from oncofiles.site_lang import EN, PAGE_BY_KEY, SK
from tests.test_redirect_location import production_http_app
from tests.test_site_lang import EN_URL, SK_URL, _links, get, off, on  # noqa: F401

SRC = Path(ezk_guide.__file__).parent


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


def test_page_pair_is_in_the_table():
    page = PAGE_BY_KEY["ezk_guide"]
    assert (
        (page.en, page.sk)
        == (ezk_guide.EN_PATH, ezk_guide.SK_PATH)
        == (
            "/guides/ezk",
            "/navody/ezk",
        )
    )
    assert page.render and page.priority


async def test_both_routes_serve_while_the_feature_is_off(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "oncofiles.com", "/navody/ezk")
    en = await get(app, "oncofiles.com", "/guides/ezk")
    assert sk.status_code == en.status_code == 200
    assert '<html lang="sk"' in sk.text and '<html lang="en"' in en.text
    assert 'hreflang="en" href="https://oncofiles.com/guides/ezk"' in sk.text
    assert 'hreflang="sk" href="https://oncofiles.com/navody/ezk"' in en.text
    smap = (await get(app, "oncofiles.com", "/sitemap.xml")).text
    assert "<loc>https://oncofiles.com/navody/ezk</loc>" in smap
    assert "<loc>https://oncofiles.com/guides/ezk</loc>" in smap


async def test_each_host_serves_its_page_and_redirects_the_other(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "zdravomat.sk", "/navody/ezk")
    en = await get(app, "oncofiles.com", "/guides/ezk")
    assert sk.status_code == en.status_code == 200
    r = await get(app, "oncofiles.com", "/navody/ezk")
    assert (r.status_code, r.headers["location"]) == (301, SK_URL + "/navody/ezk")
    r = await get(app, "zdravomat.sk", "/guides/ezk")
    assert (r.status_code, r.headers["location"]) == (301, EN_URL + "/guides/ezk")
    for html in (sk.text, en.text):
        alts = {a["hreflang"]: a["href"] for a in _links(html, "alternate") if "hreflang" in a}
        assert alts == {
            "sk": SK_URL + "/navody/ezk",
            "en": EN_URL + "/guides/ezk",
            "x-default": EN_URL + "/guides/ezk",
        }
    assert [c["href"] for c in _links(sk.text, "canonical")] == [SK_URL + "/navody/ezk"]
    # the Slovak page names its own brand; the dashboard link goes to the English host
    assert 'data-en="oncofiles">zdravomat</span>' in sk.text
    assert f'href="{EN_URL}/dashboard?lang=sk"' in sk.text
    smap = (await get(app, "zdravomat.sk", "/sitemap.xml")).text
    assert f"<loc>{SK_URL}/navody/ezk</loc>" in smap


@pytest.mark.parametrize("lang", [SK, EN])
def test_wording_is_honest_and_practical(lang):
    text = (ezk_guide.BODY[lang] + ezk_guide.TITLE[lang] + ezk_guide.DESCRIPTION[lang]).lower()
    # never an integration or interoperability claim (#722)
    for word in ("interoperab", "integr", "synchron", "automaticky sťah", "imports from ezk"):
        assert word not in text, word
    # the manual path: npz.sk, print to PDF, the three ways to hand it over
    assert "npz.sk" in text and "pdf" in text
    if lang == SK:
        for part in (
            "uložiť ako pdf",
            "google drive",
            "nahrať súbory",
            "e-mail",
            "nie je napojený",
        ):
            assert part in text, part
        assert "viete moje údaje z ezk stiahnuť automaticky?" in text
    else:
        for part in ("save as pdf", "google drive", "upload files", "e-mail", "not connected"):
            assert part in text, part
        assert "can you pull my data from ezk automatically?" in text
    # the comparison table and the five kinds of records
    assert '<table class="compare">' in ezk_guide.BODY[lang]
    assert ezk_guide.BODY[lang].count("<li><strong>") == 5


@pytest.mark.parametrize("lang", [SK, EN])
def test_examples_are_invented_and_markup_is_csp_safe(lang):
    body = ezk_guide.BODY[lang]
    for year in re.findall(r"\b(20\d\d)\b", body):
        assert int(year) >= 2027, year
    for addr in re.findall(r"[\w.+-]+@[\w.-]+", body):
        assert addr.endswith(".test"), addr
    assert not re.search(r"\son[a-z]+\s*=", body)
    assert "<script" not in body and "<style" not in body
    external = re.findall(r'(?:src|href)="(https?://[^"]+)"', body)
    assert external == ["https://www.npz.sk/"]


def test_landing_faq_links_the_guide_in_both_languages():
    landing = (SRC / "landing.html").read_text(encoding="utf-8")
    assert '<a href="/navody/ezk" data-sk-href="/navody/ezk" data-en-href="/guides/ezk"' in landing
    assert "Can you pull my data from EZK (npz.sk)?" in landing
    assert "https://oncofiles.com/guides/ezk" in landing
    sk_ld = (SRC / site_lang.LANDING_JSONLD_SK).read_text(encoding="utf-8")
    assert "https://zdravomat.sk/navody/ezk" in sk_ld


def test_first_steps_card_links_the_guide():
    js = (SRC / "dashboard.js").read_text(encoding="utf-8")
    block = js[js.index("#1248: records from the national EZK") :][:900]
    assert "'data-sk-href', '/navody/ezk'" in block
    assert "'data-en-href', '/guides/ezk'" in block
    assert "step.code === 'documents_in'" in js[js.index("#1248") - 200 : js.index("#1248")]
