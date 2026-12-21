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
import re
from pathlib import Path

from oncofiles import connected_assistants, demo_dashboard, server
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
    assert 'data-sk="Odpojiť všetkých" data-en="Sign out all assistants"' in card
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
    assert "'Pripojený: ' + memberDay(g.connected_at)" in block
    assert "'Connected: ' + memberDay(g.connected_at)" in block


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
