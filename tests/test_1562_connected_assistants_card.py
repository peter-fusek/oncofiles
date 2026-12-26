"""#1562: the dashboard card "Connected assistants" (backend #1557).

Locks: bilingual markup hidden by default and outside the app-only blocks (so
``/demo`` shows it), the script builds rows with createElement/textContent and
the data-action dispatcher (no innerHTML, no confirm()), every kind of the
backend has plain words, the revoke actions are blocked in the demo, the
demo twin has exactly the real route's shape, and the card hides itself in an
admin's read-only view and for a viewer. Synthetic values only.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from oncofiles import connected_assistants, demo_dashboard, server
from tests.dash_js import js_dates
from tests.test_connected_assistants import OWNER, _grant, _provider, _request

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")


def _block() -> str:
    start = JS.index("// ── Connected assistants (#1562")
    end = JS.index("async function revokeAllAssistants")
    return JS[start : end + 1500]


def _card_html() -> str:
    start = HTML.index('<section class="panel members-card assistants-card"')
    return HTML[start : HTML.index("</section>", start)]


def test_card_markup_is_bilingual_hidden_and_not_app_only():
    assert re.search(r'<section [^>]*id="assistants-card" hidden[^>]*>', HTML)
    card = _card_html()
    assert 'data-sk="Pripojení asistenti" data-en="Connected assistants"' in card
    assert 'data-sk="Zrušiť prístup všetkým" data-en="Remove access for all"' in card
    assert 'data-action="revokeAllAssistants|@this"' in card
    # In /demo too: the card must not sit inside an app-only block.
    pos = HTML.index('id="assistants-card"')
    before = HTML[:pos]
    assert before.count("<!--app-only-->") == before.count("<!--/app-only-->")
    assert not re.search(r"\son[a-z]+\s*=", card)  # no inline handlers


def test_card_script_uses_the_dispatcher_and_no_inner_html():
    block = _block()
    assert "innerHTML" not in block
    assert "confirm(" not in block and "alert(" not in block
    assert "'revokeAssistant|'" in block
    assert "document.createElement" in block and "setI18n(" in block
    assert "await loadConnectedAssistants(false);" in JS
    assert "if (path === '/api/connected-assistants') return d.connected_assistants;" in JS
    demo_block = JS[JS.index("var DEMO_BLOCKED_ACTIONS = {") : JS.index("window._dispatch")]
    assert "revokeAssistant: 1" in demo_block and "revokeAllAssistants: 1" in demo_block


def test_hidden_in_admin_view_and_for_a_viewer():
    block = _block()
    assert "if (!data || isAdminMode || isSharedMode) { hideAssistantsCard(); return; }" in block
    assert "if (isAdminMode || isSharedMode) { hideAssistantsCard(); return; }" in block
    assert "hideKeysCard(); hideAssistantsCard(); }" in JS  # updateAdminMode


def test_every_client_kind_and_error_code_has_both_languages():
    block = _block()
    for kind in ("claude", "chatgpt", "loopback", "other"):
        assert re.search(rf"\b{kind}: \['[^']+', '[^']+'\]", block), kind
    for code in ("not_found", "session_required", "'bad origin'", "invalid_json"):
        assert f"{code}: [" in block, code
    # The supplied name is labelled as the app's own words in both languages.
    assert "(názov zadala aplikácia)" in block and "(supplied by the app)" in block


def test_state_is_not_colour_alone():
    block = _block()
    assert "mark.className = 'state-mark ready'" in block
    assert "'Pripojený: ' + when" in block and "'Connected: ' + when" in block


def test_demo_twin_is_wired_and_invented():
    twin = demo_dashboard.build([], "0")["connected_assistants"]
    assert len(twin["grants"]) == 2
    for g in twin["grants"]:
        assert g["connected_at"].startswith("2027")
        assert connected_assistants.is_grant_id(g["grant_id"])
        assert g["client_kind"] in ("claude", "chatgpt", "loopback", "other")


async def test_demo_twin_has_the_real_route_shape(db, monkeypatch):
    """The twin equals the shape GET /api/connected-assistants answers."""
    p = await _provider(db, monkeypatch)
    await _grant(p, OWNER)
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: OWNER)
    resp = await server.api_connected_assistants(_request(db, "GET", "/api/connected-assistants"))
    real = json.loads(resp.body)
    twin = demo_dashboard._connected_assistants_demo()
    assert set(twin) == set(real) == {"grants"}
    assert real["grants"]
    for g in twin["grants"]:
        assert set(g) == set(real["grants"][0])
        assert g["client_name_source"] == real["grants"][0]["client_name_source"]


# ── click-through follow-ups (2026-12-21) ─────────────────────────────────


def _fn(name: str) -> str:
    start = JS.index(f"function {name}(")
    depth = 0
    for i in range(JS.index("{", start), len(JS)):
        if JS[i] == "{":
            depth += 1
        elif JS[i] == "}":
            depth -= 1
            if depth == 0:
                return JS[start : i + 1]
    raise AssertionError(name)


def _node(script: str) -> str:
    out = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=20,
        env={**os.environ, "TZ": "Europe/Bratislava"},
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_connected_time_has_hours_in_the_viewers_zone():
    script = js_dates() + (
        "\nprocess.stdout.write([].concat(timeBoth('2028-03-09T11:47:00Z'),"
        " timeBoth('2028-08-23T09:31:00Z'), timeBoth(null),"
        " timeBoth('not a date')).join('|'));"
    )
    # Winter CET (+1), summer CEST (+2); a missing or unreadable time = dash.
    assert _node(script) == (
        "9. 3. 2028, 12:47|9 Mar 2028, 12:47|23. 8. 2028, 11:31|23 Aug 2028, 11:31|–|–|–|–"
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_last_used_is_unknown_for_a_grant_from_before_tracking():
    src = js_dates() + _fn("assistantLastUsed")
    script = src + (
        "\nprocess.stdout.write(JSON.stringify(["
        "assistantLastUsed({last_used_at: null, last_used_known: false}),"
        "assistantLastUsed({last_used_at: null, last_used_known: true}),"
        "assistantLastUsed({last_used_at: '2028-03-09T11:47:00Z', last_used_known: false})]));"
    )
    unknown, not_yet, used = json.loads(_node(script))
    assert unknown[0].startswith("neznáme") and unknown[1].startswith("unknown")
    assert not_yet == ["zatiaľ nie", "not yet"]
    assert used == ["9. 3. 2028, 12:47", "9 Mar 2028, 12:47"]


def test_revoke_button_keeps_its_width_and_its_armed_state():
    block = _block()
    css = (SRC / "dashboard.css").read_text(encoding="utf-8")
    # room for both labels is reserved, so arming moves nothing
    assert ".btn[data-armable]::after {" in css and ".btn.armed::before {" in css
    assert "data-armable" in _card_html() and "setAttribute('data-armable', '')" in block
    # Short armed label (the consequence goes to the status line), six seconds
    # like every other armed button, and a re-render keeps the armed state.
    assert "var ARMED_LABEL = ['Kliknite znova', 'Click again'];" in JS
    assert block.count("armButton(btn)") == 2
    assert "var ASSISTANT_ARM_MS = 6000;" in block
    # a button drawn again while armed gets its resting label first (its width)
    draw = _fn("assistantRevokeButton")
    assert draw.index("ASSISTANT_REVOKE_REST[0]") < (
        draw.index("if (assistantsArmed === key) armButton(btn);")
    )
    assert "querySelectorAll('[data-arm-key]')" in block
    assert 'data-arm-key="all"' in _card_html()


def test_card_says_a_vendor_disconnect_keeps_access_here():
    card = _card_html()
    # #1645 U-002 / U-038: ChatGPT is "coming soon"; the action is "Remove access"
    assert "Odpojenie v Claude.ai tu prístup nezruší: zrušte ho aj tu." in card
    assert "Disconnecting in Claude.ai does not remove access here: remove it here too." in card
    assert "ChatGPT" not in card


async def test_last_use_is_unknown_only_for_grants_from_before_tracking(db, monkeypatch):
    p = await _provider(db, monkeypatch)
    await _grant(p, OWNER, challenge="new")
    await _grant(p, OWNER, challenge="old")
    grants = await connected_assistants.list_grants(db, OWNER)
    assert [g["last_used_known"] for g in grants] == [True, True]
    # Pretend the second grant was connected before migration 145 was applied.
    await db.db.execute(
        "UPDATE schema_migrations SET applied_at = '2028-04-17 06:12:00' WHERE version = ?",
        (connected_assistants.TRACKING_MIGRATION,),
    )
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET granted_at = '2028-03-21T04:44:00Z' WHERE grant_uuid = ?",
        (grants[1]["grant_id"],),
    )
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET granted_at = '2028-04-18T05:51:00Z' WHERE grant_uuid = ?",
        (grants[0]["grant_id"],),
    )
    await db.db.commit()
    by_id = {g["grant_id"]: g for g in await connected_assistants.list_grants(db, OWNER)}
    assert by_id[grants[1]["grant_id"]]["last_used_known"] is False
    assert by_id[grants[0]["grant_id"]]["last_used_known"] is True
    # A recorded use is always known.
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET last_used_at = '2028-04-19T07:23:00Z' WHERE grant_uuid = ?",
        (grants[1]["grant_id"],),
    )
    await db.db.commit()
    by_id = {g["grant_id"]: g for g in await connected_assistants.list_grants(db, OWNER)}
    assert by_id[grants[1]["grant_id"]]["last_used_known"] is True
