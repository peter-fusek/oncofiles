"""#1390: the Connect AI modal shows only what the person can use.

(a) The modal used to mint a one-time share code, redeem it itself at once
(the server deletes a code on redemption) and still show the spent code. It
shows no code and no token now: a script uses an app key (Apps and keys).
(b) The MCP address follows the page's host: the Slovak site (Zdravomat,
#1310) has its own address for the same server, also in /demo.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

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
def test_command_in_node_per_language():
    start = JS.index("    var MCP_URL_EN =")
    src = JS[start : JS.index("    /** Address, command and illustrations", start)]
    script = (
        "var out = {}; var document = {getElementById: function (id) {"
        " return out[id] = out[id] || {}; }}; var dashLang;\n"
        + src
        + _function("updateShareInstructions")
        + "\n    }\nvar got = [];"
        "['sk', 'en'].forEach(function (c) {"
        " dashLang = c; updateShareInstructions();"
        " got.push(out['share-code-cmd'].textContent); });"
        "process.stdout.write(JSON.stringify(got));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    base = "claude mcp add --transport http "
    assert json.loads(out.stdout) == [
        base + "zdravomat https://zdravomat.sk/mcp",
        base + "oncofiles https://oncofiles.com/mcp",
    ]


def test_directory_link_comes_first_and_app_keys_replace_the_token():
    from oncofiles import connect_guide

    modal = _modal()
    assert f'href="{connect_guide.CLAUDE_DIRECTORY_URL}"' in modal
    assert modal.index("share-directory") < modal.index('class="share-manual"')
    assert "community connector" in modal and "verified" not in modal.lower()
    show = _function("showShareModal")
    assert "getElementById('share-key-note').hidden = !keysOn" in show
