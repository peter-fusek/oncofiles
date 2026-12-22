"""#1256: serverInfo for the connector directories.

``initialize`` (and the 2026-07-28 ``serverInfo`` stamp) carries the app
version (never the library's), an absolute ``websiteUrl`` and absolute
``icons`` naming the host the client connected to; the icons answer with
``Cross-Origin-Resource-Policy: cross-origin``; ``server.json`` lists the same
English icons and the same version as ``pyproject.toml`` (without ``-dev``).
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import fastmcp
import httpx

from oncofiles import config, server_info
from tests.test_1310_zdravomat_connector import (
    EN_URL,
    INIT,
    SERVER_INFO_KEY,
    SK_URL,
    _payloads,
    _post,
    _post_modern,
)
from tests.test_redirect_location import production_http_app
from tests.test_tool_surface import OPERATOR_TOKEN, live_server  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
EN_ICONS = [
    {"src": EN_URL + "/icon-256.png", "mimeType": "image/png", "sizes": ["256x256"]},
    {"src": EN_URL + "/favicon.svg", "mimeType": "image/svg+xml", "sizes": ["any"]},
]
SK_ICONS = [
    {"src": SK_URL + "/icon-256.png", "mimeType": "image/png", "sizes": ["256x256"]},
    {"src": SK_URL + "/favicon-sk.svg", "mimeType": "image/svg+xml", "sizes": ["any"]},
]


def test_version_is_the_app_version():
    from oncofiles.server import mcp

    assert mcp._mcp_server.version == config.VERSION
    assert fastmcp.__version__ != config.VERSION


async def test_initialize_on_the_english_host(live_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    r = await _post(f"{live_server}/mcp", INIT, "oncofiles.com", OPERATOR_TOKEN)
    assert r.status_code == 200, r.text
    [res] = _payloads(r.text)
    info = res["result"]["serverInfo"]
    assert info["name"] == "Oncofiles"
    assert info["version"] == config.VERSION
    assert info["websiteUrl"] == EN_URL
    assert info["icons"] == EN_ICONS


async def test_initialize_on_the_slovak_host(live_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    r = await _post(f"{live_server}/mcp", INIT, "zdravomat.sk", OPERATOR_TOKEN)
    assert r.status_code == 200, r.text
    [res] = _payloads(r.text)
    info = res["result"]["serverInfo"]
    assert info["name"] == "Zdravomat"
    assert info["version"] == config.VERSION
    assert info["websiteUrl"] == SK_URL
    assert info["icons"] == SK_ICONS


async def test_modern_stamp_on_both_hosts(live_server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    sk = _payloads((await _post_modern(f"{live_server}/mcp", "tools/list", "zdravomat.sk")).text)[0]
    en = _payloads((await _post_modern(f"{live_server}/mcp", "tools/list", "oncofiles.com")).text)[
        0
    ]
    sk_info = sk["result"]["_meta"][SERVER_INFO_KEY]
    en_info = en["result"]["_meta"][SERVER_INFO_KEY]
    assert sk_info["websiteUrl"] == SK_URL and sk_info["icons"] == SK_ICONS
    assert en_info["websiteUrl"] == EN_URL and en_info["icons"] == EN_ICONS
    assert sk_info["version"] == en_info["version"] == config.VERSION


def test_server_json_matches_the_app():
    entry = json.loads((ROOT / "server.json").read_text())
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert entry["version"] == pyproject["project"]["version"].removesuffix("-dev")
    assert "-" not in entry["version"] and entry["version"].count(".") == 2
    assert entry["websiteUrl"] == EN_URL
    assert entry["icons"] == EN_ICONS
    assert [i.model_dump(by_alias=True, exclude_none=True) for i in server_info.icons(EN_URL)] == (
        EN_ICONS
    )


async def test_slovak_icons_answer_with_cross_origin_corp(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setattr(config, "SK_SITE_URL", SK_URL)
    monkeypatch.setattr(config, "EN_SITE_URL", EN_URL)
    app = production_http_app(monkeypatch)
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 40123))
    async with httpx.AsyncClient(transport=transport, base_url="https://zdravomat.sk") as c:
        for path in ("/icon-256.png", "/favicon-sk.svg"):
            r = await c.get(path)
            assert r.status_code == 200, path
            assert r.headers["content-type"].startswith("image/"), path
            assert r.headers["cross-origin-resource-policy"] == "cross-origin", path
