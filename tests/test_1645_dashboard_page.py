"""#1645 WP7: the page order, the list state in the URL, the settings anchors,
what waits for the person, the event log and the "More" menu."""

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

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _fn(name: str) -> str:
    m = re.search(rf"\n    (?:async )?function {re.escape(name)}\(", JS)
    assert m, name
    return JS[m.start() : JS.index("\n    }\n", m.start()) + 7]


def _node(script: str):
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _var(name: str) -> str:
    start = JS.index(f"    var {name} = ")
    return JS[start : JS.index(";\n", start) + 2]


# ── the page ──


def test_page_order_waiting_steps_documents_chat_visit_activity_settings():
    order = [HTML.index(f'id="{i}"') for i in (
        "waiting-section", "patient-content", "onboarding-card", "docs-section", "chat-card",
        "visit-section", "activity-section", "settings", "mail-pref")]  # fmt: skip
    assert order == sorted(order)


PAGES = ("docs", "chat", "brief", "exercise", "genetics")


def test_every_part_of_the_page_is_a_tab_in_the_header():
    """Nothing is below the document list any more: the chat and the brief
    were not found there (maintainer 2027-01-02)."""
    header = HTML[HTML.index("<header") : HTML.index("</header>")]
    tabs = re.findall(r'id="page-tab-(\w+)" role="tab" aria-controls="([^"]+)"', header)
    assert tuple(k for k, _ in tabs) == PAGES
    for key, panel in tabs:
        assert HTML.count(f'id="{panel}"') == 1, key
        assert f'data-action="showPage|{key}"' in header
    assert HTML.count('role="tab" aria-controls="visit-panel') == 3, "one level of tabs"
    css = (SRC / "dashboard.css").read_text(encoding="utf-8")
    rule = css[css.index('#page-body:not([data-page="docs"])') :][:260]
    for ident in ("waiting-section", "onboarding-card", "docs-section", "activity-section"):
        assert f"#{ident}" in rule
    assert "#settings" not in rule, "the settings stay below every part"


@needs_node
def test_one_part_is_shown_and_a_missing_one_falls_back_to_the_documents():
    got = _node(
        """
var DEMO = false, ADMIN_PAGE = false, written = 0, scrolled = [];
function hasActivePatient() { return true; }
function writeViewHash() { written += 1; }
var window = { scrollY: 700, scrollTo: function (x, y) { scrolled.push(y); window.scrollY = y; } };
function El(hidden) { this.hidden = hidden; this.a = {}; }
El.prototype.setAttribute = function (k, v) { this.a[k] = v; };
var ids = { 'chat-card': new El(false), 'visit-brief-card': new El(false),
  'exercise-card': new El(true), 'genetics-card': new El(true), 'page-tabs': new El(true),
  'page-body': new El(false), 'visit-section': new El(true) };
['docs', 'chat', 'brief', 'exercise', 'genetics'].forEach(function (k) {
  ids['page-tab-' + k] = new El(true);
});
['brief', 'exercise', 'genetics'].forEach(function (k) { ids['visit-panel-' + k] = new El(true); });
var document = { getElementById: function (id) { return ids[id] || null; } };
"""
        + "var pageWanted = 'docs', pageShown = 'docs', pageScroll = {};"
        + _var("PAGE_TABS")
        + "".join(_fn(f) for f in ("parsePageHash", "syncPageTabs", "showPage"))
        + """
var out = [];
function snap() {
  out.push([pageShown, ids['page-body'].a['data-page'], ids['visit-section'].hidden,
    ids['visit-panel-brief'].hidden, ids['page-tabs'].hidden, ids['page-tab-exercise'].hidden]);
}
syncPageTabs(); snap();
showPage('chat'); snap();
showPage('brief'); snap();
showPage('docs'); snap();
showPage('exercise'); snap();
ids['exercise-card'].hidden = false; syncPageTabs(); snap();
ids['chat-card'].hidden = ids['visit-brief-card'].hidden = ids['exercise-card'].hidden = true;
syncPageTabs(); snap();
process.stdout.write(JSON.stringify([out, scrolled, parsePageHash('#chat'),
  parsePageHash('#settings'), parsePageHash('#constructor')]));
"""
    )
    shown, scrolled, chat, settings, odd = got
    assert shown == [
        ["docs", "docs", True, True, False, True],
        ["chat", "chat", True, True, False, True],
        ["brief", "brief", False, False, False, True],
        ["docs", "docs", True, True, False, True],
        ["docs", "docs", True, True, False, True],  # no exercise program yet
        ["exercise", "exercise", False, True, False, False],  # it has loaded
        ["docs", "docs", True, True, True, True],  # one part left: no tabs
    ]
    assert scrolled == [0, 0, 700], "the list is found where it was left"
    assert chat == "chat" and settings is None and odd is None


@needs_node
def test_a_conversation_that_no_longer_opens_says_so():
    got = _node(
        _fn("chatConvTitle")
        + """
process.stdout.write(JSON.stringify([chatConvTitle({ title: null, unreadable: true })[0],
  chatConvTitle({ title: 'Otázka' })[0], chatConvTitle({ title: null })[0]]));
"""
    )
    assert got == ["Tento rozhovor sa už nedá otvoriť", "Otázka", "Rozhovor bez názvu"]


def test_what_leads_to_another_part_opens_its_tab():
    assert "showPage('docs');" in _fn("showDocList") and "showPage('docs');" in _fn(
        "openUploadPanel"
    )
    assert "showPage('chat');" in _fn("onboardingAsk")
    assert "pageShown" in _fn("viewHash")


def test_settings_are_collapsed_and_hold_the_connections():
    tag = re.search(r'<details [^>]*id="settings"[^>]*>', HTML).group(0)
    assert " open" not in tag
    body = HTML[HTML.index('id="settings"') : HTML.index("<!--admin-page-->")]
    for card in ("inbound-card", "sources-card", "apple-health-card", "record-card", "members-card",
                 "keys-card", "assistants-card", "data-rights-card", "mail-pref"):  # fmt: skip
        assert f'id="{card}"' in body, card


def test_one_drive_prompt_and_one_connect_button_outside_the_steps():
    assert HTML.count('id="gdrive-connect-bar"') == 1
    page = HTML[HTML.index('id="page-body"') : HTML.index("<!--admin-page-->")]
    # the row, and the "later" line of a welcome@ trial (which hides the row)
    assert page.count('data-action="showGdriveSetup"') == 2
    assert HTML.index('id="trial-drive-btn"') > HTML.index('id="onboarding-card"')
    sync = _fn("syncDrivePrompt")
    assert "isAdminMode" in sync and "onboardingOffersDrive()" in sync


def test_the_forged_sender_warning_is_outside_the_disclosure():
    """#950: "claims to be from you" must be seen without opening anything."""
    card = HTML[HTML.index('id="quarantine-card"') :]
    assert card.index('id="quarantine-forged"') < card.index("<details")
    place = _fn("placeQuarantineCard")
    assert "it.reason === 'auth_failed'" in place and "quarantineWarning(" in place


def test_the_page_shows_at_once_and_never_stays_a_skeleton():
    show = _fn("showPageSkeleton")
    assert "setTimeout(revealPage, PAGE_REVEAL_MAX_MS)" in show
    refresh = _fn("refresh")
    for above in ("loadOnboarding();", "loadQuarantine();", "loadHealthFactsCard();"):
        assert refresh.index(above) < refresh.index("revealPage();"), above
    assert "revealPage();" in _fn("showNoPatientState")


# ── the state in the URL ──

_HASH_ENV = r"""
var out = [], ADMIN_PAGE = false, docFilter = 'all', docView = 'grid', sortCol = 'uploaded_at';
var sortAsc = false, search = { value: '' }, written = null;
var location = { pathname: '/dashboard', search: '' };
var history = { replaceState: function (a, b, url) { written = url; } };
var document = { getElementById: function (id) { return id === 'doc-search' ? search : null; } };
function syncFilterTiles() {} function updateDocViewControls() {} function syncSortHeaders() {}
function renderTable() {}
"""


def _hash_src() -> str:
    names = ("FILTER_TEXT", "DOC_SORT_COLS", "VIEW_HASH_Q_MAX")
    fns = ("parseViewHash", "viewHash", "writeViewHash", "applyViewHash")
    return (
        _HASH_ENV
        + "var pageShown = 'docs';"
        + "".join(_var(n) for n in names)
        + "".join(_fn(f) for f in fns)
    )


@needs_node
def test_list_state_survives_a_reload_through_the_hash():
    got = _node(
        _hash_src()
        + """
applyViewHash('#filter=attention&view=list&sort=filename&q=krvn%C3%BD%20obraz');
writeViewHash();
process.stdout.write(JSON.stringify([docFilter, docView, sortCol, sortAsc, search.value, written]));
"""
    )
    assert got[:5] == ["attention", "list", "filename", True, "krvný obraz"]
    assert got[5] == "/dashboard#filter=attention&view=list&sort=filename&q=krvn%C3%BD%20obraz"


@needs_node
def test_defaults_write_no_hash_and_bad_values_are_ignored():
    got = _node(
        _hash_src()
        + """
writeViewHash(); var clean = written;
var bad = ['#doc=12', '#settings', '#filter=__proto__', '#filter=toString', '#sort=evil',
           '#view=x', '#q=%E0%A4%A', ''].map(applyViewHash);
var long = parseViewHash('#q=' + new Array(500).join('a')).q.length;
process.stdout.write(JSON.stringify([clean, bad, docFilter, long]));
"""
    )
    assert got == ["/dashboard", [False] * 8, "all", 100]


def test_hash_state_is_written_by_every_control_and_cleared_on_a_patient_switch():
    for name in ("setDocFilter", "setDocView", "setSort", "searchDocs"):
        assert "writeViewHash();" in _fn(name), name
    assert 'data-input="searchDocs"' in HTML
    assert "setDocFilter('all');" in _fn("resetDocView")
    assert "setI18n(status, 'Zobrazené: '" in _fn("showDocList")
    assert re.search(r'id="docs-status"[^>]*aria-live="polite"', HTML)


# ── anchors of the mails ──


@needs_node
def test_mail_anchors_open_the_collapsed_section_at_their_card():
    got = _node(
        """
var scrolled = [];
function El(id, hidden) { this.id = id; this.hidden = hidden; this.open = false; }
El.prototype.scrollIntoView = function () { scrolled.push(this.id); };
var ids = { settings: new El('settings'), 'mail-pref': new El('mail-pref', false),
  'assistants-card': new El('assistants-card', true) };
var document = { getElementById: function (id) { return ids[id] || null; } };
"""
        + _var("SETTINGS_ANCHORS")
        + _fn("parseSettingsHash")
        + _fn("openSettingsAnchor")
        + """
var parsed = ['#mail-pref', '#assistants-card', '#settings', '#admin-area', '#filter=all', '']
  .map(parseSettingsHash);
openSettingsAnchor('mail-pref'); openSettingsAnchor('assistants-card');
process.stdout.write(JSON.stringify([parsed, scrolled, ids.settings.open]));
"""
    )
    assert got[0] == ["mail-pref", "assistants-card", "settings", None, None, None]
    # a card that is hidden (switched off, not this person's) falls back to the section
    assert got[1] == ["mail-pref", "settings"] and got[2] is True


def test_every_settings_anchor_exists_in_the_page():
    for anchor in re.findall(r"'([a-z-]+)'", _var("SETTINGS_ANCHORS")):
        assert f'id="{anchor}"' in HTML, anchor


# ── the event log ──


def _activity(events: list[dict]) -> list:
    return _node(
        "function fmtDate(at) { return String(at).slice(0, 10); }\n"
        + _var("ACTIVITY_ROWS")
        + _fn("skDocs")
        + _fn("activityRows")
        + _fn("activityText")
        + f"process.stdout.write(JSON.stringify(activityRows({json.dumps(events)})"
        + ".map(activityText)));"
    )


def _run(at: str, filed=0, review=0, status="ok", kind="curated_run") -> dict:
    return {"at": at, "kind": kind, "status": status,
            "counts": {"filed": filed, "review": review}}  # fmt: skip


@needs_node
def test_activity_is_at_most_three_plain_lines_per_day():
    rows = _activity([
        _run("2027-04-13T19:05:00"),  # nothing new: no line
        _run("2027-04-13T10:00:00", filed=1),
        _run("2027-04-13T08:00:00", filed=1),
        _run("2027-04-10T08:00:00", review=1),
        _run("2027-04-07T08:00:00", filed=5),
        _run("2027-04-01T08:00:00", filed=1),
        {"at": "2027-04-05T08:00:00", "kind": "text_reread", "status": "ok", "counts": {}},
    ])  # fmt: skip
    assert rows == [
        ["2027-04-13, zaradené 2 dokumenty", "2027-04-13, 2 documents filed"],
        ["2027-04-10, na vaše potvrdenie čaká 1 dokument",
         "2027-04-10, 1 document waiting for your review"],
        ["2027-04-07, zaradených 5 dokumentov", "2027-04-07, 5 documents filed"],
    ]  # fmt: skip


@needs_node
def test_activity_names_an_interrupted_run_only_while_nothing_ran_after_it():
    stopped = _run("2027-04-12T08:00:00", status="interrupted")
    assert "interrupted" in _activity([stopped])[0][1]
    assert _activity([_run("2027-04-13T08:00:00"), stopped]) == []
    assert _activity([]) == []


# ── report a problem ──


def test_report_dialog_is_only_the_support_address():
    block = JS[JS.index("var bugOverlay = ") :][:700]
    assert "getElementById('bug-mail').focus()" in block and "fetch(" not in block
    assert HTML.count('data-action="openBugReport"') == 2  # the menu and the footer
    assert "bug-fab" not in HTML + JS


# ── WP9: people with access, Apple Health ──


@needs_node
def test_invitation_language_follows_the_page_until_the_person_picks_one():
    script = (
        "var sel = {value: 'sk', dataset: {}};"
        "var document = {getElementById: function () { return sel; }}; var dashLang = 'en';"
        + _fn("syncMemberLang")
        + _fn("pickMemberLang")
        + "var got = []; syncMemberLang(); got.push(sel.value);"
        "dashLang = 'sk'; syncMemberLang(); got.push(sel.value);"
        "sel.value = 'en'; pickMemberLang(sel); syncMemberLang(); got.push(sel.value);"
        "process.stdout.write(JSON.stringify(got));"
    )
    assert _node(script) == ["en", "sk", "en"]
    assert "syncMemberLang();" in _fn("setDashLang")


def test_a_members_ai_access_is_a_checkbox_with_its_disclosure():
    render = _fn("renderMembers")
    assert "aiBox.type = 'checkbox'" in render
    assert "aiBox.setAttribute('aria-describedby', 'member-ai-note')" in render
    assert "'AI asistent povolený', 'AI assistant allowed'" in render
    # a refused change puts the box back: it never shows an access nobody has
    assert "btn.checked = !allowed" in _fn("toggleMemberAi")
    assert '<details id="links-block" class="links-block" hidden>' in HTML


def test_apple_health_has_one_switch_and_shows_the_rest_only_while_on():
    card = HTML[HTML.index('id="apple-health-card"') :]
    card = card[: card.index("</section>")]
    on = card.index('<div id="ah-on" hidden>')
    assert card.index('id="ah-enabled"') < on
    for later in ("ah-token-btn", "ah-upload-btn", "ah-disconnect-btn", "ah-metrics", "ah-ask"):
        assert card.index(f'id="{later}"') > on, later
    render = _fn("renderAppleHealth")
    assert "on.hidden = !data.enabled" in render
    # the chat is named only to somebody who has it
    assert "ask.hidden = !(data.last_import_at && (chatEnabled || DEMO))" in render


def test_a_link_to_a_filtered_list_moves_to_the_list_once():
    """A mail links to #filter=attention: the list comes into view, not on a reload."""
    pending = _fn("openPendingSettings")
    assert "if (listPending) { listPending = false; showDocList(); }" in pending
    assert "listPending = !!(parseViewHash(location.hash) || {}).filter && !pageReloaded();" in JS
    assert "=== 'reload'" in _fn("pageReloaded")


def test_guide_illustrations_come_from_a_fixed_list_of_existing_files():
    """The image address is never built from an attribute of the page."""
    assert "'/guide/' +" not in JS
    names = set(re.findall(r"'/guide/([a-z-]+\.svg)'", JS))
    assert names and all((SRC / "guide" / name).is_file() for name in names)
    for key in re.findall(r'data-guide="([a-z-]+)"', HTML):
        assert f"'{key}': ['/guide/{key}-sk.svg', '/guide/{key}.svg']" in JS, key


# ── an invited person ──


@needs_node
def test_an_invitation_comes_before_the_new_patient_dialog():
    got = _node(
        """
var DEMO = false, patientsCache = [], opened = 0, FIRST_VISIT_KEY = 'k';
var onboardingStatus = { mode: 'open', allowed: true };
var sessionStorage = { getItem: function () { return null; }, setItem: function () {} };
var offers = { hidden: false };
var document = { getElementById: function (id) { return id === 'offers-card' ? offers : null; } };
function showOnboarding() { opened += 1; }
"""
        + _fn("maybeStartFirstVisit")
        + """
maybeStartFirstVisit(); var withOffer = opened;
offers.hidden = true; maybeStartFirstVisit();
process.stdout.write(JSON.stringify([withOffer, opened]));
"""
    )
    assert got == [0, 1]


@needs_node
def test_an_accepted_record_opens_at_once():
    got = _node(
        """
var offersArmed = '7:accept', shown = [], sharedPatientIds = new Set(['old']);
var select = { value: '' };
var document = { getElementById: function () { return select; } };
function offersStatus() {} function loadOffers() {} function logout() {}
async function loadPatients() { sharedPatientIds = new Set(['old', 'new']); }
function switchPatient(id) { shown.push(id); }
async function fetch() { return { ok: true, status: 200 }; }
"""
        + _fn("decideOffer")
        + """
decideOffer('7', 'accept', null).then(function () {
  process.stdout.write(JSON.stringify([shown, select.value]));
});
"""
    )
    assert got == [["new"], "new"]


@needs_node
def test_the_ai_button_follows_the_record_shown():
    """Own record: offered. A record shared with me: only when its owner allowed
    my assistant (#1217). No record: never."""
    got = _node(
        """
var content = { hidden: false }, bar = { hidden: false }, menu = { hidden: false };
var isSharedMode, currentPatientId;
var patientsCache = [{ patient_id: 'own' }, { patient_id: 'no', ai_connector: false },
                     { patient_id: 'yes', ai_connector: true }, { patient_id: 'old' }];
var document = { getElementById: function () { return content; },
                 querySelectorAll: function () { return [bar, menu]; } };
"""
        + _fn("syncConnectButtons")
        + """
function look(id, shared) {
  currentPatientId = id; isSharedMode = shared; syncConnectButtons();
  return [bar.hidden, menu.hidden];
}
var out = [look('own', false), look('no', true), look('yes', true), look('old', true)];
content.hidden = true;
out.push(look('own', false));
process.stdout.write(JSON.stringify(out));
"""
    )
    assert [bar for bar, _ in got] == [False, True, False, True, True]
    assert all(bar == menu for bar, menu in got)
