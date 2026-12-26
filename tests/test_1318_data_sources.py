"""#1318: the dashboard "Data sources" card (Drive, Gmail, Calendar), its
per-source consent step, and the optional First steps code ``source_connected``.

* ``onboarding.state``: ``source_connected`` is optional (never counted, never
  ``next``), done while a Gmail label or a calendar is chosen, not done again
  once the caregiver chose nothing.
* The card reads only the ACL'd routes of #1316 / #1317 (the patient's own
  caregiver; an admin's read-only view is 403, a foreign patient 404).
* Demo twins have the shape of the real routes; every write is in
  ``DEMO_BLOCKED_ACTIONS``.
* Static locks: SK/EN attributes, the data-action dispatcher (no inline
  handlers), no HTML sinks, no log of a label or calendar name.
* The card in a node fake DOM: "coming soon" while the switch is off, the
  connect button opens the consent step, Google only after the checkbox.

Synthetic only: invented e-mails (example.test), ids and dates in 2027.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import demo_dashboard, onboarding, server
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")

A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-000000001318"
A_SLUG, B_SLUG = "src1318-a", "src1318-b"
A_EMAIL, B_EMAIL = "carer-a-1318@example.test", "carer-b-1318@example.test"
ADMIN_EMAIL = "admin-1318@example.test"
CAL = "zdravie-1318@group.calendar.example.test"


@pytest.fixture
async def sdb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        (A_SLUG, A_EMAIL, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, B_SLUG, "Bea Synthetic", B_EMAIL),
    )
    await db.db.commit()
    return db


def _step(state: dict, code: str) -> dict:
    return next(s for s in state["steps"] if s["code"] == code)


# ── onboarding: the optional step ─────────────────────────────────────────


def test_source_connected_is_optional_and_never_required():
    assert "source_connected" in onboarding.OPTIONAL_STEPS
    assert "source_connected" not in onboarding.STEPS
    assert onboarding.SOURCE_CODES == ("gmail", "calendar")


async def test_no_source_is_not_done_and_not_next(sdb):
    st = await onboarding.state(sdb, A)
    src = _step(st, "source_connected")
    assert src == {
        "code": "source_connected",
        "done": False,
        "first_at": None,
        "optional": True,
        "sources": [],
    }
    assert st["next"] != "source_connected" and st["total"] == len(onboarding.STEPS)


async def test_a_gmail_label_or_a_calendar_makes_it_done_and_never_counts(sdb):
    before = await onboarding.state(sdb, A)
    await sdb.set_gmail_import_label(patient_id=A, label_id="Label_1318", updated_by_hash=None)
    st = await onboarding.state(sdb, A)
    src = _step(st, "source_connected")
    assert src["done"] is True and src["sources"] == ["gmail"] and src["first_at"]
    assert st["done_count"] == before["done_count"] and st["total"] == before["total"]
    assert st["next"] == before["next"]

    await sdb.set_calendar_selection(patient_id=A, calendar_ids=[CAL])
    src = _step(await onboarding.state(sdb, A), "source_connected")
    assert src["sources"] == ["gmail", "calendar"]

    # another patient's choice never counts here
    assert _step(await onboarding.state(sdb, B), "source_connected")["done"] is False


async def test_choosing_nothing_makes_it_not_done_again(sdb):
    await sdb.set_calendar_selection(patient_id=A, calendar_ids=[CAL])
    assert _step(await onboarding.state(sdb, A), "source_connected")["sources"] == ["calendar"]
    await sdb.set_calendar_selection(patient_id=A, calendar_ids=[])
    await sdb.set_gmail_import_label(patient_id=A, label_id=None, updated_by_hash=None)
    src = _step(await onboarding.state(sdb, A), "source_connected")
    assert src["done"] is False and src["sources"] == [] and src["first_at"] is None


# ── the routes the card reads: the #867 ACL and the #921 write refusal ────


def _request(db, patient_id):
    request = MagicMock()
    request.query_params = {"patient_id": patient_id}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", "host": "example.test"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value={})
    return request


@contextmanager
def _caller(email, *, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


@pytest.mark.parametrize(
    ("email", "admin", "status"),
    [
        (B_EMAIL, False, 404),  # another patient's caregiver: the one not-found answer
        (ADMIN_EMAIL, True, 403),  # an admin's read-only view: the card is hidden
    ],
)
async def test_card_routes_answer_only_the_caregiver(sdb, monkeypatch, email, admin, status):
    monkeypatch.setattr("oncofiles.config.GMAIL_CALENDAR_ENABLED", True)
    with _caller(email, admin=admin):
        cal = await server.api_calendar_calendars(_request(sdb, A_SLUG))
        gmail = await server.api_gmail_labels(_request(sdb, A_SLUG))
    assert cal.status_code == status and gmail.status_code == status


async def test_feature_off_calendar_says_disabled_and_gmail_is_unknown(sdb, monkeypatch):
    monkeypatch.setattr("oncofiles.config.GMAIL_CALENDAR_ENABLED", False)
    with _caller(A_EMAIL):
        cal = await server.api_calendar_calendars(_request(sdb, A_SLUG))
        assert cal.status_code == 200 and json.loads(cal.body) == {"enabled": False}
        with pytest.raises(Exception) as err:
            await server.api_gmail_labels(_request(sdb, A_SLUG))
    assert getattr(err.value, "status_code", None) == 404
    # the card asks Gmail only after the Calendar route said enabled
    load = _js_fn("loadSources")
    assert load.index("'/api/calendar/calendars'") < load.index("'/api/gmail/labels'")
    assert "var gmail = enabled ? await sourcesGet('/api/gmail/labels') : null;" in load


# ── demo twins ─────────────────────────────────────────────────────────────


def test_demo_twins_have_the_shape_of_the_routes():
    d = demo_dashboard.build([], "0.0.0-test", features=demo_dashboard.ALL_FEATURES_ON)
    labels = d["gmail_labels"]
    assert set(labels) == {"labels", "selected", "selected_missing", "import"}
    assert set(labels["import"]) == {
        "initial_done_at",
        "last_ok_at",
        "messages_imported",
        "files_filed",
    }
    assert labels["selected"] in {lb["id"] for lb in labels["labels"]}
    cal = d["calendar_calendars"]
    assert set(cal) == {
        "enabled",
        "max_chosen",
        "chosen",
        "connected",
        "calendars",
        "chosen_not_listed",
    }
    from oncofiles import calendar_import

    assert cal["max_chosen"] == calendar_import.MAX_CHOSEN
    for c in cal["calendars"]:
        assert set(c) == {"id", "name", "primary", "access_role", "chosen"}
        assert c["id"].endswith("example.test")
    chosen = {c["id"] for c in cal["calendars"] if c["chosen"]}
    assert chosen == {c["id"] for c in cal["chosen"]}
    assert all(
        v is None or v >= "2027"
        for v in re.findall(r'"(\d{4}-\d\d-\d\dT[^"]+)"', json.dumps([labels, cal]))
    )
    assert "if (path === '/api/gmail/labels') return d.gmail_labels;" in JS
    assert "if (path === '/api/calendar/calendars') return d.calendar_calendars;" in JS
    step = _step(d["onboarding"], "source_connected")
    assert step["optional"] is True and step["sources"] == ["gmail", "calendar"]


def test_every_write_is_blocked_in_the_demo():
    blocked = JS[JS.index("var DEMO_BLOCKED_ACTIONS = {") : JS.index("window._dispatch =")]
    for name in (
        "sourceConsentContinue",
        "saveGmailLabel",
        "stopGmailLabel",
        "saveCalendarSelection",
        "stopCalendarSelection",
    ):
        assert f"{name}: 1" in blocked, name
    # the demo reads the twins and never fetches a source route
    assert "if (DEMO) {" in _js_fn("sourcesGet")


# ── static locks: markup, i18n, dispatcher ────────────────────────────────


def _card_html() -> str:
    start = HTML.index('id="sources-card"')
    return HTML[start : HTML.index("</section>", start)]


def _block() -> str:
    start = JS.index("    // ── Data sources (#1318)")
    return JS[start : JS.index("    // ── First steps (#1172")]


def _js_fn(name: str) -> str:
    start = re.search(rf"\n    (?:async )?function {re.escape(name)}\(", JS)
    assert start, name
    end = JS.find("\n    }\n", start.start())
    return JS[start.start() : end]


def test_card_markup_is_hidden_bilingual_and_handler_free():
    card = _card_html()
    assert 'class="panel sources-card" id="sources-card" hidden' in HTML
    assert 'data-sk="Zdroje dát" data-en="Data sources"' in card
    assert re.search(r"\son[a-z]+=", card) is None  # CSP script-src-attr 'none'
    # every element with visible text carries both languages
    for m in re.finditer(r"<(h2|h3|p|label|button)\b([^>]*)>([^<]+)<", card):
        attrs = m.group(2)
        assert "data-sk=" in attrs and "data-en=" in attrs, m.group(1)
    for name in re.findall(r'data-(?:action|change)="(\w+)', card):
        assert re.search(rf"function {name}\(", JS), name
    assert 'data-action="sourceConsentContinue" disabled' in card  # only after the checkbox
    assert "[hidden] { display: none !important; }" in CSS


def test_block_uses_no_html_sinks_and_every_action_has_a_function():
    block = _block()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in block
    # the action argument of every sourceButton(...) call: 'name' or 'name|' + kind
    actions = set(re.findall(r"sourceButton\([^,\[]*?,[^,\[]*?,\s*'(\w+)", block))
    assert actions == {
        "startSourceConsent",
        "showGdriveSetup",
        "saveGmailLabel",
        "stopGmailLabel",
        "saveCalendarSelection",
        "stopCalendarSelection",
    }
    for name in actions:
        assert re.search(rf"function {name}\(", JS), name
    assert "console." not in block  # nothing about a label or calendar is logged
    # every text the block writes goes through setI18n (both languages); the
    # user's own label / calendar name is the same text in both, except an
    # invented demo label, which has an English twin (demoEn, #1591)
    assert block.count(".textContent = ") == 0
    assert "setI18n(o, String(lb.name), demoEn(lb.name));" in block
    assert "setI18n(lab, String(cal.name), demoEn(cal.name));" in block


def test_refresh_admin_mode_and_patient_switch_hide_or_load_the_card():
    assert "await loadSources();" in _js_fn("refresh")
    assert "if (isAdminMode || (!DEMO && !currentPatientId)) { hideSourcesCard(); return; }" in (
        _js_fn("loadSources")
    )
    assert "hideSourcesCard();" in _js_fn("updateAdminMode")
    assert "hideSourcesCard();" in _js_fn("clearAllPatientData")


def test_consent_goes_to_google_only_through_the_existing_oauth_start():
    go = _js_fn("sourceConsentContinue")
    assert "!check.checked" in go
    assert "window.open('/oauth/authorize/' + kind + '?patient_id='" in go
    assert "SOURCE_KINDS[kind]" in go
    # the consent text names what is read, where it goes and that it stays local
    block = _block()
    for word in ("jedným štítkom", "one label", "cloudovej AI", "cloud AI", "návštevy", "visits"):
        assert word in block, word


# ── the card in a fake DOM (node) ─────────────────────────────────────────

_FAKE_DOM = r"""
function El(tag, id) {
  this.tagName = tag.toUpperCase(); this.id = id || ''; this.children = [];
  this.attrs = {}; this.className = ''; this._text = ''; this.hidden = false;
  this.checked = false; this.disabled = false; this.value = ''; this.selected = false;
  var self = this;
  this.classList = { add: function (c) { self.className += ' ' + c; },
    remove: function (c) { self.className = self.className.replace(' ' + c, ''); } };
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
['sources-card', 'sources-list', 'sources-consent', 'sources-consent-text',
 'sources-consent-google', 'sources-consent-check', 'sources-consent-go', 'sources-status'
].forEach(function (id) { ids[id] = new El('div', id); });
ids['sources-card'].hidden = true; ids['sources-consent'].hidden = true;
ids['sources-consent-go'].disabled = true;
function walk(e, id) {
  if (e.id === id) return e;
  for (var i = 0; i < e.children.length; i++) { var h = walk(e.children[i], id); if (h) return h; }
  return null;
}
var document = { createElement: function (t) { return new El(t); },
  getElementById: function (id) { return ids[id] || walk(ids['sources-list'], id); } };
var opened = [];
var window = { open: function (u, t) { opened.push([u, t]); }, _lastStatus: null };
var dashLang = 'sk', isAdminMode = false, DEMO = false, currentPatientId = 'pid-a';
function clearEl(el) { while (el.firstChild) el.removeChild(el.firstChild); }
function stateMark(kind) { var m = new El('span'); m.className = 'state-mark ' + kind; return m; }
function fmtDateTime(v) { return 'T(' + v + ')'; }
function timeBoth(v) { return [fmtDateTime(v), fmtDateTime(v)]; }
var rowState = null;
function driveConnected() { return !!(window._lastStatus && window._lastStatus.google_services
  && window._lastStatus.google_services.drive); }
function setRowState(card, sk, en) { rowState = [card, sk, en]; }
function loc(o, k) { return o[k]; }
function demoEn(t) { return String(t == null ? '' : t); }
function logout() {}
function dump(e) { return { tag: e.tagName, id: e.id, cls: e.className, text: e._text,
  hidden: e.hidden, checked: e.checked, disabled: e.disabled, attrs: e.attrs,
  children: e.children.map(dump) }; }
function out() {
  return { card: ids['sources-card'].hidden, list: dump(ids['sources-list']),
    consent: dump(ids['sources-consent']), text: dump(ids['sources-consent-text']),
    go: ids['sources-consent-go'].disabled, status: dump(ids['sources-status']),
    opened: opened };
}
"""


def _run(script: str) -> dict:
    set_i18n = textwrap.dedent(_js_fn("setI18n")) + "\n}\n"
    src = _FAKE_DOM + set_i18n + textwrap.dedent(_block()) + script
    src += "\nprocess.stdout.write(JSON.stringify(out()));"
    res = subprocess.run(["node", "-e", src], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _rows(tree: dict) -> dict[str, dict]:
    return {r["attrs"]["data-source"]: r for r in tree["list"]["children"]}


def _texts(node: dict) -> list[str]:
    found = [node["text"]] if node["text"] else []
    for c in node["children"]:
        found += _texts(c)
    return found


def _actions(node: dict) -> list[str]:
    found = [node["attrs"]["data-action"]] if "data-action" in node["attrs"] else []
    for c in node["children"]:
        found += _actions(c)
    return found


def _i18n_ok(node: dict) -> bool:
    """Every text node either carries both languages or is a user's own name."""
    ok = True
    if node["text"] and node["tag"] not in ("OPTION",) and node["attrs"].get("for") is None:
        ok = "data-sk" in node["attrs"] and "data-en" in node["attrs"]
    return ok and all(_i18n_ok(c) for c in node["children"])


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

DEMO = demo_dashboard.build([], "0.0.0-test", features=demo_dashboard.ALL_FEATURES_ON)
DRIVE_ON = {"google_services": {"drive": True, "folder_id": "synth-1318", "folder_name": "Zdravie"}}


def _with(data: dict) -> str:
    return "\nsourcesData = " + json.dumps(data) + ";\nrenderSources();"


@needs_node
def test_feature_off_renders_only_drive():
    tree = _run(
        f"\nwindow._lastStatus = {json.dumps(DRIVE_ON)};"
        + _with(
            {
                "enabled": False,
                "calendar": {"status": 200, "data": {"enabled": False}},
                "gmail": None,
            }
        )  # fmt: skip
    )
    assert tree["card"] is False
    rows = _rows(tree)
    # #1645 U-042: a switched-off source is no row at all
    assert list(rows) == ["drive"]
    assert "Pripojené" in _texts(rows["drive"])
    assert _i18n_ok(tree["list"])


@needs_node
def test_connected_sources_show_the_choice_counts_and_stop():
    tree = _run(
        f"\nwindow._lastStatus = {json.dumps(DRIVE_ON)};"
        + _with(
            {
                "enabled": True,
                "calendar": {"status": 200, "data": DEMO["calendar_calendars"]},
                "gmail": {"status": 200, "data": DEMO["gmail_labels"]},
            }
        )  # fmt: skip
    )
    rows = _rows(tree)
    gmail, cal = rows["gmail"], rows["calendar"]
    assert "Číta sa" in _texts(gmail) and "Číta sa" in _texts(cal)
    assert _actions(gmail) == ["saveGmailLabel", "stopGmailLabel"]
    assert _actions(cal) == ["saveCalendarSelection", "stopCalendarSelection"]
    assert any("e-mailov: 12, uložených príloh: 9" in t for t in _texts(gmail))
    assert any("Vybrané kalendáre: 1" in t for t in _texts(cal))
    assert _i18n_ok(tree["list"])


@needs_node
def test_not_connected_offers_connect_through_the_consent_step():
    tree = _run(
        "\nwindow._lastStatus = {google_services: {}};"
        + _with(
            {
                "enabled": True,
                "calendar": {
                    "status": 200,
                    "data": {
                        "enabled": True,
                        "max_chosen": 20,
                        "chosen": [],
                        "connected": False,
                        "code": "calendar_not_granted",
                    },
                },
                "gmail": {"status": 409, "data": {"error": "gmail_not_connected"}},
            }
        )  # fmt: skip
    )
    rows = _rows(tree)
    # #1645 U-049: the one "Connect Google Drive" is the row of "Waiting for you"
    assert _actions(rows["drive"]) == []
    assert _actions(rows["gmail"]) == ["startSourceConsent|gmail"]
    assert _actions(rows["calendar"]) == ["startSourceConsent|calendar"]
    assert tree["consent"]["hidden"] is True


@needs_node
def test_reauth_and_network_codes_get_their_own_lines():
    tree = _run(
        _with(
            {
                "enabled": True,
                "calendar": {"status": 503, "data": {"error": "network_unavailable"}},
                "gmail": {"status": 409, "data": {"error": "needs_reauth"}},
            }
        )  # fmt: skip
    )
    rows = _rows(tree)
    assert "Treba pripojiť znova" in _texts(rows["gmail"])
    assert _actions(rows["gmail"]) == ["startSourceConsent|gmail"]
    assert "Nedostupné" in _texts(rows["calendar"]) and _actions(rows["calendar"]) == []


@needs_node
def test_google_opens_only_after_the_checkbox():
    data = {"enabled": True, "calendar": {"status": 200, "data": DEMO["calendar_calendars"]},
            "gmail": {"status": 409, "data": {"error": "gmail_not_connected"}}}  # fmt: skip
    tree = _run(
        _with(data)
        + "\nstartSourceConsent('gmail');"
        + "\nsourceConsentContinue();"  # not checked yet: nothing happens
        + "\nvar early = opened.length;"
        + "\nids['sources-consent-check'].checked = true;"
        + "\nsourceConsentChecked(ids['sources-consent-check']);"
        + "\nif (early !== 0 || ids['sources-consent-go'].disabled) throw new Error('gate');"
        + "\nsourceConsentContinue();"
    )
    assert tree["opened"] == [["/oauth/authorize/gmail?patient_id=pid-a", "_blank"]]
    assert tree["consent"]["hidden"] is True  # closed after going to Google
    assert "štítkom" in tree["text"]["text"] and "one label" in tree["text"]["attrs"]["data-en"]
    assert tree["status"]["hidden"] is False


@needs_node
def test_consent_refuses_an_unknown_source_and_the_read_only_view():
    data = {"enabled": True, "calendar": {"status": 200, "data": DEMO["calendar_calendars"]},
            "gmail": {"status": 200, "data": DEMO["gmail_labels"]}}  # fmt: skip
    tree = _run(_with(data) + "\nstartSourceConsent('drive');\nisAdminMode = true;"
                "\nstartSourceConsent('gmail');")  # fmt: skip
    assert tree["consent"]["hidden"] is True and tree["opened"] == []
