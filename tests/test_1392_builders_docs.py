"""#1392: the builder docs page pair /docs/builders (EN) + /dokumentacia/pre-tvorcov (SK).

Locks: both routes serve with the Slovak site off and on (each on its own
host, the other host redirects), the hreflang pair, the Markdown copies, the
dated header, only what is live (no price, no keys for apps, no demo MCP),
the HUMAN_ONLY list and the tool count rendered from the code, CSP-safe
markup, listed in llms.txt and llms-sk.txt, not in the landing navigation.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from oncofiles import builders_docs
from oncofiles.human_only import live_actions
from oncofiles.mcp_reference import user_tool_count
from oncofiles.site_lang import EN, PAGE_BY_KEY, SK
from oncofiles.tool_surface import USER_TOOLS
from tests.test_redirect_location import production_http_app
from tests.test_site_lang import EN_URL, SK_URL, _links, get, off, on  # noqa: F401

SRC = Path(builders_docs.__file__).parent


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")


def test_page_pair_is_in_the_table():
    page = PAGE_BY_KEY["builders_docs"]
    assert (page.en, page.sk) == (builders_docs.EN_PATH, builders_docs.SK_PATH)
    assert (page.en, page.sk) == ("/docs/builders", "/dokumentacia/pre-tvorcov")
    assert page.render and page.priority


async def test_both_routes_serve_while_the_feature_is_off(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "oncofiles.com", "/dokumentacia/pre-tvorcov")
    en = await get(app, "oncofiles.com", "/docs/builders")
    assert sk.status_code == en.status_code == 200
    assert '<html lang="sk"' in sk.text and '<html lang="en"' in en.text
    assert 'hreflang="en" href="https://oncofiles.com/docs/builders"' in sk.text
    assert 'hreflang="sk" href="https://oncofiles.com/dokumentacia/pre-tvorcov"' in en.text
    smap = (await get(app, "oncofiles.com", "/sitemap.xml")).text
    assert "<loc>https://oncofiles.com/docs/builders</loc>" in smap
    assert "<loc>https://oncofiles.com/dokumentacia/pre-tvorcov</loc>" in smap


async def test_markdown_copies_are_served(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    for lang, path in builders_docs.MD_ROUTES.items():
        r = await get(app, "oncofiles.com", path)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/markdown")
        assert r.text == builders_docs.markdown(lang)


async def test_each_host_serves_its_page_and_redirects_the_other(monkeypatch, on):  # noqa: F811
    app = production_http_app(monkeypatch)
    sk = await get(app, "zdravomat.sk", "/dokumentacia/pre-tvorcov")
    en = await get(app, "oncofiles.com", "/docs/builders")
    assert sk.status_code == en.status_code == 200
    r = await get(app, "oncofiles.com", "/dokumentacia/pre-tvorcov")
    assert (r.status_code, r.headers["location"]) == (301, SK_URL + "/dokumentacia/pre-tvorcov")
    r = await get(app, "zdravomat.sk", "/docs/builders")
    assert (r.status_code, r.headers["location"]) == (301, EN_URL + "/docs/builders")
    for html in (sk.text, en.text):
        alts = {a["hreflang"]: a["href"] for a in _links(html, "alternate") if "hreflang" in a}
        assert alts == {
            "sk": SK_URL + "/dokumentacia/pre-tvorcov",
            "en": EN_URL + "/docs/builders",
            "x-default": EN_URL + "/docs/builders",
        }
    assert 'data-en="oncofiles">zdravomat</span>' in sk.text
    # the Markdown copy is served unchanged on the Slovak host too
    md = await get(app, "zdravomat.sk", builders_docs.MD_ROUTES["sk"])
    assert md.status_code == 200 and md.text == builders_docs.markdown(SK)


@pytest.mark.parametrize("lang", [SK, EN])
def test_page_is_dated_and_describes_only_what_is_live(lang):
    md = builders_docs.markdown(lang)
    stamp = "Aktualizované" if lang == SK else "Updated"
    assert f"{stamp} {builders_docs.UPDATED}" in md
    assert builders_docs.UPDATED == "2026-12-19"
    assert builders_docs.GLAMA_URL in md  # the directory listing's backlink
    low = md.lower()
    for word in ("€", "eur ", "price", "cena", "demo.oncofiles", "api key", "api kľúč",
                 "ofk_", "pricing", "subscription", "predplatné"):  # fmt: skip
        assert word not in low, word
    # the two MCP addresses, sign-in options and the read contract
    for part in (
        "https://oncofiles.com/mcp",
        "https://zdravomat.sk/mcp",
        "oauth",
        "claude mcp add --transport http",
        "authorization: bearer",
        "`id`",
        "version_id",
        "source_ref",
        "drive_url",
        "dashboard_url",
        "dashboard_feed",
        "next_cursor",
        "tools/list",
    ):
        assert part in low, part
    if lang == SK:
        assert "kedy zdravomat nie je správna voľba" in low
        assert "nie je zdravotnícka pomôcka" in low
        assert "záznamami iných ľudí" in low
    else:
        assert "when oncofiles is not the right choice" in low
        assert "not a medical device" in low
        assert "other people's records" in low


@pytest.mark.parametrize("lang", [SK, EN])
def test_generated_parts_follow_the_code(lang):
    from oncofiles.patient_middleware import _TOOL_RATE_LIMIT
    from oncofiles.tools.clinical_facts import FEED_DEFAULT_LIMIT, FEED_MAX_LIMIT

    md = builders_docs.markdown(lang)
    # #1591: the count a caller sees before sign-in
    assert f" {user_tool_count()} " in md and f" {len(USER_TOOLS)} " not in md
    for action in live_actions():
        assert f"| {getattr(action, lang)} |" in md
    assert "cell" not in md.lower().replace("excel", "")
    for n in (_TOOL_RATE_LIMIT, FEED_DEFAULT_LIMIT, FEED_MAX_LIMIT):
        assert str(n) in md
    assert "docs/mcp-reference.md" in md


@pytest.mark.parametrize("lang", [SK, EN])
def test_markup_is_csp_safe_and_escaped(lang):
    body = builders_docs.page_html(lang)
    assert not re.search(r"\son[a-z]+\s*=", body)
    assert "<script" not in body and "<style" not in body
    assert "<token>" not in body and "&lt;token&gt;" in body
    assert body.count("<h1>") == 1 and "<table>" in body
    assert '<p class="updated">' in body
    hosts = set(re.findall(r'href="https?://([^/"]+)', body))
    # plain links only (no resource is loaded, so no CSP change); glama.ai = the
    # connector directory listing the awesome-remote-mcp-servers list requires
    assert hosts <= {"github.com", "oncofiles.com", "glama.ai"}, hosts


def test_converter_escapes_and_renders_the_subset():
    html = builders_docs.to_html(
        "# T <x>\n\n- a `<b>` **c**\n- [d](https://example.test/?q=1&r=2)\n\n"
        "| h | i |\n| --- | --- |\n| 1 | 2 |\n\nplain & text"
    )
    assert "<h1>T &lt;x&gt;</h1>" in html
    assert "<li>a <code>&lt;b&gt;</code> <strong>c</strong></li>" in html
    assert '<a href="https://example.test/?q=1&amp;r=2">d</a>' in html
    assert "<th>h</th>" in html and "<td>2</td>" in html
    assert "<p>plain &amp; text</p>" in html


async def test_llms_txt_lists_the_page_and_counts_user_tools(monkeypatch, off):  # noqa: F811
    app = production_http_app(monkeypatch)
    en = (await get(app, "oncofiles.com", "/llms.txt")).text
    sk = (await get(app, "oncofiles.com", "/llms-sk.txt")).text
    assert "https://oncofiles.com/docs/builders" in en
    assert "https://oncofiles.com/docs/builders.md" in en
    assert "https://zdravomat.sk/dokumentacia/pre-tvorcov" in sk
    assert "docs/mcp-reference.md" in en and "docs/mcp-reference.md" in sk
    assert f"It provides {user_tool_count()} tools" in en
    assert f"poskytuje {user_tool_count()}\n" in sk


def test_not_in_the_landing_navigation():
    landing = (SRC / "landing.html").read_text(encoding="utf-8")
    assert "/docs/builders" not in landing
    assert "/dokumentacia/pre-tvorcov" not in landing
