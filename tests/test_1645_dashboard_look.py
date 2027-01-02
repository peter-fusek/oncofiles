"""#1645 WP11: one set of parts for the dashboard. The allowlists here may only
shrink: a new size, button or box needs a reason, not one more exception."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

from tests.dash_js import JS, SRC, js_dates, js_fn

HTML = (SRC / "dashboard.html").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def _node(script: str):
    res = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=20,
        env={**os.environ, "TZ": "Europe/Bratislava"},
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _settings() -> str:
    start = HTML.index('<details class="settings-section" id="settings">')
    return HTML[start : HTML.index("<!--/app-only-->", HTML.index('id="mail-pref"', start))]


# ── one button, one toggle, five sizes ──


def test_there_is_one_button_with_three_looks():
    used = set()
    for group in re.findall(r'class="([^"]*)"', HTML) + re.findall(r"className = '([^']*)'", JS):
        used.update(c for c in group.split() if re.search(r"(^|-)btn($|-)", c))
    # seg-btn is a segment of the one toggle; the others only name a place
    assert used <= {
        "btn", "btn-primary", "btn-icon", "btn-svg", "seg-btn", "sort-btn", "thumb-btn",
        "connect-btn", "quarantine-thumb-btn",
    }  # fmt: skip
    for gone in ("copy-btn", "share-btn", "btn-small", "btn-secondary", "refresh-btn", "view-btn-"):
        assert f".{gone}" not in CSS, gone
    # every button says what it is to a form: never a submit by accident
    for tag in re.findall(r"<button\b[^>]*>", _settings()):
        assert 'type="button"' in tag, tag


SIZES_OUTSIDE_THE_SCALE = {
    "1rem !important",  # touch fields: 16 px, so iOS does not zoom
    "0.625rem",  # the sort arrow
    "0.75rem",  # the raw trace of an answer
    "1.0625rem",  # the lead of the sign-in screen
    "1.25rem", "1.5rem", "2.5rem",  # the logo; the page title on a phone
    "1.625rem", "2rem",  # the number of a tile
    "7px",  # the badge drawn into a file mark
    "9pt", "10pt",  # print
    "inherit",
}  # fmt: skip


def test_font_sizes_come_from_the_scale():
    sizes = set(re.findall(r"font-size: ([^;}]+)", CSS))
    for font in re.findall(r"\bfont: ([^;}]+)", CSS):
        m = re.search(r"(var\(--fs-\w+\)|clamp\([^)]*\)|[\d.]+(?:rem|px))", font)
        sizes.add(m.group(1) if m else "inherit")
    tokens = {f"var(--fs-{t})" for t in ("meta", "body", "head", "title", "page")}
    extra = {s.strip() for s in sizes} - tokens - SIZES_OUTSIDE_THE_SCALE
    assert {s for s in extra if not s.startswith("clamp(")} == set()
    for token in ("meta", "body", "head", "title", "page"):
        assert re.search(rf"--fs-{token}: [\d.]+rem;", CSS), token


def test_no_inline_styles():
    assert "style=" not in re.sub(r"<!--.*?-->", "", HTML, flags=re.S)
    assert ".style.display" not in JS and "cssText" not in JS
    # what is left is measured: the height or width of a bar, the scrollbar gap
    left = set(re.findall(r"(\w+)\.style\.(\w+) =", JS))
    assert left == {
        ("bar", "height"),
        ("bar", "width"),
        ("seg", "height"),
        ("body", "paddingRight"),
    }


def test_arming_a_button_moves_nothing():
    """Both labels are reserved in the button's own box, so it neither grows nor
    shrinks under the pointer and the second click hits it; one function arms."""
    label = re.search(r"var ARMED_LABEL = \['([^']+)', '([^']+)'\];", JS)
    assert label
    assert f".btn[data-armable]::after {{ display: block; height: 0; overflow: hidden; "\
        f"visibility: hidden; content: '{label.group(2)}'; }}" in CSS  # fmt: skip
    assert f"html[lang=\"sk\"] .btn[data-armable]::after {{ content: '{label.group(1)}'; }}" in CSS
    # and the other way round: an armed button keeps the room of its own label
    assert ".btn.armed::before {" in CSS and "content: attr(data-rest); }" in CSS
    arm = js_fn("armButton")
    assert arm.index("'data-rest', btn.textContent") < arm.index("classList.add('armed')")
    # the archive item of the menu is as wide as the menu, so it keeps its own sentence
    assert JS.count("classList.add('armed')") == 2
    assert "classList.add('armed')" in js_fn("armButton")
    armed_ids = re.findall(r'<button\b[^>]*\bid="([^"]+)"[^>]*\bdata-armable\b', HTML)
    assert {"inbound-rotate-btn", "drive-disconnect-btn", "assistants-revoke-all-btn"} <= set(
        armed_ids
    )


# ── settings: one surface, a row each ──


def test_settings_are_rows_that_open_on_demand():
    body = _settings()
    cards = re.findall(r'<section class="panel [^"]*" id="([^"]+)"(.*?)</section>', body, re.S)
    ids = [c for c, _ in cards]
    assert len(ids) >= 10 and len(set(ids)) == len(ids)
    for ident, inner in cards:
        first = re.search(r"\n <details>\n <summary><h3 id=\"([^\"]+)\"", inner)
        assert first, ident
        assert f'aria-labelledby="{first.group(1)}"' in inner, ident
        assert '<span class="set-state"></span></summary>' in inner, ident
    # no card of its own: a divider between rows, no frame, no tint
    rule = re.search(r"\.settings-body \.panel, [^{]*\{([^}]*)\}", CSS).group(1)
    assert "border: 0; border-top: 1px solid var(--rule)" in rule
    assert "border-radius: 0" in rule
    # the small print of the address is one list with every sentence kept
    notes = body[body.index('<ul class="note-list">') :]
    notes = notes[: notes.index("</ul>")]
    assert notes.count("<li ") == 4
    for part in ("terms of service", "blind copy (Bcc)", "part of your Gmail address"):
        assert part in notes, part


@needs_node
def test_an_anchor_opens_its_own_row_and_scrolls_to_it():
    anchors = re.search(r"var SETTINGS_ANCHORS = \[(.*?)\];", JS, re.S).group(1)
    got = _node(
        f"var ANCHORS = [{anchors}];"
        + """
var scrolled = [];
function El(id, hidden) { this.id = id; this.hidden = !!hidden; this.open = false;
  this.row = { open: false }; }
El.prototype.scrollIntoView = function () { scrolled.push(this.id); };
El.prototype.querySelector = function () { return this.row; };
var ids = {};
ANCHORS.forEach(function (id) { ids[id] = new El(id); });
var document = { getElementById: function (id) { return ids[id] || null; } };
"""
        + js_fn("openSettingsAnchor")
        + """
var out = Object.keys(ids).filter(function (id) { return id !== 'settings'; }).map(function (id) {
  ids.settings.open = false; scrolled = [];
  openSettingsAnchor(id);
  var opened = Object.keys(ids).filter(function (k) { return ids[k].row.open; });
  ids[id].row.open = false;
  return [id, ids.settings.open, opened, scrolled];
});
process.stdout.write(JSON.stringify(out));
"""
    )
    assert len(got) == 12
    for ident, section_open, opened, scrolled in got:
        assert section_open and opened == [ident] and scrolled == [ident], ident


# ── no box inside a box ──


def test_rows_inside_a_card_have_no_frame():
    for name in ("quarantine-mail", "exercise-item", "activity-row", "members-row", "source-row",
                 "artifacts-row", "curated-ops-card", "admin-row", "brief-section",
                 "doc-meta-section", "chat-convs", "genetics-item"):  # fmt: skip
        for rule in re.findall(rf"\n\s*[^\n{{]*\.{name}\b[^\n{{]*\{{([^}}]*)\}}", CSS):
            assert not re.search(r"\bborder: 1px|\bborder: 2px|border-left: [1-9]", rule), name
            assert "box-shadow" not in rule, name
    assert ".visit-section .panel" in CSS


# ── dates ──


@needs_node
def test_every_time_is_the_viewers_own_without_seconds_or_a_zone():
    got = _node(
        "var dashLang = 'en';\n"
        + js_dates()
        + """
process.stdout.write(JSON.stringify([
  fmtDate('2027-04-14'), fmtDate('2027-04-14', 'sk'), fmtDateTime('2027-04-14T08:12:00Z'),
  fmtDateTime('2027-04-14 08:12:00', 'sk'), timeBoth('2027-02-11T08:15:30Z'), dayBoth(null),
  fmtDate('2027-03')]));
"""
    )
    assert got == [
        "14 Apr 2027",
        "14. 4. 2027",
        "14 Apr 2027, 10:12",
        "14. 4. 2027, 10:12",
        ["11. 2. 2027, 09:15", "11 Feb 2027, 09:15"],
        ["–", "–"],
        "03/2027",
    ]


def test_no_text_names_a_zone_and_no_second_formatter():
    code = "\n".join(line for line in JS.splitlines() if not line.lstrip().startswith("//"))
    # the only mention left reads the server's own "daily HH:MM UTC" to convert it
    assert code.count("UTC") == code.count("setUTCHours") + 1
    assert "UTC" not in re.sub(r"<!--.*?-->", "", HTML, flags=re.S)
    assert ".replace('T', ' ')" not in js_fn("buildQuarantineMail") + js_fn("renderQuarantineLook")
    formatters = js_dates()
    for call in re.findall(r"[^\n]*\.toLocale(?:Date|Time)?String\([^\n]*", code):
        assert call.strip() in formatters or "next.toLocale" in call or "'t'" in call or (
            "service_sync" in call or "new Date(t).toLocaleTimeString" in call
        ), call  # fmt: skip


# ── landmarks, dialogs, the table, the menus ──


def test_the_page_has_one_main_and_a_skip_link_to_it():
    assert HTML.count("<main ") == 1 and '<main id="main" tabindex="-1">' in HTML
    page = HTML[HTML.index('id="dashboard"') :]
    first = re.search(r"<(?:a|button|input|select)\b[^>]*>[^<]*<", page).group(0)
    assert 'class="skip-link"' in first and 'data-action="skipToContent"' in first
    assert 'data-sk="Preskočiť na obsah" data-en="Skip to content"' in first
    assert "main.focus();" in js_fn("skipToContent")
    assert page.index("</header>") < page.index("<main ") < page.index("<footer")


def test_every_dialog_is_named_modal_and_can_be_closed():
    dialogs = re.findall(r'<div id="([\w-]+)" class="dialog[^"]*"([^>]*)>\s*<div([^>]*)>', HTML)
    assert {d for d, _, _ in dialogs} == {
        "bug-overlay",
        "onboarding-closed-overlay",
        "wizard-overlay",
        "share-overlay",
        "assistant-link-overlay",
    }
    for ident, outer, panel in dialogs:
        attrs = outer + panel
        assert 'role="dialog"' in attrs and 'aria-modal="true"' in attrs, ident
        assert re.search(r'aria-label(ledby)?="[^"]+"', attrs), ident
        start = HTML.index(f'id="{ident}"')
        nxt = [HTML.index(f'id="{d}"') for d, _, _ in dialogs if HTML.index(f'id="{d}"') > start]
        block = HTML[start : min(nxt) if nxt else len(HTML)]
        assert "dialog-close" in block and 'data-sk="Zavrieť" data-en="Close"' in block, ident
    opener = js_fn("openDialog")
    assert "dialogOpener = document.activeElement;" in opener and ".focus();" in opener
    assert "back.focus();" in js_fn("closeDialog")


def test_labels_for_a_screen_reader_are_translated():
    for tag in re.findall(r"<[a-z]+\b[^>]*\baria-label=\"[^\"]+\"[^>]*>", HTML):
        assert "data-sk-label=" in tag and "data-en-label=" in tag, tag[:200]


@needs_node
def test_two_documents_of_one_category_are_told_apart_by_their_date():
    script = (
        "var dashLang = 'en';\n" + js_dates() + js_fn("setI18n") + """
function El() { this.kids = []; this.attrs = {}; }
El.prototype.setAttribute = function (k, v) { this.attrs[k] = v; };
El.prototype.appendChild = function (c) { this.kids.push(c); return c; };
var document = { createElement: function () { return new El(); } };
var rows = { a: { date: '2027-04-12' }, b: { date: '2027-04-13' } };
function findDoc(id) { return rows[id] || null; }
""" + js_fn("chatCitationChip") + """
function text(id) { return chatCitationChip({ document_id: id, page: 1,
  doc_label: 'Laboratórne výsledky', doc_label_en: 'Lab results' }).kids[0].attrs['data-en']; }
process.stdout.write(JSON.stringify(['a', 'b', 'c'].map(text)));
"""
    )  # fmt: skip
    assert _node(script) == [
        "Lab results, 12 Apr 2027, p. 1",
        "Lab results, 13 Apr 2027, p. 1",
        "Lab results, p. 1",
    ]
    # a reopened conversation reads the date of the listed row
    assert "(doc ? doc.date : null)" in JS and "doc.document_date" not in JS


def test_a_conversation_is_deleted_from_its_row_menu():
    item = js_fn("chatConvItem")
    assert "rowMenu([act])" in item and "setAttribute('data-armable', '')" in item
    menu = js_fn("rowMenu")
    assert "'aria-expanded', 'false'" in menu and "'data-en-label', 'More'" in menu
    assert "shown.slice(0, CHAT_CONVS_SHOWN)" in js_fn("renderChatConversations")
    # nothing saved and nothing asked: no empty "Conversations" block
    assert "(chatHistoryOn && chatTurns.length)" in js_fn("renderChatConversations")
    assert "if (closeRowMenus(true)) return;" in JS  # Escape closes it and gives the focus back


def test_sign_in_screen_says_what_the_home_page_says():
    landing = (SRC / "landing.html").read_text(encoding="utf-8")
    sk, en = re.search(r'<h1 id="hero-title" data-sk="([^"]+)" data-en="([^"]+)"', landing).groups()
    assert f'<h1 class="gate-title" data-sk="{sk}" data-en="{en}">' in HTML
    assert "in seconds" not in HTML and "za pár sekúnd" not in HTML
