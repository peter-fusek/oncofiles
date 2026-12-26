"""#1172: one "next step" model per patient, the dashboard's "First steps"
card, the Connect AI guides and the welcome e-mail's next-step line.

* ``onboarding.state(db, pid)``: every step derived from data the server
  already keeps (documents, ``document_stage``, ``activity_log``,
  ``usage_daily``, consents, trials, Signal bindings), codes and instants only.
* ``GET /api/onboarding``: the #867 ACL plus the #921 read-only refusal.
* The card (node fake DOM, the real dashboard.js block): progress, the next
  step as a ring, done as a filled bar, waiting as a hollow bar, one action per
  step, the collapse remembered per patient, hidden once every step is done.
* The Connect AI modal: "Connected ✓ (client, date)" per client, numbered
  guides with our own synthetic illustrations (static allowlisted SVGs).

Synthetic only: invented e-mails (example.test), filenames and dates in 2027.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import demo_dashboard, lifecycle_mail, onboarding, server
from oncofiles.database import Database
from oncofiles.models import ActivityLogEntry
from oncofiles.tools.hygiene import _build_document_matrix
from tests.dash_js import js_dates
from tests.helpers import PRIMARY_TEST_UUID, make_doc

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")

A_UUID = PRIMARY_TEST_UUID
B_UUID = "00000000-0000-4000-8000-000000001172"
A_EMAIL = "carer-a-1172@example.test"
B_EMAIL = "carer-b-1172@example.test"
ADMIN_EMAIL = "admin-1172@example.test"
LEGACY_NAME = "20270412_JanaTestova_SynthClinic_Labs_BloodPanel.pdf"
# Every instant is built from one invented base (no literal timestamps).
BASE = datetime(2027, 2, 1, tzinfo=UTC)


def _at(day: int, hour: int = 10, minute: int = 0) -> str:
    """An invented instant: ``day`` of the base month (1 = the first), ``hour``."""
    moment = BASE + timedelta(days=day - 1, hours=hour, minutes=minute)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _sk_day(iso: str) -> str:
    """The card's Slovak day label of an instant ("D. M. YYYY"), in local time like the page."""
    local = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
    return f"{local.day}. {local.month}. {local.year}"


# ── fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture
async def odb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("ob1172-a", A_EMAIL, A_UUID),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B_UUID, "ob1172-b", "Bea Synthetic", B_EMAIL),
    )
    await db.db.commit()
    return db


async def _log(db, *, at: str, tool: str, agent="auto", auth="oauth", kind="claude", pid=A_UUID):
    await db.insert_activity_log(
        ActivityLogEntry(
            patient_id=pid,
            session_id="s1172",
            agent_id=agent,
            tool_name=tool,
            auth_method=auth,
            client_kind=kind,
        )
    )
    await db.db.execute(
        "UPDATE activity_log SET created_at = ? WHERE id = (SELECT MAX(id) FROM activity_log)",
        (at,),
    )
    await db.db.commit()


async def _ready_doc(db, n: int, *, pid=A_UUID, ready=True, created: str | None = None):
    doc = await db.insert_document(
        make_doc(
            file_id=f"file_ob_{n}",
            filename=LEGACY_NAME,
            document_date=date(2027, 4, 12),
            gdrive_id=f"synth-ob-{n}" if ready else None,
        ),
        patient_id=pid,
    )
    await db.save_ocr_page(doc.id, 1, "synthetic page text", "synthetic-ocr")
    created = created or _at(3)
    await db.db.execute("UPDATE documents SET created_at = ? WHERE id = ?", (created, doc.id))
    await db.db.commit()
    return doc


def _step(state: dict, code: str) -> dict:
    return next(s for s in state["steps"] if s["code"] == code)


# ── onboarding.state ──────────────────────────────────────────────────────


async def test_fresh_patient_starts_at_sign_in(odb):
    st = await onboarding.state(odb, A_UUID)
    assert [s["code"] for s in st["steps"]] == [*onboarding.STEPS, *onboarding.OPTIONAL_STEPS]
    assert st["next"] == "signed_in" and (st["done_count"], st["total"]) == (0, 5)
    assert all(not s["done"] and s["first_at"] is None for s in st["steps"])
    assert _step(st, "signal_connected")["optional"] is True
    # the dashboard route passes viewer_signed_in: the caregiver IS signed in
    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    assert _step(st, "signed_in")["done"] is True and st["next"] == "documents_in"
    assert st["done_count"] == 1


async def test_sign_in_comes_from_the_session_counter_or_the_wizard_consent(odb):
    await odb.bump_usage_daily(patient_id=A_UUID, day=_at(2)[:10], signal="session")
    await odb.db.execute(
        "UPDATE usage_daily SET created_at = ? WHERE signal = 'session'", (_at(2, 9, 30),)
    )
    await odb.db.execute(
        "INSERT INTO patient_consents (patient_id, consent_version, consented_at, kind, is_admin) "
        "VALUES (?, 'v', ?, 'wizard', 0)",
        (A_UUID, _at(1, 8)),
    )
    await odb.db.commit()
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "signed_in") == {
        "code": "signed_in",
        "done": True,
        "first_at": _at(1, 8),
        "optional": False,
    }
    # an admin creating the patient is no sign-in of its caregiver
    other = await onboarding.state(odb, B_UUID)
    await odb.db.execute(
        "INSERT INTO patient_consents (patient_id, consent_version, kind, is_admin) "
        "VALUES (?, 'v', 'wizard', 1)",
        (B_UUID,),
    )
    await odb.db.commit()
    assert _step(other, "signed_in")["done"] is False
    assert _step(await onboarding.state(odb, B_UUID), "signed_in")["done"] is False


async def test_documents_ready_and_parity_with_the_document_matrix(odb):
    uploaded = _at(3)
    pending = await _ready_doc(odb, 1, ready=False, created=uploaded)
    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    assert _step(st, "documents_in")["done"] is True
    assert _step(st, "documents_in")["first_at"] == uploaded
    assert _step(st, "documents_in")["drive_connected"] is False
    assert _step(st, "first_ready")["done"] is False and st["next"] == "first_ready"
    matrix = await _build_document_matrix(odb, patient_id=A_UUID)
    assert matrix["summary"]["ready"] == 0  # the same document_stage rule

    ready_at = _at(5, 11)
    await _ready_doc(odb, 2, created=ready_at)
    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    matrix = await _build_document_matrix(odb, patient_id=A_UUID)
    assert matrix["summary"]["ready"] == 1
    assert _step(st, "first_ready") == {
        "code": "first_ready",
        "done": True,
        "first_at": ready_at,
        "optional": False,
    }
    assert st["next"] == "ai_connected" and st["done_count"] == 3
    # a soft-deleted document is no evidence
    await odb.db.execute("UPDATE documents SET deleted_at = ?", (_at(29),))
    await odb.db.commit()
    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    assert not _step(st, "documents_in")["done"] and not _step(st, "first_ready")["done"]
    assert pending.id  # the row stays (soft delete)


async def test_first_ready_pages_through_documents(odb, monkeypatch):
    monkeypatch.setattr(onboarding, "DOCUMENT_PAGE", 2)
    for n in range(5):
        await _ready_doc(odb, 10 + n, ready=False, created=_at(n + 1))
    await _ready_doc(odb, 20, created=_at(8, 10))
    calls = []
    real = odb.onboarding_document_page

    async def counted(**kw):
        calls.append(kw.get("after"))
        return await real(**kw)

    monkeypatch.setattr(odb, "onboarding_document_page", counted)
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "first_ready")["done"] is True
    assert _step(st, "first_ready")["first_at"] == _at(8, 10)
    assert len(calls) == 3 and calls[0] is None  # keyset pages, oldest first


async def test_a_trial_held_file_counts_once_read(odb):
    await odb.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-sender-hash-1172', 'welcome', ?)",
        (A_UUID, _at(29)),
    )
    await odb.db.commit()
    doc = await odb.insert_document(
        make_doc(file_id="holding:synthetic-1172", filename="scan-1172.pdf"), patient_id=A_UUID
    )
    meta = {"holding": {"extract": "pending"}}
    await odb.update_structured_metadata(doc.id, json.dumps(meta))
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "documents_in")["done"] and not _step(st, "first_ready")["done"]
    meta = {"holding": {"extract": "done", "extracted_at": _at(10, 7)}}
    await odb.update_structured_metadata(doc.id, json.dumps(meta))
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "first_ready")["first_at"] == _at(10, 7)


async def test_an_upload_or_the_inbox_counts_before_a_row_exists(odb, monkeypatch):
    await odb.bump_usage_daily(patient_id=A_UUID, day=_at(4)[:10], signal="upload_file")
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "documents_in")["done"] is True
    monkeypatch.setattr(
        "oncofiles.tools.curated.inbox_snapshot",
        lambda pid: [{"modified": _at(6, 12)}] if pid == B_UUID else [],
    )
    st = await onboarding.state(odb, B_UUID)
    assert _step(st, "documents_in")["first_at"] == _at(6, 12)


async def test_ai_connected_lists_the_oauth_clients_and_first_question(odb):
    await _log(odb, at=_at(11, 18), tool="whoami", kind="claude")
    await _log(odb, at=_at(12, 9), tool="search_documents", kind="chatgpt")
    # operator traffic and other patients never count
    await _log(odb, at=_at(1, 8), tool="search_documents", auth="static_bearer",
               kind="bearer")  # fmt: skip
    await _log(odb, at=_at(1, 8), tool="fact_series", pid=B_UUID)
    st = await onboarding.state(odb, A_UUID)
    ai = _step(st, "ai_connected")
    assert ai["done"] and ai["first_at"] == _at(11, 18)
    assert ai["ai_clients"] == ["claude", "chatgpt"]
    assert ai["ai_clients_since"] == {
        "claude": _at(11, 18),
        "chatgpt": _at(12, 9),
    }
    # whoami is a setup call: the first QUESTION is the later search
    assert _step(st, "first_question")["first_at"] == _at(12, 9)


async def test_first_question_from_the_dashboard_chat(odb):
    await _log(odb, at=_at(14, 10), tool="chat_turn", agent="chat",
               auth="dashboard_session", kind="")  # fmt: skip
    await _log(odb, at=_at(13, 10), tool="chat_turn", agent="chat-scorecard",
               auth="scorecard", kind="")  # fmt: skip
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "first_question")["first_at"] == _at(14, 10)
    assert _step(st, "ai_connected")["done"] is False  # a chat turn is not an MCP client


async def test_state_carries_codes_and_instants_only(odb):
    await _ready_doc(odb, 1)
    await _log(odb, at=_at(11, 18), tool="search_documents")
    blob = json.dumps(await onboarding.state(odb, A_UUID))
    for leak in (LEGACY_NAME, A_EMAIL, "ob1172-a", "Jana", "synth-ob-1"):
        assert leak not in blob, leak
    for value in re.findall(r'"first_at": "([^"]+)"', blob):
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value)


async def test_next_step_never_raises():
    broken = MagicMock()
    broken.onboarding_instants = AsyncMock(side_effect=RuntimeError("synthetic"))
    assert await onboarding.next_step(broken, A_UUID) is None


# ── GET /api/onboarding ───────────────────────────────────────────────────


def _request(db: Database, patient_id: str | None = None) -> MagicMock:
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    return request


@contextmanager
def _caller(email: str | None, *, bearer: bool = False, admin: bool = False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=None if bearer else unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


async def test_caregiver_gets_the_checklist_and_the_trial_block(odb):
    with _caller(A_EMAIL):
        resp = await server.api_onboarding(_request(odb, A_UUID))
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    body = json.loads(resp.body)
    assert set(body) == {"steps", "next", "done_count", "total", "trial"}
    assert _step(body, "signed_in")["done"] is True  # the caller is signed in
    assert body["trial"] == {"trial": False}
    with _caller(A_EMAIL):  # no patient named: the caller's own
        assert (await server.api_onboarding(_request(odb))).status_code == 200


@pytest.mark.parametrize("requested", [B_UUID, "ob1172-b", "no-such-patient-1172"])
async def test_foreign_and_unknown_patients_are_the_same_404(odb, requested):
    with _caller(A_EMAIL):
        resp = await server.api_onboarding(_request(odb, requested))
    assert resp.status_code == 404 and json.loads(resp.body) == {"error": "not_found"}


async def test_admin_read_only_view_and_operator_bearer_are_refused(odb):
    with _caller(ADMIN_EMAIL, admin=True):
        resp = await server.api_onboarding(_request(odb, A_UUID))
    assert resp.status_code == 403 and json.loads(resp.body)["error"] == "read_only"
    with _caller(None, bearer=True):
        resp = await server.api_onboarding(_request(odb, A_UUID))
    assert resp.status_code == 403 and json.loads(resp.body)["error"] == "read_only"


async def test_unauthenticated_is_refused(odb):
    with _caller(None):
        resp = await server.api_onboarding(_request(odb, A_UUID))
    assert resp.status_code == 401


async def test_trial_status_route_is_unchanged_and_shares_the_payload(odb):
    await odb.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-sender-hash-1172b', 'welcome', ?)",
        (A_UUID, _at(30000)),  # far in the future: the trial is running
    )
    await odb.db.commit()
    with _caller(A_EMAIL):
        status = json.loads((await server.api_trial_status(_request(odb, A_UUID))).body)
        board = json.loads((await server.api_onboarding(_request(odb, A_UUID))).body)
    assert status["trial"] is True and board["trial"] == status


# ── demo twin ─────────────────────────────────────────────────────────────


async def test_demo_twin_has_the_shape_of_the_route(odb):
    demo = demo_dashboard.build([], "0.0.0-test")["onboarding"]
    with _caller(A_EMAIL):
        real = json.loads((await server.api_onboarding(_request(odb, A_UUID))).body)
    assert set(demo) == set(real)
    assert [s["code"] for s in demo["steps"]] == [s["code"] for s in real["steps"]]
    for d, r in zip(demo["steps"], real["steps"], strict=True):
        assert set(d) == set(r), d["code"]
    assert demo["next"] == "first_question" and demo["done_count"] == 4
    assert all(s["first_at"] is None or s["first_at"] >= "2027" for s in demo["steps"])
    assert "if (path === '/api/onboarding') return d.onboarding;" in JS


# ── dashboard: static locks ───────────────────────────────────────────────


def _js_fn(name: str) -> str:
    start = re.search(rf"\n    (?:async )?function {re.escape(name)}\(", JS)
    assert start, name
    end = JS.find("\n    }\n", start.start())
    return JS[start.start() : end]


def test_card_markup_generalises_the_trial_card():
    card = HTML[HTML.index('id="onboarding-card"') : HTML.index("<!-- #1023: chat over")]
    assert 'class="panel onboarding-card" id="onboarding-card" hidden' in HTML
    assert 'data-sk="Prvé kroky" data-en="First steps"' in card
    assert 'id="trial-card"' in card and 'id="trial-drive-btn"' in card  # #950 lines inside
    assert 'data-action="toggleOnboarding"' in card and 'aria-expanded="true"' in card
    assert 'aria-controls="onboarding-body"' in card
    # #1645: what waits for the person, then the checklist, then the documents
    assert (
        HTML.index('id="waiting-section"')
        < HTML.index('id="onboarding-card"')
        < HTML.index('id="docs-title"')
    )


def test_refresh_loads_the_checklist_and_hides_it_for_admins():
    refresh = _js_fn("refresh")
    assert "await loadOnboarding();" in refresh and "loadTrialStatus" not in JS
    assert refresh.index("loadInboundAddress") < refresh.index("loadOnboarding")
    load = _js_fn("loadOnboarding")
    assert "if (isAdminMode || (!DEMO && !currentPatientId)) { hideOnboardingCard(); return; }" in (
        load
    )
    assert "apiFetch('/api/onboarding')" in load
    assert "if (isAdminMode) hideOnboardingCard();" in _js_fn("updateAdminMode")
    assert "hideOnboardingCard();" in _js_fn("clearAllPatientData")


def test_every_action_the_card_builds_has_a_function():
    block = _card_block()
    actions = set(re.findall(r"onboardingButton\([^;]*?'(\w+)', ", block))
    assert actions == {
        "showGdriveSetup",
        "onboardingSendByEmail",
        "onboardingUpload",
        "showShareModal",
        "onboardingAsk",
    }
    for name in actions | {"toggleOnboarding"}:
        assert re.search(rf"function {name}\(", JS), name
    # the demo explains the Drive connection instead of starting it
    assert "showGdriveSetup: 1" in JS


def test_card_uses_no_html_sinks_and_guards_storage():
    block = _card_block()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in block
    assert "try { return JSON.parse(localStorage.getItem(ONBOARDING_KEY)" in block
    assert "try { localStorage.setItem(ONBOARDING_KEY" in block


def test_state_marks_are_shapes():
    assert ".step-mark.done {" in CSS and ".step-mark.next {" in CSS
    nxt = CSS[CSS.index(".step-mark.next {") :].split("}")[0]
    assert "border-radius: 50%" in nxt and "background: transparent" in nxt  # a ring
    assert ".onboarding-step.is-next {" in CSS


def test_connect_modal_guides_have_our_own_illustrations():
    modal = HTML[HTML.index('id="share-overlay"') : HTML.index('id="share-token-box"')
                 if 'id="share-token-box"' in HTML else HTML.index("share-token-box")]  # fmt: skip
    shots = re.findall(r'<img src="/guide/([a-z-]+\.svg)"', modal)
    # ChatGPT is "coming soon" (#1645 U-002): no steps, no picture
    assert shots == ["connect-claude.svg", "connect-code.svg"]
    # #1645 U-046: the Slovak page shows the Slovak address and name
    twins = {s.replace(".svg", "-sk.svg") for s in shots}
    assert set(shots) | twins <= server._GUIDE_FILES
    assert 'id="share-connected"' in modal
    assert "renderShareConnected();" in _js_fn("showShareModal")
    for tab in ("claude-ai", "claude-code"):
        body = modal[modal.index(f'id="share-tab-{tab}"') :]
        body = body[: body.index("</ol>")]
        assert body.count("<li ") >= 2, tab  # numbered steps
        assert body.count("data-sk=") == body.count("data-en=")
    full = HTML[HTML.index('id="share-overlay"') :]
    chatgpt = full[full.index('id="share-tab-chatgpt"') : full.index("hideShareModal")]
    assert "<ol" not in chatgpt and "Developer mode" not in modal
    assert 'data-en="ChatGPT (coming soon)"' in modal
    assert "claude mcp add --transport http ' + mcpName()" in _js_fn("updateShareInstructions")


@pytest.mark.parametrize("name", sorted(server._GUIDE_FILES))
def test_guide_illustrations_are_inert_and_self_contained(name):
    text = (SRC / "guide" / name).read_text(encoding="utf-8")
    low = text.lower()
    for bad in ("<script", "javascript:", "href", "url(", "@import", "<image", "<foreignobject"):
        assert bad not in low, (name, bad)
    assert not re.search(r"\son[a-z]+\s*=", low), name  # no event handler attribute
    for url in re.findall(r"https?://[^\s\"'<]+", text):
        own = (
            "https://zdravomat.sk/mcp" if name.endswith("-sk.svg") else "https://oncofiles.com/mcp"
        )
        assert url in ("http://www.w3.org/2000/svg", own), url


async def test_guide_route_serves_only_the_allowlist():
    req = MagicMock()
    req.path_params = {"name": "connect-claude.svg"}
    resp = await server.guide_asset(req)
    assert resp.status_code == 200 and resp.media_type == "image/svg+xml"
    assert resp.body.startswith(b"<svg")
    for name in ("../dashboard.js", "connect-claude.svg/..", "missing.svg", ""):
        req.path_params = {"name": name}
        assert (await server.guide_asset(req)).status_code == 404, name


# ── dashboard: the card in a fake DOM (node) ──────────────────────────────


def _card_block() -> str:
    start = JS.index("    // ── First steps (#1172")
    return JS[start : JS.index("    // Google caps an unverified OAuth client")]


_FAKE_DOM = r"""
function El(tag, id) {
  this.tagName = tag.toUpperCase(); this.id = id || ''; this.children = [];
  this.attrs = {}; this.className = ''; this._text = ''; this.hidden = false;
}
El.prototype.appendChild = function (c) { this.children.push(c); return c; };
El.prototype.removeChild = function (c) { this.children.splice(this.children.indexOf(c), 1); };
Object.defineProperty(El.prototype, 'firstChild', {
  get: function () { return this.children[0] || null; }
});
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.getAttribute = function (k) { return k in this.attrs ? this.attrs[k] : null; };
Object.defineProperty(El.prototype, 'textContent', {
  get: function () {
    return this._text + this.children.map(function (c) { return c.textContent; }).join('');
  },
  set: function (v) { this._text = String(v); this.children = []; }
});
var ids = {};
['onboarding-card', 'onboarding-steps', 'onboarding-progress', 'onboarding-next',
 'onboarding-body', 'onboarding-toggle', 'trial-card', 'trial-days', 'trial-step-docs',
 'trial-step-docs-mark', 'trial-step-drive-mark', 'trial-drive-btn', 'share-connected'
].forEach(function (id) { ids[id] = new El('div', id); });
ids['onboarding-card'].hidden = true; ids['trial-card'].hidden = true;
var document = { createElement: function (t) { return new El(t); },
  getElementById: function (id) { return ids[id] || null; } };
var store = {};
var storageBroken = false;
var localStorage = {
  getItem: function (k) {
    if (storageBroken) throw new Error('blocked');
    return k in store ? store[k] : null;
  },
  setItem: function (k, v) { if (storageBroken) throw new Error('blocked'); store[k] = String(v); }
};
var dashLang = 'sk', isAdminMode = false, DEMO = false, chatEnabled = false;
var inboundData = null, currentPatientId = 'pid-a';
function clearEl(el) { while (el.firstChild) el.removeChild(el.firstChild); }
function syncDrivePrompt() {} function copyInboundAddress() {} function openUploadPanel() {}
function dump(e) { return { tag: e.tagName, cls: e.className, text: e._text, hidden: e.hidden,
  attrs: e.attrs, children: e.children.map(dump) }; }
function out() {
  return { card: dump(ids['onboarding-card']), steps: dump(ids['onboarding-steps']),
    progress: ids['onboarding-progress'].textContent, next: dump(ids['onboarding-next']),
    body: ids['onboarding-body'].hidden, trial: ids['trial-card'].hidden,
    toggle: ids['onboarding-toggle'].attrs, store: store,
    connected: dump(ids['share-connected']) };
}
"""


def _set_i18n_src() -> str:
    return textwrap.dedent(_js_fn("setI18n")) + "\n}\n"


DONE_AT = _at(18, 12)  # midday, so the local day is the same in every time zone
DONE_SK = _sk_day(DONE_AT)


def _state(next_code, done_codes, **extra) -> dict:
    steps = []
    for code in onboarding.STEPS:
        s = {"code": code, "done": code in done_codes, "optional": False,
             "first_at": DONE_AT if code in done_codes else None}  # fmt: skip
        if code == "documents_in":
            s["drive_connected"] = extra.get("drive_connected", False)
        if code == "ai_connected":
            s["ai_clients"] = extra.get("ai_clients", [])
            s["ai_clients_since"] = {k: DONE_AT for k in s["ai_clients"]}
        steps.append(s)
    steps.append({"code": "signal_connected", "done": False, "first_at": None, "optional": True})
    return {"steps": steps, "next": next_code, "done_count": len(done_codes), "total": 5,
            "trial": extra.get("trial", {"trial": False})}  # fmt: skip


def _run(script: str) -> dict:
    src = _FAKE_DOM + js_dates() + _set_i18n_src() + textwrap.dedent(_card_block()) + script
    res = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _render(state: dict, pre: str = "", post: str = "") -> dict:
    return _run(
        pre + f"\nrenderOnboarding({json.dumps(state)});" + post
        + "\nprocess.stdout.write(JSON.stringify(out()));"
    )  # fmt: skip


def _li(tree: dict, code: str) -> dict:
    return next(c for c in tree["steps"]["children"] if c["attrs"]["data-step"] == code)


def _texts(node: dict) -> list[str]:
    found = [node["text"]] if node["text"] else []
    for c in node["children"]:
        found += _texts(c)
    return found


def _find(node: dict, cls: str) -> dict | None:
    """The first node (depth first) whose class list holds ``cls``."""
    if cls in node["cls"].split():
        return node
    for c in node["children"]:
        hit = _find(c, cls)
        if hit is not None:
            return hit
    return None


def _actions(node: dict) -> list[str]:
    found = [node["attrs"]["data-action"]] if "data-action" in node["attrs"] else []
    for c in node["children"]:
        found += _actions(c)
    return found


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@needs_node
def test_card_shows_progress_the_next_step_as_a_ring_and_its_action():
    tree = _render(_state("ai_connected", {"signed_in", "documents_in", "first_ready"}))
    # #1645 U-037: the finished steps are one line; the sign-in is not a step to count
    assert tree["card"]["hidden"] is False and tree["progress"] == "Hotové: 2 z 4"
    lis = tree["steps"]["children"]
    assert [li["attrs"]["data-step"] for li in lis] == ["ai_connected"]
    nxt = _li(tree, "ai_connected")
    assert _find(nxt, "step-mark")["cls"] == "step-mark next"
    assert _find(nxt, "onboarding-step-state")["text"] == "Ďalší krok"
    assert nxt["cls"] == "onboarding-step is-next" and nxt["attrs"]["aria-current"] == "step"
    assert _actions(nxt) == ["showShareModal"]
    assert _find(nxt, "onboarding-step-help") is not None  # the next step explains itself
    title = _find(nxt, "onboarding-step-title")
    assert title["attrs"]["data-en"] == "Connect your AI assistant, for example Claude"


@needs_node
def test_with_the_chat_on_the_assistant_is_an_extra_and_never_counted():
    state = _state("first_ready", {"signed_in", "documents_in"})
    next(s for s in state["steps"] if s["code"] == "ai_connected")["optional"] = True
    tree = _render(state)
    assert tree["progress"] == "Hotové: 1 z 3"
    lis = tree["steps"]["children"]
    assert [li["attrs"]["data-step"] for li in lis] == ["first_ready", "ai_connected"]
    ai = _li(tree, "ai_connected")
    assert "aria-current" not in ai["attrs"] and _actions(ai) == ["showShareModal"]
    assert _find(ai, "onboarding-step-title")["attrs"]["data-en"].endswith("(optional)")
    assert _find(ai, "btn-primary") is None  # one coral action at most


async def test_state_makes_the_assistant_optional_only_with_the_chat(db):
    plain = await onboarding.state(db, PRIMARY_TEST_UUID, viewer_signed_in=True)
    chat = await onboarding.state(db, PRIMARY_TEST_UUID, viewer_signed_in=True, chat_available=True)

    def step(out):
        return next(s for s in out["steps"] if s["code"] == "ai_connected")

    assert step(plain)["optional"] is False and step(chat)["optional"] is True
    assert chat["total"] == plain["total"] - 1


@needs_node
def test_documents_step_offers_drive_e_mail_and_upload():
    state = _state("documents_in", {"signed_in"})
    tree = _render(state, pre="inboundData = { address: 'x@docs.example.test' };")
    assert _actions(_li(tree, "documents_in")) == [
        "showGdriveSetup", "onboardingSendByEmail", "onboardingUpload"]  # fmt: skip
    # Drive already connected and no document address: upload only, and primary
    tree = _render(_state("documents_in", {"signed_in"}, drive_connected=True))
    li = _li(tree, "documents_in")
    assert _actions(li) == ["onboardingUpload"]
    (button,) = _find(li, "onboarding-step-actions")["children"]
    assert button["cls"] == "btn btn-primary"


@needs_node
def test_first_question_points_to_the_chat_or_explains_claude():
    done = {"signed_in", "documents_in", "first_ready", "ai_connected"}
    tree = _render(_state("first_question", done))
    li = _li(tree, "first_question")
    assert _actions(li) == []
    assert any("V Claude sa opýtajte" in t for t in _texts(li))
    tree = _render(_state("first_question", done), pre="chatEnabled = true;")
    assert _actions(_li(tree, "first_question")) == ["onboardingAsk"]


@needs_node
def test_connected_clients_in_the_card_and_the_modal():
    done = {"signed_in", "documents_in", "first_ready", "ai_connected"}
    tree = _render(
        _state("first_question", done, ai_clients=["claude", "chatgpt"]),
        post="\nrenderShareConnected();",
    )
    # a finished step is no row of the card any more; the dialog lists the clients
    assert [li["attrs"]["data-step"] for li in tree["steps"]["children"]] == ["first_question"]
    modal = tree["connected"]
    assert [m["children"][1]["text"] for m in modal["children"]] == [
        f"Pripojené (Claude.ai, {DONE_SK})",
        f"Pripojené (ChatGPT, {DONE_SK})",
    ]
    assert modal["hidden"] is False and len(modal["children"]) == 2
    first = modal["children"][0]
    mark, text = first["children"]
    assert mark["cls"] == "state-mark ready"  # a shape next to the text
    assert text["attrs"]["data-en"].startswith("Connected (Claude.ai, ")


@needs_node
def test_everything_done_hides_the_card_unless_a_trial_waits():
    tree = _render(_state(None, set(onboarding.STEPS)))
    assert tree["card"]["hidden"] is True
    trial = {"trial": True, "days_left": 12, "documents": 3, "reading": 0, "drive_connected": False,
             "converted": False}  # fmt: skip
    tree = _render(_state(None, set(onboarding.STEPS), trial=trial))
    assert tree["card"]["hidden"] is False and tree["trial"] is False
    tree = _render(_state("documents_in", {"signed_in"}, trial=trial))
    assert tree["trial"] is False  # the trial lines live inside the card


@needs_node
def test_collapse_is_remembered_until_a_step_goes_back():
    state = _state("first_ready", {"signed_in", "documents_in"})
    tree = _render(state, post="\ntoggleOnboarding();")
    assert tree["body"] is True and tree["next"]["hidden"] is False
    assert tree["toggle"]["aria-expanded"] == "false"
    assert json.loads(tree["store"]["oncofiles_onboarding_collapsed"]) == {"pid-a": 2}
    # the next load with the same progress stays collapsed
    remembered = "store['oncofiles_onboarding_collapsed'] = JSON.stringify({'pid-a': 2});"
    tree = _render(state, pre=remembered)
    assert (
        tree["body"] is True
        and tree["next"]["text"] == "Ďalší krok: Počkajte, kým prečítame prvý dokument"
    )
    # a step that is no longer done opens it again and forgets the collapse
    regressed = _state("documents_in", {"signed_in"})
    tree = _render(regressed, pre=remembered)
    assert tree["body"] is False and tree["toggle"]["aria-expanded"] == "true"
    assert json.loads(tree["store"]["oncofiles_onboarding_collapsed"]) == {}


@needs_node
def test_blocked_storage_never_breaks_the_card():
    tree = _render(
        _state("first_ready", {"signed_in", "documents_in"}),
        pre="storageBroken = true;",
        post="\ntoggleOnboarding();",
    )
    assert tree["card"]["hidden"] is False and tree["body"] is True  # this page only


# ── welcome e-mail: the next step (#1136) ─────────────────────────────────


@pytest.mark.parametrize("lang", lifecycle_mail.LANGS)
def test_welcome_puts_the_steps_in_order_without_a_separate_next_step_line(lang):
    """Unslop U-010 (approved copy, issue #1645): the welcome itself starts
    with the action (sign in), then how documents get in, then where to ask,
    so the separate "your next step" line of #1172 is gone."""
    ctx = lifecycle_mail.MailContext(recipient="r@example.test", next_step="ai_connected")
    text = lifecycle_mail.render("welcome", lang, ctx).text
    assert (
        text
        == lifecycle_mail.render(
            "welcome", lang, lifecycle_mail.MailContext(recipient="r@example.test")
        ).text
    )
    assert "next step" not in text.lower() and "ďalší krok" not in text.lower()
    sign_in = "Prihlásiť sa cez Google" if lang == "sk" else "Sign in with Google:"
    documents = "prvé dokumenty" if lang == "sk" else "first documents"
    assert text.index(sign_in) < text.index(documents)


async def test_welcome_uses_the_same_next_step_as_the_card(odb, monkeypatch):
    sent = {}

    async def fake_send(db, target, kind, ctx, *, window_s):
        sent["ctx"] = ctx
        return "sent"

    async def eligible(db, pid):
        return lifecycle_mail._Target(pid, A_EMAIL, "en")

    monkeypatch.setattr(lifecycle_mail, "_eligible", eligible)
    monkeypatch.setattr(lifecycle_mail, "_send", fake_send)
    await odb.db.execute(
        "INSERT INTO patient_consents (patient_id, consent_version, kind, is_admin) "
        "VALUES (?, 'v', 'wizard', 0)",
        (A_UUID,),
    )
    await odb.db.commit()
    await _ready_doc(odb, 1, ready=False)
    assert await lifecycle_mail.send_welcome(odb, A_UUID) == "sent"
    card = await onboarding.state(odb, A_UUID)
    assert sent["ctx"].next_step == card["next"] == "first_ready"


async def test_patient_token_call_counts_as_ai_connected(odb):
    """Maintainer decision 2026-12-06: Claude Desktop / Claude Code with the
    patient's own token completes ai_connected; the operator bearer does not."""
    from oncofiles import onboarding

    await _log(odb, at=_at(3), tool="search_documents", auth="static_bearer", kind="bearer")
    st = await onboarding.state(odb, A_UUID)
    assert not _step(st, "ai_connected")["done"]
    await _log(odb, at=_at(4), tool="search_documents", auth="patient_bearer", kind="bearer")
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "ai_connected")["done"]
