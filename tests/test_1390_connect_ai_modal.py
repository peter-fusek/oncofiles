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
    assert "updateShareInstructions(data.bearer_token)" in gen
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert sink not in gen
    # the demo explains itself instead of minting anything
    block = JS[JS.index("var DEMO_BLOCKED_ACTIONS = {") : JS.index("window._dispatch")]
    assert "generateConnectToken: 1" in block


# ── (b) the address of this site ─────────────────────────────────────────


def test_address_is_picked_by_host_and_applied_in_modal_and_wizard():
    assert "var MCP_URL = mcpUrlForHost(window.location.hostname);" in JS
    assert "'https://oncofiles.com/mcp'" in JS and "'https://zdravomat.sk/mcp'" in JS
    assert "applyMcpUrl();" in _function("showShareModal")
    assert "applyMcpUrl();" in _function("showWizardSummary")
    apply = _function("applyMcpUrl")
    assert "'share-url', 'wiz-mcp-url'" in apply and "el.textContent = MCP_URL" in apply
    # the shown address and every command built from it are the same value
    instr = _function("updateShareInstructions")
    assert "url: MCP_URL" in instr and "+ MCP_URL" in instr


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_mcp_url_for_host_in_node():
    start = JS.index("    var MCP_URL_EN =")
    src = JS[start : JS.index("    var MCP_URL = mcpUrlForHost", start)]
    hosts = [
        "zdravomat.sk", "www.zdravomat.sk", "ZDRAVOMAT.SK", "zdravomat.localhost",
        "oncofiles.com", "localhost", "127.0.0.1", "zdravomat.sk.example.test", "",
    ]  # fmt: skip
    call = f"JSON.stringify({json.dumps(hosts)}.map(mcpUrlForHost))"
    script = src + f"\nprocess.stdout.write({call});"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    sk, en = "https://zdravomat.sk/mcp", "https://oncofiles.com/mcp"
    assert json.loads(out.stdout) == [sk, sk, sk, sk, en, en, en, en, en]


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
