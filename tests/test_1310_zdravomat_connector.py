"""#1310: the Zdravomat MCP connector on the Slovak host (option a).

Locks:

* feature off (every host) and the English host (feature on): every answer of
  the OAuth discovery documents, the 401 of ``/mcp``, ``/authorize`` and the
  sign-in page is byte for byte what the app answers without the change;
* on the Slovak host the discovery documents (path form of the
  protected-resource metadata included) and the 401's ``resource_metadata``
  name the Slovak origin;
* ``initialize`` names Zdravomat there (instructions stay English, with the
  product renamed and the answer-language rule), tool titles are the Slovak
  twins, tool names / descriptions stay English;
* one token store: the same bearer works on both hosts;
* the consent page and the refusals are Slovak on that host, the sign-in
  redirect stays relative (so on that host);
* ``zdravomat`` is a reserved client name, never allowed.

Synthetic hosts and values only.
"""

from __future__ import annotations

import json
from urllib.parse import urlencode

import httpx
import pytest

from oncofiles import config, site_lang, sk_connector
from oncofiles.sk_connector import (
    LANGUAGE_NOTE,
    USER_TOOL_TITLES_SK,
    SkConnectorMiddleware,
    rebase_json,
    rebase_www_authenticate,
)
from oncofiles.tool_surface import USER_TOOL_TITLES, USER_TOOLS
from tests.test_redirect_location import HOST as EN_TEST_HOST
from tests.test_redirect_location import production_http_app
from tests.test_tool_surface import OPERATOR_TOKEN, live_server  # noqa: F401

SK_URL = "https://zdravomat.sk"
EN_URL = "https://oncofiles.com"
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "sk-test", "version": "0"},
    },
}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
DISCOVERY = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource/mcp",
)
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
AUTHORIZE_QS = urlencode(
    {
        "client_id": "x",
        "code_challenge": "y",
        "redirect_uri": CALLBACK,
        "response_type": "code",
    }
)


def _next(target: str) -> str:
    return urlencode({"next": target})


LOCK_PATHS = (
    *DISCOVERY,
    "/.well-known/oauth-protected-resource",
    "/authorize",
    "/authorize?" + AUTHORIZE_QS,
    "/dashboard",
    "/dashboard?" + _next("/authorize"),
)


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    from oncofiles import memory_ceiling

    monkeypatch.setattr(memory_ceiling, "check", lambda *_a, **_k: "ok")


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)


@pytest.fixture
def off(monkeypatch):
    monkeypatch.setattr(config, "SK_SITE_URL", "")
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)


async def _req(app, host, path, method="GET", **kw) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 40123))
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as c:
        return await c.request(method, path, **kw)


def _without_sk(app):
    app.user_middleware[:] = [m for m in app.user_middleware if m.cls is not SkConnectorMiddleware]
    return app


def _payloads(text: str) -> list[dict]:
    text = text.strip()
    if text.startswith("{") or text.startswith("["):
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    return [json.loads(ln[5:]) for ln in text.splitlines() if ln.startswith("data:")]


# ── byte-for-byte locks ──────────────────────────────────────────────────────


def _headers(r: httpx.Response) -> list[tuple[str, str]]:
    # date and the per-request id (#1391, x-request-id on /mcp) differ per call
    return sorted((k, v) for k, v in r.headers.items() if k not in ("date", "x-request-id"))


async def _assert_unchanged(monkeypatch, hosts):
    with_mw = production_http_app(monkeypatch)
    before = _without_sk(production_http_app(monkeypatch))
    assert any(m.cls is SkConnectorMiddleware for m in with_mw.user_middleware)
    for host in hosts:
        for path in LOCK_PATHS:
            a = await _req(before, host, path)
            b = await _req(with_mw, host, path)
            assert (a.status_code, a.content) == (b.status_code, b.content), (host, path)
            assert _headers(a) == _headers(b), (host, path)
        a = await _req(before, host, "/mcp", "POST", json=INIT, headers=ACCEPT)
        b = await _req(with_mw, host, "/mcp", "POST", json=INIT, headers=ACCEPT)
        assert (a.status_code, a.content, _headers(a)) == (b.status_code, b.content, _headers(b))


async def test_off_every_host_is_byte_identical(monkeypatch, off):
    await _assert_unchanged(monkeypatch, ("oncofiles.com", "zdravomat.sk", EN_TEST_HOST))


async def test_on_the_english_host_is_byte_identical(monkeypatch, on):
    await _assert_unchanged(monkeypatch, ("oncofiles.com", EN_TEST_HOST))


async def test_middleware_hands_on_the_same_objects_off_and_on_english(monkeypatch, on):
    seen = []

    async def app(scope, receive, send):
        seen.append((scope, receive, send))

    async def receive():
        return {}

    async def send(_m):
        return None

    mw = SkConnectorMiddleware(app, lambda: EN_URL)
    scope = {"type": "http", "method": "GET", "path": DISCOVERY[0], "headers": []}
    scope["headers"] = [(b"host", b"oncofiles.com")]
    await mw(scope, receive, send)
    assert seen[-1] == (scope, receive, send)
    monkeypatch.setattr(config, "SK_SITE_URL", "")
    scope2 = dict(scope, headers=[(b"host", b"zdravomat.sk")])
    await mw(scope2, receive, send)
    assert seen[-1] == (scope2, receive, send)


def test_init_options_untouched_outside_the_slovak_host(on):
    marker = object()
    # no HTTP request context: the very same object
    assert sk_connector.localize_init_options(marker) is marker


# ── OAuth discovery per host ─────────────────────────────────────────────────


async def test_discovery_names_the_slovak_origin(monkeypatch, on):
    app = production_http_app(monkeypatch)
    meta = (await _req(app, "zdravomat.sk", DISCOVERY[0])).json()
    assert meta["issuer"].rstrip("/") == SK_URL
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        assert meta[key].startswith(SK_URL + "/"), key
    assert EN_TEST_HOST not in json.dumps(meta)
    # the English host keeps its own issuer
    en = (await _req(app, EN_TEST_HOST, DISCOVERY[0])).json()
    assert en["issuer"].startswith(f"https://{EN_TEST_HOST}")


async def test_protected_resource_metadata_path_form_per_host(monkeypatch, on):
    """Clients find it under the path form (RFC 9728 for /mcp), which the 401
    names; the root form stays 404 on both hosts, as before."""
    app = production_http_app(monkeypatch)
    r = await _req(app, "zdravomat.sk", "/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200
    body = r.json()
    assert body["resource"] == SK_URL + "/mcp"
    assert [u.rstrip("/") for u in body["authorization_servers"]] == [SK_URL]
    assert int(r.headers["content-length"]) == len(r.content)
    en = (await _req(app, EN_TEST_HOST, "/.well-known/oauth-protected-resource/mcp")).json()
    assert en["resource"] == f"https://{EN_TEST_HOST}/mcp"
    for host in ("zdravomat.sk", EN_TEST_HOST):
        root = await _req(app, host, "/.well-known/oauth-protected-resource")
        assert root.status_code == 404


async def test_401_points_to_the_slovak_metadata(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await _req(app, "zdravomat.sk", "/mcp", "POST", json=INIT, headers=ACCEPT)
    assert r.status_code == 401
    www = r.headers["www-authenticate"]
    assert f'resource_metadata="{SK_URL}/.well-known/oauth-protected-resource/mcp"' in www
    en = await _req(app, EN_TEST_HOST, "/mcp", "POST", json=INIT, headers=ACCEPT)
    assert (
        f"https://{EN_TEST_HOST}/.well-known/oauth-protected-resource"
        in (en.headers["www-authenticate"])
    )


def test_rebase_helpers():
    origin = "https://example.test"
    data = {
        "issuer": origin + "/",
        "list": [origin + "/token", "https://other.example/x", origin + "evil"],
        "n": 3,
    }
    out = rebase_json(data, origin, SK_URL)
    assert out == {
        "issuer": SK_URL + "/",
        "list": [SK_URL + "/token", "https://other.example/x", origin + "evil"],
        "n": 3,
    }
    value = f'Bearer error="invalid_token", resource_metadata="{origin}/.well-known/x"'
    assert rebase_www_authenticate(value, origin, SK_URL) == (
        f'Bearer error="invalid_token", resource_metadata="{SK_URL}/.well-known/x"'
    )


# ── brand on the MCP surface (live server) ───────────────────────────────────


async def _post(url, body, host, token=None):
    headers = {**ACCEPT, "Host": host}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient() as http:
        return await http.post(url, content=json.dumps(body), headers=headers)


async def test_initialize_names_zdravomat_on_the_slovak_host(live_server, monkeypatch):  # noqa: F811
    from oncofiles.health_facts import instructions_with
    from oncofiles.server import _MCP_INSTRUCTIONS

    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    sk = await _post(f"{live_server}/mcp", INIT, "zdravomat.sk", OPERATOR_TOKEN)
    assert sk.status_code == 200, sk.text
    [res] = _payloads(sk.text)
    assert res["result"]["serverInfo"]["name"] == "Zdravomat"
    text = res["result"]["instructions"]
    assert text.startswith(LANGUAGE_NOTE)
    assert "Oncofiles" not in text and "Open in Zdravomat" in text
    # one token store: the same bearer works on the English host
    en = await _post(f"{live_server}/mcp", INIT, "oncofiles.com", OPERATOR_TOKEN)
    [res_en] = _payloads(en.text)
    assert res_en["result"]["serverInfo"]["name"] == "Oncofiles"
    # #1560: plus the HEALTH FACTS section while its switch is on (tests: on)
    assert res_en["result"]["instructions"] == instructions_with(_MCP_INSTRUCTIONS)


MODERN = "2026-07-28"
MODERN_META = {
    "_meta": {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
}
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"


async def _post_modern(url, method, host, token=None):
    """A 2026-07-28 request: no handshake, the envelope in ``_meta``."""
    body = {"jsonrpc": "2.0", "id": 7, "method": method, "params": MODERN_META}
    headers = {**ACCEPT, "Host": host, "MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient() as http:
        return await http.post(url, content=json.dumps(body), headers=headers)


async def test_server_discover_names_zdravomat_on_the_slovak_host(live_server, monkeypatch):  # noqa: F811
    """fastmcp 4: a client on protocol 2026-07-28 never sends ``initialize``;
    ``server/discover`` and the serverInfo stamp of every result must carry
    the same Slovak brand, and the English host must not change."""
    from oncofiles.health_facts import instructions_with
    from oncofiles.server import _MCP_INSTRUCTIONS

    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    sk = await _post_modern(f"{live_server}/mcp", "server/discover", "zdravomat.sk", OPERATOR_TOKEN)
    assert sk.status_code == 200, sk.text
    [res] = _payloads(sk.text)
    result = res["result"]
    assert result["_meta"][SERVER_INFO_KEY]["name"] == "Zdravomat"
    assert result["instructions"].startswith(LANGUAGE_NOTE)
    assert "Oncofiles" not in result["instructions"]

    en = await _post_modern(
        f"{live_server}/mcp", "server/discover", "oncofiles.com", OPERATOR_TOKEN
    )
    [res_en] = _payloads(en.text)
    assert res_en["result"]["_meta"][SERVER_INFO_KEY]["name"] == "Oncofiles"
    # #1560: plus the HEALTH FACTS section while its switch is on (tests: on)
    assert res_en["result"]["instructions"] == instructions_with(_MCP_INSTRUCTIONS)

    # every modern result carries the stamp: tools/list too
    sk_list = _payloads(
        (await _post_modern(f"{live_server}/mcp", "tools/list", "zdravomat.sk")).text
    )[0]
    en_list = _payloads(
        (await _post_modern(f"{live_server}/mcp", "tools/list", "oncofiles.com")).text
    )[0]
    assert sk_list["result"]["_meta"][SERVER_INFO_KEY]["name"] == "Zdravomat"
    assert en_list["result"]["_meta"][SERVER_INFO_KEY]["name"] == "Oncofiles"


async def test_server_discover_on_the_english_host_is_byte_identical(live_server, monkeypatch):  # noqa: F811
    """With the feature on, the English host answers ``server/discover``
    exactly as with the feature off."""
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    monkeypatch.setattr(config, "SK_SITE_URL", "")
    off_resp = await _post_modern(
        f"{live_server}/mcp", "server/discover", "oncofiles.com", OPERATOR_TOKEN
    )
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    on_resp = await _post_modern(
        f"{live_server}/mcp", "server/discover", "oncofiles.com", OPERATOR_TOKEN
    )
    assert off_resp.status_code == on_resp.status_code == 200
    assert _payloads(off_resp.text) == _payloads(on_resp.text)


def test_discover_and_stamp_untouched_outside_the_slovak_host(on):
    marker = object()
    stamp = {"name": "Oncofiles", "version": "0"}
    # no HTTP request context: the very same objects
    assert sk_connector.localize_discover_result(marker) is marker
    assert sk_connector.localize_server_info_stamp(stamp) is stamp


def test_install_init_brand_is_idempotent():
    from oncofiles.server import mcp

    server = mcp._mcp_server
    cls, create = type(server), server.create_initialization_options
    sk_connector.install_init_brand(server)
    assert type(server) is cls and server.create_initialization_options is create
    assert getattr(cls, "_sk_brand", False)


async def test_tool_titles_are_slovak_only_on_the_slovak_host(live_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    sk = _payloads((await _post(f"{live_server}/mcp", LIST, "zdravomat.sk")).text)[0]
    en = _payloads((await _post(f"{live_server}/mcp", LIST, "oncofiles.com")).text)[0]
    sk_tools = {t["name"]: t for t in sk["result"]["tools"]}
    en_tools = {t["name"]: t for t in en["result"]["tools"]}
    from oncofiles.health_facts import TOOLS as HEALTH_FACTS_TOOLS

    # anonymous lists: never the health-facts tools (#1560)
    assert set(sk_tools) == set(en_tools) == set(USER_TOOLS) - set(HEALTH_FACTS_TOOLS)
    for name, tool in sk_tools.items():
        assert tool["title"] == USER_TOOL_TITLES_SK[name]
        assert tool["annotations"]["title"] == USER_TOOL_TITLES_SK[name]
        assert en_tools[name]["title"] == USER_TOOL_TITLES[name]
        # technical fields stay English on both hosts
        assert tool["description"] == en_tools[name]["description"]
        assert tool["inputSchema"] == en_tools[name]["inputSchema"]


def test_slovak_titles_cover_every_user_tool():
    assert set(USER_TOOL_TITLES_SK) == set(USER_TOOL_TITLES)
    for name, title in USER_TOOL_TITLES_SK.items():
        assert title.strip() and title != name, name


# ── consent, sign-in, refusals ───────────────────────────────────────────────


class _Client:
    client_id = "client-sk-test"
    client_name = "Example Assistant"


def test_consent_page_is_slovak_and_keeps_the_form():
    from oncofiles import server

    sk = server._consent_page_sk(
        _Client(), "https://claude.ai/api/mcp/auth_callback", "a@example.test", "q=1", "n.o.nce"
    ).decode()
    en = server._consent_page(
        _Client(), "https://claude.ai/api/mcp/auth_callback", "a@example.test", "q=1", "n.o.nce"
    ).decode()
    assert '<html lang="sk">' in sk and "Pripojiť Zdravomat" in sk
    assert "Oncofiles" not in sk
    for part in (
        f'action="{server.CONSENT_PATH}"',
        'name="q" value="q=1"',
        'name="nonce" value="n.o.nce"',
        "https://claude.ai/api/mcp/auth_callback",
        "a@example.test",
        "Example Assistant",
    ):
        assert part in sk and part in en
    assert "Connect Oncofiles?" in en


async def test_authorize_without_session_signs_in_on_the_slovak_host(monkeypatch, on):
    app = production_http_app(monkeypatch)
    r = await _req(app, "zdravomat.sk", "/authorize?" + AUTHORIZE_QS)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("/dashboard?" + _next("/authorize?"))
    page = await _req(app, "zdravomat.sk", loc)
    assert page.status_code == 200 and '<html lang="sk">' in page.text


async def test_refusals_are_slovak_on_the_slovak_host(monkeypatch, on):
    app = production_http_app(monkeypatch)
    sk = await _req(app, "zdravomat.sk", "/authorize")
    en = await _req(app, EN_TEST_HOST, "/authorize")
    assert sk.status_code == en.status_code == 400
    assert "neúplná" in sk.text and "(Kód: missing_param)" in sk.text
    assert "oncofiles" not in sk.text.lower()
    assert en.text.startswith("This connection request is incomplete")
    assert en.text.endswith("(Code: missing_param)")


def test_site_lang_serves_only_a_safe_authorize_next(on):
    act = site_lang.resolve("GET", "zdravomat.sk", "/dashboard", _next("/authorize?a=b"))
    assert (act.kind, act.mode, act.lang) == ("serve", "app", "sk")
    twice = _next("/authorize") + "&" + _next("/authorize")
    for query in ("", _next("/demo"), twice, "next=//x"):
        assert site_lang.resolve("GET", "zdravomat.sk", "/dashboard", query).kind == "redirect"


# ── reserved client name ─────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["Zdravomat", "zdravomat app", "Zdrav0mat", "My ZDRAVOMAT"])
@pytest.mark.parametrize(
    "uris",
    [
        ["https://claude.ai/api/mcp/auth_callback"],
        ["https://chatgpt.com/connector_platform_oauth_redirect"],
        ["http://127.0.0.1:33418/callback"],
    ],
)
def test_zdravomat_is_never_a_client_name(name, uris):
    from oncofiles.persistent_oauth import client_name_refusal

    assert client_name_refusal(name, uris) == "client_name_reserved"
