"""#1390: the Connect AI modal shows only what the person can use.

(a) The modal used to mint a one-time share code, redeem it itself at once
(the server deletes a code on redemption) and still show the spent code. It
now mints the token directly through /api/patient-tokens and shows no code.
(b) The MCP address follows the page's host: the Slovak site (Zdravomat,
#1310) has its own address for the same server, also in /demo.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from starlette.requests import Request

from oncofiles import config, server

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = re.search(rf"\n    (?:async )?function {re.escape(name)}\(", JS)
    assert start, name
    end = JS.find("\n    }\n", start.start())
    return JS[start.start() : end]


def _modal() -> str:
    start = HTML.index('<div id="share-overlay"')
    return HTML[start : HTML.index('data-action="hideShareModal"', start)]


# ── (a) no spent one-time code ───────────────────────────────────────────


def test_modal_shows_no_one_time_code():
    modal = _modal()
    for gone in ('id="share-code-box"', 'id="share-code-value"', "One-time code", "Jednorazový"):
        assert gone not in modal, gone
    assert "share-code-display" not in CSS
    for gone in ("generateShareCode", "/api/share-link", "share-code-value"):
        assert gone not in JS, gone


def test_token_is_minted_directly_and_shown_once():
    assert 'id="share-gen-btn" data-action="generateConnectToken"' in _modal()
    gen = _function("generateConnectToken")
    assert "fetch('/api/patient-tokens'" in gen
    assert "label: 'connect-ai'" in gen and "patient_id: currentPatientId" in gen
    assert "tokenEl.textContent = data.bearer_token" in gen
    assert "shareToken = data.bearer_token" in gen and "updateShareInstructions()" in gen
    # a token of an earlier opening is never carried into the next one
    assert "shareToken = ''" in _function("showShareModal")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert sink not in gen
    # the demo explains itself instead of minting anything
    block = JS[JS.index("var DEMO_BLOCKED_ACTIONS = {") : JS.index("window._dispatch")]
    assert "generateConnectToken: 1" in block


# ── (b) the address of this site ─────────────────────────────────────────


def test_address_follows_the_page_language():
    """#1645 U-046: the dashboard runs on oncofiles.com for both languages, so
    the host says nothing; the SK/EN switch picks the address and the name."""
    assert "'https://oncofiles.com/mcp'" in JS and "'https://zdravomat.sk/mcp'" in JS
    assert "mcpUrlForHost" not in JS
    assert "applyMcpUrl();" in _function("showShareModal")
    assert "applyMcpUrl();" in _function("setDashLang")
    apply = _function("applyMcpUrl")
    assert "'share-url', 'share-url-other'" in apply and "el.textContent = mcpUrl()" in apply
    # the shown address and the command built from it are the same value
    assert "mcpName() + ' ' + mcpUrl()" in _function("updateShareInstructions")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_command_in_node_per_language_with_and_without_a_token():
    start = JS.index("    var MCP_URL_EN =")
    src = JS[start : JS.index("    /** Address, command and illustrations", start)]
    script = (
        "var out = {}; var document = {getElementById: function (id) {"
        " return out[id] = out[id] || {}; }}; var dashLang;\n"
        + src
        + _function("updateShareInstructions")
        + "\n    }\nvar got = [];"
        "[['sk', ''], ['en', ''], ['en', 'onco_Synthetic']].forEach(function (c) {"
        " dashLang = c[0]; shareToken = c[1]; updateShareInstructions();"
        " got.push(out['share-code-cmd'].textContent); });"
        "process.stdout.write(JSON.stringify(got));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    base = "claude mcp add --transport http "
    assert json.loads(out.stdout) == [
        base + "zdravomat https://zdravomat.sk/mcp",
        base + "oncofiles https://oncofiles.com/mcp",
        base
        + "oncofiles https://oncofiles.com/mcp --header 'Authorization: Bearer onco_Synthetic'",
    ]


def test_directory_link_comes_first_and_app_keys_replace_the_token():
    from oncofiles import connect_guide

    modal = _modal()
    assert f'href="{connect_guide.CLAUDE_DIRECTORY_URL}"' in modal
    assert modal.index("share-directory") < modal.index('class="share-manual"')
    assert "community connector" in modal and "verified" not in modal.lower()
    show = _function("showShareModal")
    assert "getElementById('share-key-note').hidden = !keysOn" in show
    assert "getElementById('share-token-box').hidden = keysOn" in show


# ── the remaining redemption route names the site's address too ──────────


def _redeem_request(host: str, code: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/api/share-link/{code}",
            "path_params": {"code": code},
            "headers": [(b"host", host.encode())],
            "client": ("127.0.0.1", 50000),
        }
    )


@pytest.mark.parametrize(
    ("host", "expected"),
    [("zdravomat.sk", "https://zdravomat.sk/mcp"), ("oncofiles.com", "https://oncofiles.com/mcp")],
)
async def test_redeem_names_the_address_of_the_host(monkeypatch, host, expected):
    monkeypatch.setattr(config, "SK_SITE_URL", "https://zdravomat.sk")
    monkeypatch.setattr(config, "EN_SITE_URL", "https://oncofiles.com")
    monkeypatch.setattr(server, "_rate_limits", {})
    code = "ABCDEF0123456789"
    monkeypatch.setitem(
        server._share_codes,
        code,
        {
            "patient_id": "p-1390",
            "bearer_token": "onco_SyntheticToken1390",
            "patient_name": "Synthetic Patient",
            "created_at": time.time(),
        },
    )
    resp = await server.api_redeem_share_link(_redeem_request(host, code))
    data = json.loads(resp.body)
    assert resp.status_code == 200 and data["mcp_url"] == expected
    assert expected in data["instructions"]["claude_code"]
