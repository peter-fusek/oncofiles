"""Security-headers baseline: CSP on error answers, no ``'unsafe-inline'`` in
``script-src`` on /demo and /dashboard, ``object-src 'none'`` wherever a
``default-src 'self'`` policy is sent, COOP / CORP on HTML documents only.

Every request goes through the production app (``server.main()``'s own
middleware list). No external host is added anywhere
(``tests/test_csp_external_hosts.py`` pins them).
"""

from __future__ import annotations

import re
import secrets
from urllib.parse import urlencode

import httpx
import pytest

from oncofiles import config, csp_hashes, server
from oncofiles.mail_assets import MAIL_IMAGES
from tests.test_csp_external_hosts import _policies, external_sources, parse_csp
from tests.test_redirect_location import production_http_app

_SCRIPT_BLOCK = re.compile(r"<script\b([^>]*)>(.*?)</script(?:[\s/][^>]*)?>", re.S | re.I)


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setattr(config, "SK_SITE_URL", "")
    from oncofiles import memory_ceiling

    monkeypatch.setattr(memory_ceiling, "check", lambda *_a, **_k: "ok")


@pytest.fixture
def app(monkeypatch):
    return production_http_app(monkeypatch)


async def _req(app, method: str, path: str, client_ip: str = "203.0.113.9") -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=(client_ip, 40123))
    async with httpx.AsyncClient(transport=transport, base_url="http://oncofiles.com") as c:
        return await c.request(method, path, content=b"{}" if method == "POST" else None)


def _unknown() -> str:
    return f"/no-such-path-{secrets.token_hex(4)}"


# ── 1. error answers carry a CSP ─────────────────────────────────────────────


def test_error_policy_is_strict():
    d = parse_csp(server._ERROR_CSP)
    assert d["default-src"] == ["'none'"]
    assert d["frame-ancestors"] == ["'none'"]
    assert d["base-uri"] == ["'none'"]
    assert d["form-action"] == ["'none'"]
    assert external_sources(server._ERROR_CSP) == {}


@pytest.mark.parametrize("method", ["GET", "POST", "HEAD"])
async def test_unknown_path_404_has_the_error_csp(app, method):
    r = await _req(app, method, _unknown())
    assert r.status_code == 404
    assert r.headers["content-security-policy"] == server._ERROR_CSP
    # U-052: the static HTML page sets its own path-independent COOP / CORP
    assert r.headers["cross-origin-opener-policy"] == "same-origin"
    assert r.headers["cross-origin-resource-policy"] == "same-origin"
    assert r.headers["content-type"].startswith("text/html")


async def test_unknown_path_404_is_the_static_bilingual_page(app):
    r = await _req(app, "GET", _unknown())
    assert r.status_code == 404
    assert r.content == server.NOT_FOUND_HTML
    page = r.text
    assert '<html lang="en">' in page and 'name="viewport"' in page
    assert "This page does not exist." in page and "Táto stránka neexistuje." in page
    headings = page.count("<h1>")
    assert headings == page.count("</h1>")
    assert headings == 1
    home_links = page.count('href="/"')
    assert home_links == len(("en", "sk"))
    # nothing that loads, runs or leaves the site
    for banned in ("<script", "<style", "<link", "style=", "http://", "https://", "<img"):
        assert banned not in page


@pytest.mark.parametrize("path", ["/authorize/x", "/sk/no-such", "/ops", "/inbound"])
async def test_unknown_path_404_is_identical_under_every_prefix(app, path):
    a = await _req(app, "GET", _unknown())
    b = await _req(app, "GET", path + "-" + secrets.token_hex(3))
    assert b.status_code == 404
    assert (sorted(a.headers.multi_items()), a.content) == (
        sorted(b.headers.multi_items()),
        b.content,
    )


@pytest.mark.parametrize("path", ["/ops/mcp", "/inbound/brevo", "/inbound/email", "/ops/mcp/x"])
async def test_hidden_route_404_headers_equal_an_unknown_path(app, monkeypatch, path):
    from oncofiles import inbound_email

    monkeypatch.delenv(inbound_email.MIME_SECRET_ENV, raising=False)
    monkeypatch.delenv(inbound_email.BREVO_TOKEN_ENV, raising=False)
    hidden = await _req(app, "GET", path)
    unknown = await _req(app, "GET", _unknown())
    assert hidden.status_code == unknown.status_code == 404
    assert sorted(hidden.headers.multi_items()) == sorted(unknown.headers.multi_items())
    assert hidden.content == unknown.content
    assert hidden.headers["content-security-policy"] == server._ERROR_CSP


async def test_route_set_csp_is_never_replaced(app):
    """A route's own CSP wins, also on an error answer."""
    r = await _req(app, "GET", "/api/inbound-quarantine/preview")
    assert r.status_code >= 400
    assert "content-security-policy" in r.headers


async def test_mcp_endpoint_gets_no_error_csp(app):
    r = await _req(app, "POST", "/mcp")
    assert r.status_code >= 400
    assert "content-security-policy" not in r.headers


# ── 2. no 'unsafe-inline' in script-src on /demo and /dashboard ──────────────


def _assert_every_inline_script_hashed(html: str, script_src: list[str]) -> None:
    for m in _SCRIPT_BLOCK.finditer(html):
        attrs, text = m.groups()
        if "src=" in attrs or "ld+json" in attrs:
            continue
        assert csp_hashes.script_hash(text) in script_src


@pytest.mark.parametrize("path", ["/demo", "/dashboard"])
async def test_no_unsafe_inline_script(app, path):
    r = await _req(app, "GET", path)
    assert r.status_code == 200
    d = parse_csp(r.headers["content-security-policy"])
    assert "'unsafe-inline'" not in d["script-src"]
    assert "'unsafe-inline'" not in d.get("script-src-elem", [])
    _assert_every_inline_script_hashed(r.text, d["script-src"])


async def test_demo_keeps_the_public_hosts_and_inline_styles(app):
    r = await _req(app, "GET", "/demo")
    csp = r.headers["content-security-policy"]
    assert external_sources(csp) == external_sources(server._PUBLIC_HTML_CSP)
    assert "'unsafe-inline'" in parse_csp(csp)["style-src"]
    hashes = [h for h in parse_csp(csp)["script-src"] if h.startswith("'sha256-")]
    assert hashes == csp_hashes.inline_script_hashes(r.text)


def test_demo_is_a_hashed_path():
    assert "/demo" in csp_hashes.HASHED_PATHS


async def test_demo_two_site_render_is_rehashed(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", "https://zdravomat.sk")
    monkeypatch.setattr(config, "EN_SITE_URL", "https://oncofiles.com")
    app = production_http_app(monkeypatch)
    for host in ("oncofiles.com", "zdravomat.sk"):
        transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 40123))
        async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as c:
            r = await c.get("/demo")
        assert r.status_code == 200
        script_src = parse_csp(r.headers["content-security-policy"])["script-src"]
        assert "'unsafe-inline'" not in script_src
        _assert_every_inline_script_hashed(r.text, script_src)


# ── 3. object-src 'none' wherever a CSP is sent ──────────────────────────────


def _blocks_plugins(policy: str) -> bool:
    d = parse_csp(policy)
    if "object-src" in d:
        return d["object-src"] == ["'none'"]
    return d.get("default-src") == ["'none'"]


@pytest.mark.parametrize("name", sorted(_policies()))
def test_every_policy_blocks_plugins(name):
    assert _blocks_plugins(_policies()[name]), name


@pytest.mark.parametrize("name", ["public_html", "dashboard", "atlas"])
def test_self_policies_say_object_src_none_explicitly(name):
    assert parse_csp(_policies()[name])["object-src"] == ["'none'"]


@pytest.mark.parametrize(
    "path", ["/", "/demo", "/dashboard", "/privacy", "/onkologia", "/movement-atlas"]
)
async def test_served_pages_block_plugins(app, path):
    r = await _req(app, "GET", path)
    assert _blocks_plugins(r.headers["content-security-policy"]), path


# ── 4. COOP / CORP per route ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path, coop",
    [
        ("/", "same-origin"),
        ("/demo", "same-origin"),
        ("/privacy", "same-origin"),
        ("/onkologia", "same-origin"),
        ("/movement-atlas", "same-origin"),
        # Google Identity Services popup sign-in
        ("/dashboard", "same-origin-allow-popups"),
        ("/dashboard?lang=en", "same-origin-allow-popups"),
        # MCP OAuth sign-in step (may run in a connector's popup): no COOP
        ("/dashboard?" + urlencode({"next": "/authorize?client_id=x"}), None),
    ],
)
async def test_coop_and_corp_on_html(app, path, coop):
    r = await _req(app, "GET", path)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers.get("cross-origin-opener-policy") == coop
    assert r.headers["cross-origin-resource-policy"] == "same-origin"


@pytest.mark.parametrize(
    "path, query, expected",
    [
        ("/authorize", "", None),
        ("/authorize/consent", "", None),
        ("/dashboard", "", "same-origin-allow-popups"),
        ("/dashboard", "lang=sk&next=/authorize", None),
        ("/dashboard", urlencode({"next": "/authorize?client_id=x"}), None),
        # #1618: COOP is dropped only for a next the authorize validator accepts
        ("/dashboard", "next=https://evil.example/", "same-origin-allow-popups"),
        ("/dashboard", "next=/dashboard", "same-origin-allow-popups"),
        ("/dashboard", "next=", "same-origin-allow-popups"),
        ("/dashboard", "next=/authorize&next=/authorize", "same-origin-allow-popups"),
        ("/dashboard", "next=//evil.example/authorize", "same-origin-allow-popups"),
        ("/dashboard", "nextx=1", "same-origin-allow-popups"),
        ("/", "", "same-origin"),
        ("/q/abc", "", "same-origin"),
    ],
)
def test_coop_rule(path, query, expected):
    assert server._coop_for_path(path, query) == expected


@pytest.mark.parametrize(
    "path",
    [
        f"/mail-assets/{sorted(MAIL_IMAGES)[0]}",
        "/og-image.png",
        "/og-image.svg",
        "/favicon.svg",
        "/dashboard.js",
        "/consent.js",
    ],
)
async def test_embeddable_resources_get_no_same_origin_corp(app, path):
    r = await _req(app, "GET", path)
    assert r.status_code == 200, path
    assert r.headers.get("cross-origin-resource-policy") != "same-origin"
    assert "cross-origin-opener-policy" not in r.headers


# #1256: the serverInfo / server.json icons are fetched by the connector
# directories from another origin. Cross-origin CORP on exactly these paths
# (a deliberate, narrow allowlist); every other resource above gets none.
ICON_CORP_ALLOWLIST = frozenset({"/icon-256.png", "/favicon.svg", "/favicon-sk.svg"})


def test_icon_corp_allowlist_is_exactly_the_server_icons():
    from oncofiles.server_info import SERVER_ICON_PATHS

    assert SERVER_ICON_PATHS == ICON_CORP_ALLOWLIST


@pytest.mark.parametrize("path", ["/icon-256.png", "/favicon.svg"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
async def test_server_icons_get_cross_origin_corp(app, path, method):
    r = await _req(app, method, path)
    assert r.status_code == 200, path
    assert r.headers["content-type"].startswith("image/")
    assert r.headers["cross-origin-resource-policy"] == "cross-origin"
    assert "cross-origin-opener-policy" not in r.headers


@pytest.mark.parametrize(
    "path",
    [
        f"/mail-assets/{sorted(MAIL_IMAGES)[0]}",
        "/og-image.png",
        "/og-image.svg",
        "/dashboard.js",
        "/consent.js",
        "/apple-touch-icon.png",
        "/favicon.ico",
    ],
)
async def test_other_resources_get_no_corp(app, path):
    r = await _req(app, "GET", path)
    assert "cross-origin-resource-policy" not in r.headers, path


async def test_icon_paths_404_get_no_cross_origin_corp(app, monkeypatch):
    # an error answer on an icon path is not an icon
    r = await _req(app, "GET", "/icon-256.png/x")
    assert r.headers.get("cross-origin-resource-policy") != "cross-origin"


async def test_json_api_untouched_by_corp(app):
    r = await _req(app, "GET", "/api/demo-data")
    assert "cross-origin-resource-policy" not in r.headers


# ── #1281: the 500 of an unhandled exception ─────────────────────────────────


async def test_unhandled_exception_500_carries_the_error_headers(app):
    async def boom(request):
        raise RuntimeError("synthetic failure, never shown")

    app.router.add_route("/__test_boom_1281", boom)
    transport = httpx.ASGITransport(
        app=app, client=("203.0.113.9", 40123), raise_app_exceptions=False
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://oncofiles.com") as c:
        r = await c.get("/__test_boom_1281")
    assert r.status_code == 500
    assert r.text == "Internal Server Error"  # Starlette's own body, nothing of the error
    assert "synthetic failure" not in r.text
    assert r.headers["content-security-policy"] == server._ERROR_CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"
    assert "cross-origin-resource-policy" not in r.headers
