"""Zdravomat: the Slovak site on its own domain (site_lang.py, maintainer
decision 2026-12-03).

Locks: feature off = the app answers byte for byte as without the mechanism
(every host); the one page table resolves in both directions; the host
matrix, www, dashboard and exempt paths; canonical / hreflang / robots /
sitemap per host; the server-side applyLang against the landing's semantics
(corpus test over every ``data-<l>`` element); no Slovak text in the static
English page and the reverse; the brand mark, the toggle links, JSON-LD and
the FAQPage per language.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from oncofiles import config, site_lang
from oncofiles.site_lang import EN, PAGE_BY_KEY, PAGES, SK, Action, render_page
from tests.test_redirect_location import production_http_app

SRC = Path(site_lang.__file__).parent
SK_URL = "https://zdravomat.sk"
EN_URL = "https://oncofiles.com"
HOSTS = ("oncofiles.com", "zdravomat.sk", "www.zdravomat.sk")
MAIN_PATHS = (
    "/",
    "/?lang=en",
    "/demo",
    "/demo/assistant",
    "/dashboard",
    "/privacy",
    "/terms",
    "/sk/privacy",
    "/sk/terms",
    "/onkologia",
    "/oncology",
    "/eu",
    "/sk",
    "/pouzitie/pohybovy-atlas",
    "/use-cases/movement-atlas",
    "/robots.txt",
    "/llms.txt",
    "/llms-sk.txt",
    "/ochrana-sukromia",
    "/site-lang.js",
    "/api/demo-data",
)


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    # /health is requested here: its #1012 memory failsafe must never send
    # SIGTERM to the test process (a long pytest run passes the ceiling)
    from oncofiles import memory_ceiling

    monkeypatch.setattr(memory_ceiling, "check", lambda *_a, **_k: "ok")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    yield


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", "")
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    yield


def client(app, host: str) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 40123))
    return httpx.AsyncClient(transport=transport, base_url=f"http://{host}")


async def get(app, host: str, path: str, method: str = "GET") -> httpx.Response:
    async with client(app, host) as c:
        return await c.request(method, path)


def _without_site_lang(app):
    app.user_middleware[:] = [
        m for m in app.user_middleware if m.cls is not site_lang.SiteLangMiddleware
    ]
    return app


# ── feature off: nothing changes ─────────────────────────────────────────────


async def test_off_responses_are_byte_identical_to_the_app_without_the_mechanism(monkeypatch, off):
    """The before/after snapshot: the same routes answered by the app without
    SiteLangMiddleware (= before this change) and with it while SK_SITE_URL is
    empty, for every main page on every host, GET and HEAD."""
    with_mw = production_http_app(monkeypatch)
    before = _without_site_lang(production_http_app(monkeypatch))
    assert any(m.cls is site_lang.SiteLangMiddleware for m in with_mw.user_middleware)
    for host in HOSTS:
        for path in MAIN_PATHS:
            for method in ("GET", "HEAD"):
                a = await get(before, host, path, method)
                b = await get(with_mw, host, path, method)
                assert (a.status_code, a.content) == (b.status_code, b.content), (host, path)
                assert a.headers.get("location") == b.headers.get("location")
                assert a.headers.get("content-type") == b.headers.get("content-type")


async def test_off_middleware_hands_on_the_very_same_scope(off):
    seen = []

    async def app(scope, receive, send):
        seen.append((scope, receive, send))

    scope = {"type": "http", "method": "GET", "path": "/sk/privacy", "headers": []}

    async def receive():
        return {}

    async def send(message):
        return None

    await site_lang.SiteLangMiddleware(app)(scope, receive, send)
    assert seen == [(scope, receive, send)]


@pytest.mark.parametrize("value", ["", "   ", "zdravomat.sk", "ftp://zdravomat.sk", "https://"])
def test_feature_is_off_without_a_usable_sk_site_url(monkeypatch, value):
    monkeypatch.setattr(config, "SK_SITE_URL", value)
    assert not site_lang.enabled()
    assert site_lang.sk_hostnames() == frozenset()
    assert site_lang.resolve("GET", "zdravomat.sk", "/sk/privacy") is site_lang.PASS
    assert site_lang.sk_terms_url() == "https://oncofiles.com/sk/terms"


def test_terms_url_follows_the_feature(on):
    assert site_lang.sk_terms_url() == "https://zdravomat.sk/podmienky"


def test_inbound_email_takes_the_sk_terms_url_from_site_lang():
    from oncofiles import inbound_email

    src = Path(inbound_email.__file__).read_text(encoding="utf-8")
    assert 'TERMS_URL_SK = site_lang.sk_terms_url(os.environ.get("SK_SITE_URL", ""))' in src
    assert site_lang.sk_terms_url(" https://zdravomat.sk/ ") == SK_URL + "/podmienky"
    assert site_lang.sk_terms_url("") == "https://oncofiles.com/sk/terms"


@pytest.mark.parametrize("feature", ["off", "on"])
@pytest.mark.parametrize("path", ["/", "/demo", "/health", "/api/demo-data"])
async def test_zdravomat_host_is_served(monkeypatch, request, feature, path):
    """Infra: nothing in the app rejects or rewrites an unknown Host
    (no TrustedHost / allowed-hosts list): Host zdravomat.sk gets 200."""
    request.getfixturevalue(feature)
    app = production_http_app(monkeypatch)
    r = await get(app, "zdravomat.sk", path)
    assert r.status_code == 200, r.text[:200]


# ── the one table ────────────────────────────────────────────────────────────


def test_table_paths_are_unique_and_slovak_slugs_are_slovak():
    en = [p.en for p in PAGES if p.en]
    sk = [p.sk for p in PAGES if p.sk]
    assert len(en) == len(set(en)) and len(sk) == len(set(sk))
    legacy = [old for p in PAGES for old in p.legacy]
    assert len(legacy) == len(set(legacy))
    # a Slovak slug never takes an English-only path (it would answer twice)
    for p in PAGES:
        if p.sk and p.sk != p.en:
            assert p.sk not in en, p.key
    assert PAGE_BY_KEY["privacy"].sk == "/ochrana-sukromia"
    assert PAGE_BY_KEY["terms"].sk == "/podmienky"
    assert PAGE_BY_KEY["movement_atlas_use_case"].sk == "/pouzitie/pohybovy-atlas"


def test_every_slovak_page_of_the_app_is_in_the_table():
    """Every Slovak route that existed before (topic, legal, use case, llms)
    is reachable on the Slovak site."""
    routes = {p.route_sk or p.sk for p in PAGES if p.sk}
    for old in ("/sk/privacy", "/sk/terms", "/onkologia", "/sk", "/pouzitie/pohybovy-atlas"):
        assert old in routes
    assert "/llms-sk.txt" in routes


async def test_every_pair_resolves_in_both_directions(monkeypatch, on):
    app = production_http_app(monkeypatch)
    for page in PAGES:
        if page.en:
            r = await get(app, "oncofiles.com", page.en)
            assert r.status_code == 200, page.key
        if page.sk:
            r = await get(app, "zdravomat.sk", page.sk)
            assert r.status_code == 200, page.key
        for old in page.legacy:
            r = await get(app, "oncofiles.com", old)
            assert r.status_code == 301 and r.headers["location"] == SK_URL + page.sk
            if old != page.sk:
                r = await get(app, "zdravomat.sk", old)
                assert r.status_code == 301 and r.headers["location"] == SK_URL + page.sk
        if page.en and page.en != page.sk:
            r = await get(app, "zdravomat.sk", page.en)
            assert r.status_code == 301 and r.headers["location"] == EN_URL + page.en
        if page.sk and page.sk != page.en:
            r = await get(app, "oncofiles.com", page.sk)
            assert r.status_code == 301 and r.headers["location"] == SK_URL + page.sk


async def test_redirects_keep_the_query(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await get(app, "oncofiles.com", "/sk/privacy?utm_source=x")
    assert r.headers["location"] == SK_URL + "/ochrana-sukromia?utm_source=x"
    r = await get(app, "zdravomat.sk", "/use-cases/movement-atlas?a=1")
    assert r.headers["location"] == EN_URL + "/use-cases/movement-atlas?a=1"


async def test_lang_parameter_on_a_shared_page_goes_to_that_site(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await get(app, "oncofiles.com", "/?lang=sk")
    assert (r.status_code, r.headers["location"]) == (301, SK_URL + "/?lang=sk")
    r = await get(app, "zdravomat.sk", "/demo?lang=en")
    assert (r.status_code, r.headers["location"]) == (301, EN_URL + "/demo?lang=en")
    assert (await get(app, "oncofiles.com", "/?lang=en")).status_code == 200
    assert (await get(app, "zdravomat.sk", "/?lang=sk")).status_code == 200


# ── hosts ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("host", "site"),
    [
        ("zdravomat.sk", SK),
        ("ZDRAVOMAT.SK", SK),
        ("zdravomat.sk:443", SK),
        ("zdravomat.sk.", SK),
        ("www.zdravomat.sk", SK),
        ("zdravomat.localhost:8766", SK),
        ("www.zdravomat.localhost", SK),
        ("oncofiles.com", EN),
        ("www.oncofiles.com", EN),
        ("localhost:8766", EN),
        ("127.0.0.1", EN),
        ("zdravomat.sk.evil.example", EN),
        ("evilzdravomat.sk", EN),
        ("", EN),
    ],
)
def test_host_matrix(on, host, site):
    assert site_lang.site_for_host(host) == site


async def test_www_redirects_to_the_apex_with_path_and_query(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await get(app, "www.zdravomat.sk", "/onkologia?x=1")
    assert (r.status_code, r.headers["location"]) == (301, SK_URL + "/onkologia?x=1")
    r = await get(app, "www.zdravomat.localhost:8766", "/demo")
    assert r.headers["location"] == "https://zdravomat.localhost:8766/demo"


@pytest.mark.parametrize(
    ("host", "location"),
    [
        ("www.zdravomat.localhost:8766", "https://zdravomat.localhost:8766/demo"),
        ("www.zdravomat.localhost:65535", "https://zdravomat.localhost:65535/demo"),
        ("www.zdravomat.localhost:0", "https://zdravomat.localhost/demo"),
        ("www.zdravomat.localhost:99999", "https://zdravomat.localhost/demo"),
        ("www.zdravomat.localhost:80x", "https://zdravomat.localhost/demo"),
        ("www.zdravomat.localhost:", "https://zdravomat.localhost/demo"),
        ("www.zdravomat.localhost:\u0661\u0662", "https://zdravomat.localhost/demo"),
    ],
)
def test_www_redirect_keeps_only_a_numeric_port(on, host, location):
    """#1618: only a plain port 1-65535 is carried into the apex redirect."""
    action = site_lang.resolve("GET", host, "/demo")
    assert (action.kind, action.location) == ("redirect", location)


async def test_dashboard_on_the_slovak_host_goes_to_the_english_host(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await get(app, "zdravomat.sk", "/dashboard")
    assert (r.status_code, r.headers["location"]) == (302, EN_URL + "/dashboard?lang=sk")
    # #1310: the sign-in step of an MCP OAuth flow stays on the Slovak host
    r = await get(app, "zdravomat.sk", "/dashboard?next=%2Fauthorize")
    assert r.status_code == 200 and '<html lang="sk">' in r.text
    # anything that is not a safe /authorize next still goes to the English host
    for bad in ("/demo", "https://evil.example/"):
        r = await get(app, "zdravomat.sk", "/dashboard?" + urlencode({"next": bad}))
        assert r.status_code == 302 and r.headers["location"].startswith(EN_URL + "/dashboard?")


async def test_dashboard_stays_on_the_english_host_and_honours_lang(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await get(app, "oncofiles.com", "/dashboard?lang=sk")
    assert r.status_code == 200
    assert '<html lang="sk">' in r.text
    assert 'data-sk="zdravomat" data-en="oncofiles">zdravomat</span>' in r.text
    assert "<title" in r.text and "Zdravomat Dashboard</title>" in r.text
    en = (await get(app, "oncofiles.com", "/dashboard")).text
    assert '<html lang="en">' in en and ">oncofiles</span>" in en
    # the bilingual app keeps its own SK/EN buttons
    assert 'data-action="setDashLang|sk"' in en and 'data-action="setDashLang|en"' in en


async def test_the_admin_page_follows_the_dashboard_on_both_hosts(monkeypatch, on):
    """#1645 (B11): /dashboard/admin is app, not site: 302 to the English host
    with the language, never served on the Slovak one (no sign-in step there)."""
    app = production_http_app(monkeypatch)
    for query in ("", "?next=%2Fauthorize"):
        r = await get(app, "zdravomat.sk", "/dashboard/admin" + query)
        assert r.status_code == 302
        assert r.headers["location"].startswith(EN_URL + "/dashboard/admin?")
        assert "lang=sk" in r.headers["location"]
    sk = (await get(app, "oncofiles.com", "/dashboard/admin?lang=sk")).text
    assert '<html lang="sk"' in sk and "Správa systému (len pre admina)" in sk
    assert site_lang.link_target("/dashboard/admin", "", SK) == (
        EN_URL + "/dashboard/admin?lang=sk"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/api/demo-data",
        "/api/public-config",
        "/oauth/authorize/drive",
        "/authorize",
        "/authorize/consent",
        "/inbound/brevo",
        "/.well-known/oauth-authorization-server",
        "/register",
        "/token",
        "/health",
    ],
)
@pytest.mark.parametrize("host", ["zdravomat.sk", "www.zdravomat.sk", "oncofiles.com"])
def test_api_mcp_oauth_and_inbound_are_never_touched(on, path, host):
    for method in ("GET", "HEAD", "POST"):
        assert site_lang.resolve(method, host, path).kind == "pass"


def test_only_get_and_head_are_routed(on):
    assert site_lang.resolve("POST", "zdravomat.sk", "/dashboard").kind == "pass"
    assert site_lang.resolve("HEAD", "zdravomat.sk", "/dashboard").kind == "redirect"


# ── SEO per host ─────────────────────────────────────────────────────────────


def _links(html: str, rel: str) -> list[dict]:
    out = []
    for tag in re.findall(r"<link\b[^>]*>", html):
        attrs = dict(re.findall(r'(\w[\w-]*)="([^"]*)"', tag))
        if attrs.get("rel") == rel:
            out.append(attrs)
    return out


def _meta(html: str, prop: str) -> list[str]:
    return re.findall(rf'<meta (?:property|name)="{re.escape(prop)}" content="([^"]*)"', html)


async def test_canonical_hreflang_and_og_per_host(monkeypatch, on):
    app = production_http_app(monkeypatch)
    for page in PAGES:
        if not page.render:
            continue
        for site, host in ((EN, "oncofiles.com"), (SK, "zdravomat.sk")):
            path = page.path(site)
            if path is None:
                continue
            html = (await get(app, host, path)).text
            canon = _links(html, "canonical")
            assert [c["href"] for c in canon] == [site_lang.page_url(page, site)], page.key
            alts = {a["hreflang"]: a["href"] for a in _links(html, "alternate") if "hreflang" in a}
            if page.sk and page.en:
                assert alts == {
                    "sk": SK_URL + page.sk,
                    "en": EN_URL + page.en,
                    "x-default": EN_URL + page.en,
                }, page.key
            else:
                assert alts == {}
            assert f'<html lang="{site}"' in html
            for url in _meta(html, "og:url"):
                assert url == site_lang.page_url(page, site)
            for name in _meta(html, "og:site_name"):
                assert name == site_lang.BRAND[site]
            for loc in _meta(html, "og:locale"):
                assert loc == site_lang.LOCALE[site]
            for img in _meta(html, "og:image"):
                assert img.startswith(site_lang.base_url(site) + "/")


async def test_slovak_share_image_falls_back_until_it_exists(monkeypatch, on):
    app = production_http_app(monkeypatch)
    monkeypatch.setattr(site_lang, "og_image_sk_exists", lambda: False)
    html = (await get(app, "zdravomat.sk", "/")).text
    assert _meta(html, "og:image") == [SK_URL + "/og-image.png"]
    monkeypatch.setattr(site_lang, "og_image_sk_exists", lambda: True)
    html = (await get(app, "zdravomat.sk", "/")).text
    assert _meta(html, "og:image") == [SK_URL + "/og-image-sk.png"]
    assert _meta(html, "twitter:image") == [SK_URL + "/og-image-sk.png"]
    en = (await get(app, "oncofiles.com", "/")).text
    assert _meta(en, "og:image") == [EN_URL + "/og-image.png"]


async def test_robots_and_sitemap_per_host(monkeypatch, on):
    app = production_http_app(monkeypatch)
    for site, host in ((EN, "oncofiles.com"), (SK, "zdravomat.sk")):
        base = site_lang.base_url(site)
        robots = (await get(app, host, "/robots.txt")).text
        assert f"Sitemap: {base}/sitemap.xml" in robots
        assert "Disallow: /mcp" in robots and "Disallow: /api/" in robots
        r = await get(app, host, "/sitemap.xml")
        assert r.headers["content-type"].startswith("application/xml")
        locs = re.findall(r"<loc>([^<]+)</loc>", r.text)
        assert locs and all(loc.startswith(base + "/") for loc in locs)
        for loc in locs:
            assert (await get(app, host, loc[len(base) :])).status_code == 200, loc
    sk_map = (await get(app, "zdravomat.sk", "/sitemap.xml")).text
    assert f"<loc>{SK_URL}/ochrana-sukromia</loc>" in sk_map
    assert f'hreflang="en" href="{EN_URL}/privacy"' in sk_map
    assert f'hreflang="x-default" href="{EN_URL}/privacy"' in sk_map
    en_map = (await get(app, "oncofiles.com", "/sitemap.xml")).text
    assert "/sk/privacy" not in en_map and "/onkologia</loc>" not in en_map


async def test_llms_txt_is_slovak_on_the_slovak_host(monkeypatch, on):
    app = production_http_app(monkeypatch)
    sk = (await get(app, "zdravomat.sk", "/llms.txt")).text
    en = (await get(app, "oncofiles.com", "/llms.txt")).text
    assert "## Pre koho" in sk and "## About" not in sk
    assert "## About" in en


async def test_site_assets_exist_only_while_on(monkeypatch, request):
    request.getfixturevalue("off")
    app = production_http_app(monkeypatch)
    assert (await get(app, "oncofiles.com", "/site-lang.js")).status_code == 404
    request.getfixturevalue("on")
    r = await get(app, "zdravomat.sk", "/site-lang.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/javascript")
    r = await get(app, "zdravomat.sk", "/site-lang.css")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/css")


# ── the renderer: corpus test against applyLang's semantics ──────────────────

_VOID = site_lang._VOID


class _Rendered(HTMLParser):
    """Each element with its attributes and text content (as textContent)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, dict, list[str]]] = []
        self.stack: list[tuple[str, dict, list[str]]] = []
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        item = (tag, dict(attrs), [])
        self.items.append(item)
        if tag in ("script", "style"):
            self.skip += 1
        if tag not in _VOID:
            self.stack.append(item)

    def handle_startendtag(self, tag, attrs):
        self.items.append((tag, dict(attrs), []))

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip -= 1
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        for _tag, _attrs, text in self.stack:
            text.append(data)


def _parse(html: str) -> _Rendered:
    p = _Rendered()
    p.feed(html)
    return p


def _landing(site: str) -> str:
    from oncofiles.server import _load_landing_html

    page = PAGE_BY_KEY["landing"]
    return render_page(_load_landing_html(), Action("serve", site, page=page, lang=site))


def _demo(site: str) -> str:
    from oncofiles.server import _load_demo_dashboard_html

    page = PAGE_BY_KEY["demo"]
    return render_page(_load_demo_dashboard_html(), Action("serve", site, page=page, lang=site))


def _source_empty_ids() -> set[str]:
    """Elements whose text lives in the attributes only (#1110)."""
    return {
        "onboarding-closed-title",
        "onboarding-closed-text",
        "onboarding-closed-waitlist",
        # both speak of an invitation (to a relative, not to the service)
        "members-lead",
        "member-invite-btn",
    }


@pytest.mark.parametrize("site", [SK, EN])
@pytest.mark.parametrize("which", ["landing", "demo"])
def test_rendered_text_equals_the_language_attribute(on, site, which):
    html = _landing(site) if which == "landing" else _demo(site)
    checked = 0
    for tag, attrs, text in _parse(html).items:
        value = attrs.get(f"data-{site}")
        if tag == "html":
            assert attrs["lang"] == site
        if value is None:
            continue
        if tag == "meta":
            assert attrs.get("content") == value
        elif attrs.get("id") in _source_empty_ids():
            assert "".join(text).strip() == ""
        elif "data-html" not in attrs:
            assert "".join(text) == value, (tag, attrs.get("id"), value[:60])
        checked += 1
    assert checked > (200 if which == "landing" else 150)


@pytest.mark.parametrize("site", [SK, EN])
def test_rendered_attributes_follow_their_twins(on, site):
    html = _landing(site)
    n = 0
    for tag, attrs, _text in _parse(html).items:
        for attr, twin in (
            ("placeholder", f"data-placeholder-{site}"),
            ("alt", f"data-{site}-alt"),
            ("aria-label", f"data-{site}-label"),
            ("title", f"data-{site}-title"),
        ):
            if twin in attrs:
                assert attrs[attr] == attrs[twin], (tag, attr)
                n += 1
        if f"data-{site}-href" in attrs:
            want = (
                site_lang.map_href(attrs[f"data-{site}-href"], site) or attrs[f"data-{site}-href"]
            )
            assert attrs["href"] == want
            n += 1
        if tag == "video" and f"data-{site}-src" in attrs:
            assert attrs["src"] == attrs[f"data-{site}-src"]
            assert attrs["poster"] == attrs[f"data-{site}-poster"]
            n += 1
    assert n > 10


def test_data_attributes_are_kept_for_the_client_scripts(on):
    from oncofiles.server import _load_landing_html

    src = _load_landing_html()
    for site in (SK, EN):
        out = _landing(site)
        for attr in ("data-sk", "data-en", "data-sk-href", "data-en-href", "data-sk-label"):
            # the brand mark adds one twin pair to the logo
            assert out.count(f" {attr}=") >= src.count(f" {attr}="), attr


_SK_LETTERS = re.compile(r"[áäčďéíĺľňóôŕšťúýžÁÄČĎÉÍĹĽŇÓÔŔŠŤÚÝŽ]")
# Proper names in the English text (never translated).
_NAMES = ("Čapkovič",)


def _visible_text(html: str) -> list[str]:
    out: list[str] = []

    class P(HTMLParser):
        skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self.skip += 1

        def handle_endtag(self, tag):
            if tag in ("script", "style"):
                self.skip -= 1

        def handle_data(self, data):
            if not self.skip and data.strip():
                out.append(data.strip())

    P(convert_charrefs=True).feed(html)
    return out


def test_static_english_landing_has_no_slovak_text(on):
    for text in _visible_text(_landing(EN)):
        for name in _NAMES:
            text = text.replace(name, "")
        assert not _SK_LETTERS.search(text), text[:120]


def _only_in(html: str, lang: str) -> set[str]:
    """Sentences of one language only (a twin that differs, a few words long:
    one-word labels such as "Demo" exist in both languages)."""
    other = EN if lang == SK else SK
    texts = {
        attrs[f"data-{lang}"]
        for _tag, attrs, _t in _parse(html).items
        if attrs.get(f"data-{lang}")
        and attrs.get(f"data-{other}") is not None
        and attrs[f"data-{lang}"] != attrs[f"data-{other}"]
    }
    items = _parse(html).items
    both = {attrs[f"data-{other}"] for _tag, attrs, _t in items if attrs.get(f"data-{other}")}
    return {t for t in texts if " " in t.strip() and t not in both}


@pytest.mark.parametrize("which", ["landing", "demo"])
def test_static_slovak_page_shows_no_english_twin(on, which):
    html = _landing(SK) if which == "landing" else _demo(SK)
    english_only = _only_in(html, EN)
    assert english_only
    assert not (english_only & set(_visible_text(html)))


@pytest.mark.parametrize("which", ["landing", "demo"])
def test_static_english_page_shows_no_slovak_twin(on, which):
    html = _landing(EN) if which == "landing" else _demo(EN)
    slovak_only = _only_in(html, SK)
    assert slovak_only
    assert not (slovak_only & set(_visible_text(html)))


def test_attribute_only_text_stays_out_of_the_static_page(on):
    """#1110: the closed-mode overlay's text lives in the attributes only."""
    from oncofiles.server import _load_dashboard_html

    for lang in (SK, EN):
        html = render_page(_load_dashboard_html(), Action("serve", EN, mode="app", lang=lang))
        assert re.search(r'id="onboarding-closed-title"[^>]*></h2>', html)
        assert re.search(r'id="onboarding-closed-text"[^>]*></p>', html)


# ── brand, toggle, JSON-LD ───────────────────────────────────────────────────


@pytest.mark.parametrize("site", [SK, EN])
def test_brand_mark_follows_the_language(on, site):
    mark = site_lang.BRAND_MARK[site]
    landing = _landing(site)
    assert re.search(
        rf'<a class="logo"[^>]*aria-label="{site_lang.BRAND[site]}"[^>]*>'
        rf'<span class="site-brand" data-sk="zdravomat" data-en="oncofiles">{mark}</span>'
        r"<span>\.</span></a>",
        landing,
    )
    assert f'data-en="oncofiles">{mark}</span><span class="logo-dot">.</span>' in _demo(site)


def test_brand_hooks_match_every_template():
    """A template change that breaks a hook must fail here, not silently."""
    from oncofiles import atlas_showcase
    from oncofiles.server import _load_dashboard_html, _load_landing_html

    sources = {
        "landing": _load_landing_html(),
        "dashboard": _load_dashboard_html(),
        "demo_assistant": (SRC / "demo.html").read_text(encoding="utf-8"),
        "use_case": atlas_showcase.use_case_page_html("sk"),
    }
    for name, src in sources.items():
        assert 'class="site-brand"' in site_lang._brand_hooks(src), name
    assert 'data-sk="Zdravomat Dashboard"' in site_lang._brand_hooks(sources["dashboard"])


async def test_brand_hooks_match_the_python_pages(monkeypatch, on):
    app = production_http_app(monkeypatch)
    legal = (await get(app, "zdravomat.sk", "/ochrana-sukromia")).text
    # the legal footer names the brand of the page's language (a hook while the
    # shell still says Oncofiles, as written by the Slovak copy otherwise)
    assert re.search(r'<footer><a href="/"[^>]*>← Zdravomat</a>', legal)
    assert "— Zdravomat</title>" in legal
    topic = (await get(app, "zdravomat.sk", "/onkologia")).text
    assert 'data-en="oncofiles">zdravomat</span></a>' in topic
    assert (
        '<a href="/" data-sk="← zdravomat.sk" data-en="← oncofiles.com">← zdravomat.sk</a>' in topic
    )
    en_topic = (await get(app, "oncofiles.com", "/oncology")).text
    assert 'data-en="oncofiles">oncofiles</span></a>' in en_topic


@pytest.mark.parametrize(("site", "other_url"), [(SK, EN_URL + "/?lang=en"), (EN, SK_URL + "/")])
def test_toggle_is_a_plain_link_to_the_other_site(on, site, other_url):
    html = _landing(site)
    other = EN if site == SK else SK
    assert (
        f'<a id="lang-toggle" class="lang site-switch" href="{other_url}" '
        f'hreflang="{other}" lang="{other}"'
    ) in html
    assert 'data-action="toggleLang"' not in html
    demo = _demo(site)
    assert f'<a id="lang-btn-{other}" class="site-switch"' in demo
    assert f'<button id="lang-btn-{site}" data-action="setDashLang|{site}">' in demo


@pytest.mark.parametrize("which", ["landing", "demo"])
def test_rendering_adds_no_inline_handler(on, which):
    for site in (SK, EN):
        html = _landing(site) if which == "landing" else _demo(site)
        assert not re.search(
            r"\son[a-z]+\s*=", re.sub(r"<script\b.*?</script\b[^>]*>", "", html, flags=re.S | re.I)
        )
        assert '<script src="/site-lang.js"></script>' in html


async def test_slovak_links_point_to_slovak_pages_and_out_to_english_with_lang(monkeypatch, on):
    app = production_http_app(monkeypatch)
    sk = (await get(app, "zdravomat.sk", "/")).text
    assert 'href="/ochrana-sukromia"' in sk and 'href="/podmienky"' in sk
    assert not re.search(r'\shref="/sk/(privacy|terms)"', sk)
    assert f'href="{EN_URL}/dashboard?lang=sk"' in sk
    slovensko = (await get(app, "zdravomat.sk", "/slovensko")).text
    assert f'href="{EN_URL}/eu?lang=en"' in slovensko
    en_eu = (await get(app, "oncofiles.com", "/eu")).text
    assert f'href="{SK_URL}/slovensko"' in en_eu


def _ld(html: str) -> list[dict]:
    blocks = re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S)
    out: list[dict] = []
    for b in blocks:
        data = json.loads(b)
        out += data if isinstance(data, list) else [data]
    return out


def test_json_ld_brand_per_language(on):
    for site in (SK, EN):
        items = _ld(_landing(site))
        app = next(i for i in items if i["@type"] == "SoftwareApplication")
        org = next(i for i in items if i["@type"] == "Organization")
        assert app["name"] == org["name"] == site_lang.BRAND[site]
        assert app["url"] == site_lang.base_url(site) + "/"
        page = next(i for i in items if i["@type"] == "WebPage")
        assert page["inLanguage"] == site  # landing-v2: one graph per language
        if site == SK:
            assert app["alternateName"] == org["alternateName"] == "Oncofiles"
        else:
            assert "alternateName" not in app


class _Faq(HTMLParser):
    """Question / answer pairs of the visible FAQ in one language (the rule of
    tests/test_landing_structure.py, with this site's base for a link)."""

    def __init__(self, lang: str, base: str):
        super().__init__()
        self.lang, self.base = lang, base
        self.items: list[list] = []
        self.where = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "details" and "qa" in (a.get("class") or "").split():
            self.items.append(["", []])
        elif tag == "summary":
            self.where = "q"
        elif tag == "div" and a.get("class") == "a":
            self.where = "a"
        key = f"data-{self.lang}"
        if key not in a or not self.items:
            return
        if self.where == "q" and tag in ("h3", "h4"):
            self.items[-1][0] = a[key]
        elif self.where == "a":
            text = a[key]
            if tag == "a":
                url = a["href"]
                text += ": " + (self.base + url if url.startswith("/") else url)
            self.items[-1][1].append(text)


@pytest.mark.parametrize("site", [SK, EN])
def test_faq_json_ld_equals_the_visible_faq_of_the_site(on, site):
    html = _landing(site)
    parser = _Faq(site, EN_URL if site == EN else SK_URL)
    parser.feed(html[html.index('<details class="qa"') : html.rindex("</details>") + 10])
    visible = [(q, " ".join(parts)) for q, parts in parser.items]
    faqs = [i for i in _ld(html) if i["@type"] == "FAQPage"]
    assert len(faqs) == 1  # only the page's own language is served
    structured = [(q["name"], q["acceptedAnswer"]["text"]) for q in faqs[0]["mainEntity"]]
    assert len(visible) == 6  # landing-v2: the short home FAQ
    assert visible == structured


def test_render_is_cached_and_pure(on):
    from oncofiles.server import _load_landing_html

    first = _landing(SK)
    assert _landing(SK) is first
    assert _load_landing_html().startswith('<!DOCTYPE html>\n<html lang="sk">')


async def test_head_requests_get_the_rendered_length(monkeypatch, on):
    app = production_http_app(monkeypatch)
    g = await get(app, "oncofiles.com", "/")
    h = await get(app, "oncofiles.com", "/", "HEAD")
    assert h.status_code == 200
    assert h.headers["content-length"] == str(len(g.content))


def test_site_script_rules():
    js = (SRC / "site_lang.js").read_text(encoding="utf-8")
    # once, Slovak first browser language, an explicit English choice wins
    assert "location.replace(" in js and "sessionStorage" in js
    assert "navigator.languages" in js and "indexOf('sk') === 0" in js
    assert "urlLang === 'en'" in js and "!== 'en'" in js
    assert "isBot()" in js
    assert "oncofiles_lang" in js
    assert "innerHTML" not in js and "eval(" not in js


async def test_a_render_failure_serves_the_page_unrendered(monkeypatch, on):
    app = production_http_app(monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("renderer bug")

    monkeypatch.setattr(site_lang, "render_page", boom)
    r = await get(app, "zdravomat.sk", "/onkologia")
    assert r.status_code == 200
    assert "<html" in r.text and "data-site=" not in r.text


def test_www_redirect_location_is_ascii(on):
    action = site_lang.resolve("GET", "www.zdravomat.sk", "/čo je to", "q=á")
    assert action.kind == "redirect"
    action.location.encode("ascii")
    assert action.location.startswith(SK_URL + "/%C4%8Do%20je%20to?q=")


# ── Slovak assets of the copy PR (#1120): used once their files exist ────────


def test_slovak_landing_json_ld_is_generated_from_the_page(monkeypatch, on, tmp_path):
    """landing-v2: the landing carries one JSON-LD graph per language
    (data-ld-lang), generated from the visible page; landing_sk.jsonld is no
    longer read for it (a file there changes nothing)."""
    (tmp_path / "landing_sk.jsonld").write_text('[{"@type": "SoftwareApplication", "name": "X"}]')
    monkeypatch.setattr(site_lang, "_PKG", tmp_path)
    for site in (SK, EN):
        items = _ld(_landing(site))
        apps = [i for i in items if i["@type"] == "SoftwareApplication"]
        assert len(apps) == 1 and apps[0]["name"] == site_lang.BRAND[site]
        assert sum(1 for i in items if i["@type"] == "FAQPage") == 1
    app = next(i for i in _ld(_landing(SK)) if i["@type"] == "SoftwareApplication")
    assert app["alternateName"] == "Oncofiles" and "Zdravomat" in app["description"]


def test_twitter_cards_follow_the_og_twins_on_the_slovak_site(on):
    html = (
        '<!DOCTYPE html><html lang="sk"><head><meta charset="utf-8">'
        '<title data-sk="Titulok" data-en="Title">Titulok</title>'
        '<meta property="og:title" content="Title" data-sk="OG titulok" data-en="Title">'
        '<meta property="og:description" content="Desc" data-sk="OG popis" data-en="Desc">'
        '<meta name="twitter:title" content="Title">'
        '<meta name="twitter:description" content="Desc">'
        "</head><body></body></html>"
    )
    page = PAGE_BY_KEY["oncology"]
    sk = render_page(html, Action("serve", SK, page=page, lang=SK))
    assert _meta(sk, "twitter:title") == ["OG titulok"]
    assert _meta(sk, "twitter:description") == ["OG popis"]
    en = render_page(html, Action("serve", EN, page=page, lang=EN))
    assert _meta(en, "twitter:title") == ["Title"]


async def test_slovak_favicon_and_share_image_once_their_files_exist(monkeypatch, on, tmp_path):
    app = production_http_app(monkeypatch)
    monkeypatch.setattr(site_lang, "_PKG", tmp_path)
    site_lang._ASSET_CACHE.clear()
    assert (await get(app, "zdravomat.sk", "/favicon-sk.svg")).status_code == 404
    html = (await get(app, "zdravomat.sk", "/")).text
    assert 'rel="icon" type="image/svg+xml" href="/favicon.svg"' in html
    (tmp_path / "favicon-sk.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    (tmp_path / "og-image-sk.png").write_bytes(b"\x89PNG test")
    r = await get(app, "zdravomat.sk", "/favicon-sk.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert (await get(app, "zdravomat.sk", "/og-image-sk.png")).content == b"\x89PNG test"
    html = (await get(app, "zdravomat.sk", "/")).text
    assert 'rel="icon" type="image/svg+xml" href="/favicon-sk.svg"' in html
    assert _meta(html, "og:image") == [SK_URL + "/og-image-sk.png"]
    en = (await get(app, "oncofiles.com", "/")).text
    assert 'href="/favicon.svg"' in en and _meta(en, "og:image") == [EN_URL + "/og-image.png"]
    site_lang._ASSET_CACHE.clear()


@pytest.mark.parametrize("path", ["/pouzitie/pohybovy-atlas", "/movement-atlas", "/llms.txt"])
async def test_pages_linked_from_the_slovak_llms_resolve_on_the_slovak_host(monkeypatch, on, path):
    app = production_http_app(monkeypatch)
    assert (await get(app, "zdravomat.sk", path)).status_code == 200


async def test_use_case_and_eu_json_ld_follow_the_language(monkeypatch, on):
    app = production_http_app(monkeypatch)
    use_case = _ld((await get(app, "zdravomat.sk", "/pouzitie/pohybovy-atlas")).text)
    text = json.dumps(use_case, ensure_ascii=False)
    assert '"name": "Oncofiles"' not in text and "Zdravomat" in text
    eu = json.dumps(_ld((await get(app, "zdravomat.sk", "/slovensko")).text), ensure_ascii=False)
    assert '"name": "Oncofiles"' not in eu and '"alternateName": "Oncofiles"' in eu


def test_slovak_dashboard_gets_the_slovak_icon(monkeypatch, on):
    from oncofiles.server import _load_dashboard_html

    monkeypatch.setattr(site_lang, "favicon_sk_exists", lambda: True)
    sk = render_page(_load_dashboard_html(), Action("serve", EN, mode="app", lang=SK))
    en = render_page(_load_dashboard_html(), Action("serve", EN, mode="app", lang=EN))
    assert 'rel="icon" type="image/svg+xml" href="/favicon-sk.svg"' in sk
    assert 'href="/favicon-sk.svg"' not in en
    assert 'data-en="oncofiles">zdravomat</span><span class="logo-dot">.</span>' in sk


@pytest.mark.parametrize("site", [SK, EN])
async def test_every_page_mark_follows_the_language(monkeypatch, on, site):
    """The brand mark on every rendered page of the site (logo text twin)."""
    app = production_http_app(monkeypatch)
    host = "zdravomat.sk" if site == SK else "oncofiles.com"
    mark = site_lang.BRAND_MARK[site]
    for key in ("landing", "demo", "demo_assistant", "oncology", "eu", "movement_atlas_use_case"):
        html = (await get(app, host, PAGE_BY_KEY[key].path(site))).text
        assert f'data-sk="zdravomat" data-en="oncofiles">{mark}</span>' in html, key
        other = site_lang.BRAND_MARK[EN if site == SK else SK]
        assert f">{other}</span>" not in html, key


def test_slovak_hero_keeps_the_oncofiles_com_disclosure(on):
    """#1645 (U-004, U-053): the trimmed hero keeps, in Slovak, the line saying
    that sign-in happens on oncofiles.com and that Oncofiles is the English name."""
    from tests import site_source

    html = render_page(
        site_source.landing(), Action("serve", SK, page=site_lang.PAGE_BY_KEY["landing"], lang=SK)
    )
    hero = html[html.index('id="top"') : html.index('id="photos"')]
    assert (
        "Cez Google Drive sa prihlásite na oncofiles.com, anglickej adrese tej istej služby."
        in hero
    )
    assert "Oncofiles je anglický názov Zdravomatu" in hero
