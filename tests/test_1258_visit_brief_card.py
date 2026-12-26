"""#1258 phase 2: the visit brief dashboard card, GET /api/visit-brief.

Locks: the #867 ACL (foreign and unknown are the same 404, an admin and the
operator read a named patient, a viewer of #1173 does not get the route), the
body equals the ``visit_brief`` tool's answer, a bad ``since`` is a 400 with
the tool's code, the demo twin's keys equal the real answer's, and the card's
script (no innerHTML, every data-action has its function, loaded only on
request, print clones the card) and markup (both languages), plus a node
render of the card from the demo twin.

Synthetic data only (the phase 1 fixture: invented values, dates 2031).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import demo_dashboard, server, sharing
from oncofiles.tools import visit_brief as vb
from tests.test_1258_visit_brief import B_SLUG, TODAY, A, seeded  # noqa: F401

A_SLUG = "brief-card-a"
A_EMAIL = "carer-brief-a@example.test"
ADMIN_EMAIL = "admin-brief@example.test"
SRC = Path(server.__file__).parent
FIRST_INVENTED_YEAR = 2027
OPERATOR = {"authorization": "Bearer synthetic-operator"}


@pytest.fixture(autouse=True)
def _bearer(monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1258")


@pytest.fixture
async def card(seeded):  # noqa: F811
    db = seeded
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        (A_SLUG, A_EMAIL, A),
    )
    await db.db.commit()
    return db


def _request(db, patient_id=None, *, query=None, headers=None) -> MagicMock:
    request = MagicMock()
    params = {"patient_id": patient_id} if patient_id is not None else {}
    params.update(query or {})
    request.query_params = params
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", **(headers or {})}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value={})
    return request


@contextmanager
def _caller(email, *, bearer=False, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=None if bearer else unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


async def _get(db, patient_id, *, query=None, headers=None, **who):
    with _caller(**who):
        return await server.api_visit_brief(_request(db, patient_id, query=query, headers=headers))


def _json(resp) -> dict:
    return json.loads(resp.body)


# ── GET ───────────────────────────────────────────────────────────────────


async def test_caregiver_reads_the_brief_like_the_tool(card):
    resp = await _get(card, A_SLUG, email=A_EMAIL)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    out = _json(resp)
    tool = await vb.build_brief(card, A, include_questions=True)
    assert out == json.loads(json.dumps(tool))
    assert out["since_source"] == "last_visit" and out["window_start"] == "2031-05-21"
    codes = {c["code"] for c in out["lab_values"]["codes"]}
    assert codes == {"HGB", "CEA"}
    assert out["imaging_conclusions"]["count"] == 1


async def test_since_argument_and_bad_since(card):
    out = _json(await _get(card, A_SLUG, query={"since": "2031-01-01"}, email=A_EMAIL))
    assert out["since_source"] == "argument" and out["window_start"] == "2031-01-01"
    bad = await _get(card, A_SLUG, query={"since": "1. 1. 2031"}, email=A_EMAIL)
    assert bad.status_code == 400 and _json(bad)["error"] == "invalid_since"


async def test_foreign_and_unknown_patients_are_the_same_404(card):
    foreign = await _get(card, B_SLUG, email=A_EMAIL)
    unknown = await _get(card, "no-such-patient", email=A_EMAIL)
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.body == unknown.body


async def test_admin_and_operator_read_a_named_patient(card):
    admin = await _get(card, A_SLUG, email=ADMIN_EMAIL, admin=True)
    assert admin.status_code == 200 and _json(admin)["lab_values"]["count"] == 2
    operator = await _get(card, A_SLUG, email=None, bearer=True, headers=OPERATOR)
    assert operator.status_code == 200


async def test_unauthenticated_is_401(card):
    assert (await _get(card, A_SLUG, email=None)).status_code == 401


def test_viewers_do_not_get_the_route():
    assert "/api/visit-brief" not in sharing.VIEWER_DASHBOARD_ROUTES
    assert "api_visit_brief" not in sharing.VIEWER_DASHBOARD_ROUTES


# ── demo twin ─────────────────────────────────────────────────────────────

# demo-only English twins of printed text (the real answer keeps it as printed)
TWIN_KEYS = {"title_en", "conclusion_en", "topic_en", "question_en", "institution_en"}


def _keys(demo: dict, real: dict, path: str = "") -> None:
    assert set(demo) - TWIN_KEYS == set(real), path


async def test_demo_twin_has_the_real_shape(card):
    real = _json(await _get(card, A_SLUG, email=A_EMAIL))
    demo = demo_dashboard._visit_brief_demo()
    _keys(demo, real)
    _keys(demo["last_visit"], real["last_visit"], "last_visit")
    for section in ("new_documents", "lab_values", "imaging_conclusions", "planned",
                    "needs_review"):  # fmt: skip
        _keys(demo[section], real[section], section)
    real_group = real["new_documents"]["by_category"][0]
    for group in demo["new_documents"]["by_category"]:
        _keys(group, real_group, "group")
        for doc in group["documents"]:
            _keys(doc, real_group["documents"][0], "document")
            assert set(doc["source_ref"]) == set(real_group["documents"][0]["source_ref"])
            assert doc["source_ref"]["dashboard_url"].startswith("https://oncofiles.com/demo#doc=")
    real_code = next(c for c in real["lab_values"]["codes"] if c["previous"])
    real_point = real_code["values"][0]
    for code in demo["lab_values"]["codes"]:
        _keys(code, real_code, "code")
        for p in code["values"] + ([code["previous"]] if code["previous"] else []):
            # a rule row carries no method marks; a printed unit says so
            assert set(p) - {"unit_source"} == set(real_point) - {"unit_source", "flag_note"}
            assert set(p["source_ref"]) == set(real_point["source_ref"])
    real_ct = real["imaging_conclusions"]["items"][0]
    for it in demo["imaging_conclusions"]["items"]:
        extra = set(it) - TWIN_KEYS - set(real_ct)
        assert not extra, extra
    assert demo["lab_values"]["codes"] and demo["my_questions"]
    assert all(q["status"] == "open" for q in demo["my_questions"])
    built = demo_dashboard.build([], "0.0.0")
    assert built["visit_brief"] == demo


def _iso_days(value):
    if isinstance(value, dict):
        for v in value.values():
            yield from _iso_days(v)
    elif isinstance(value, list):
        for v in value:
            yield from _iso_days(v)
    elif isinstance(value, str) and len(value) == len("yyyy-mm-dd"):
        try:
            yield date.fromisoformat(value)
        except ValueError:
            return


def test_demo_dates_are_invented():
    days = list(_iso_days(demo_dashboard._visit_brief_demo()))
    assert days and min(days).year >= FIRST_INVENTED_YEAR


# ── the card's script and markup ──────────────────────────────────────────


def _js_block() -> str:
    js = (SRC / "dashboard.js").read_text()
    start = js.index("// ── Visit brief (#1258)")
    end = js.index("// ── Consumer DNA test results (#1459", start)
    return js[start:end]


ACTIONS = ("loadVisitBrief", "printVisitBrief", "openBriefSource")


def test_script_uses_no_innerhtml_and_every_action_exists():
    block = _js_block()
    assert "innerHTML" not in block and "insertAdjacentHTML" not in block
    js = (SRC / "dashboard.js").read_text()
    html = (SRC / "dashboard.html").read_text()
    for name in ACTIONS:
        assert re.search(rf"(async )?function {name}\(", js), name
        assert name in block or name in html, name
    assert "path === '/api/visit-brief'" in js
    # loaded only on request: the refresh only syncs the card, never fetches it
    assert "syncVisitBrief();" in js
    assert "await loadVisitBrief" not in js
    # actions are reads: never blocked in the demo
    blocked = js[js.index("var DEMO_BLOCKED_ACTIONS = {") :]
    blocked = blocked[: blocked.index("};")]
    for name in ACTIONS:
        assert f"{name}: 1" not in blocked


def test_print_clones_the_card_and_the_stylesheet_prints_only_it():
    block = _js_block()
    printer = block[block.index("function printVisitBrief") :]
    assert "cloneNode(true)" in printer and "window.print()" in printer
    assert "afterprint" in printer and "fetch(" not in printer
    css = (SRC / "dashboard.css").read_text()
    media = css[css.index("body.print-brief > *:not(#brief-print)") - 200 :]
    assert "@page { size: A4" in media
    assert ".brief-source-text { display: inline !important; }" in media


def test_markup_has_both_languages():
    html = (SRC / "dashboard.html").read_text()
    start = html.index('id="visit-brief-card"')
    section = html[start : html.index("</section>", start)]
    assert 'data-sk="Pred návštevou lekára" data-en="Before a doctor\'s visit"' in section
    for tag in re.findall(r"<(?:h2|p|button|span)[^>]*>", section):
        if "brief-status" in tag:
            continue
        assert "data-sk=" in tag and "data-en=" in tag, tag


def test_no_judgement_words_in_the_card():
    block = _js_block().lower()
    for word in ("zhorš", "zlepš", "worse", "better", "improv", "alarm", "nebezpeč", "danger"):
        assert word not in block, word


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_card_renders_the_demo_brief():
    block = _js_block()
    demo = demo_dashboard._visit_brief_demo()
    script = (
        "var dashLang = 'sk'; var DEMO = true; var isSharedMode = false;"
        "var currentPatientId = 'x';"
        "function mk(tag) { return { tag: tag, children: [], attrs: {}, className: '',"
        "  hidden: false, textContent: '',"
        "  setAttribute: function (k, v) { this.attrs[k] = v; },"
        "  removeAttribute: function (k) { delete this.attrs[k]; },"
        "  appendChild: function (c) { this.children.push(c); return c; } }; }"
        "var nodes = { 'brief-body': mk('div'), 'brief-print-btn': mk('button'),"
        "  'brief-status': mk('p'), 'visit-brief-card': mk('section') };"
        "nodes['brief-body'].hidden = true; nodes['brief-print-btn'].hidden = true;"
        "var document = { createElement: mk,"
        "  createDocumentFragment: function () { return mk('#frag'); },"
        "  getElementById: function (id) { return nodes[id] || null; } };"
        "function setI18n(el, sk, en) { el.sk = sk; el.en = en; el.textContent = sk; return el; }"
        "function clearEl(el) { el.children = []; }"
        "function chatCurrentPatient() { return { display_name: 'Jana Testová' }; }"
        + block
        + "renderVisitBrief("
        + json.dumps(demo)
        + ");"
        "var texts = [];"
        "(function walk(n) { if (n.sk) texts.push(n.sk + ' | ' + n.en);"
        "  (n.children || []).forEach(walk); })(nodes['brief-body']);"
        "var actions = [];"
        "(function walk(n) { var a = n.attrs && n.attrs['data-action'];"
        "  if (a) actions.push(a);"
        "  (n.children || []).forEach(walk); })(nodes['brief-body']);"
        "console.log(JSON.stringify({texts: texts, actions: actions,"
        "  hidden: nodes['brief-body'].hidden, print: nodes['brief-print-btn'].hidden}));"
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["hidden"] is False and out["print"] is False
    texts = "\n".join(out["texts"])
    assert "Od poslednej návštevy: 28. 1. 2027 (Prepustenie z nemocnice)" in texts
    assert "Since the last visit: 28 Jan 2027 (Hospital discharge)" in texts
    assert "Nové dokumenty (6)" in texts and "Laboratórne hodnoty" in texts
    assert "„Stacionárny nález oproti predchádzajúcemu vyšetreniu.“" in texts
    assert "V záznamoch nie je žiadny plánovaný termín od dnes." in texts
    assert "Moje otázky | My questions" in texts
    # decimal comma in Slovak, a dot in English; every value cites its source
    wbc = next(c for c in demo["lab_values"]["codes"] if c["code"] == "WBC")
    shown = wbc["values"][1]
    dot = str(shown["value"])
    assert dot + " " in texts and dot.replace(".", ",") + " " in texts
    # #1645 U-015: the value itself is the source link; the print keeps the
    # source in words next to it; no per-value badge, no "Source" button
    assert "Zdroj | Source" not in texts
    assert " (laboratórne výsledky 15. 3. 2027, s. 1)" in texts
    assert " (lab results 15 Mar 2027, p. 1)" in texts
    assert "Ukazovateľ | Test" in texts and "Posledná hodnota | Latest value" in texts
    assert "Predtým | Before" in texts and "predtým:  | previously: " in texts
    assert "×10⁹/L" in texts and "10^9" not in texts
    assert "overené strojom" not in texts
    # #1645 U-057: one line per category, documents as "date, institution"
    assert "Laboratórne výsledky: " in texts
    assert "17. 3. 2027, Nemocnica Príkladov | 17 Mar 2027, Example Hospital" in texts
    # #1645 U-027: the examination is the printed name, never an object
    assert "20. 2. 2027, CT brucha a malej panvy" in texts
    assert "[object Object]" not in texts
    # #1645 U-016 / U-028: the fixed note in both languages, a print header
    assert "Hodnoty označené ako neoverené porovnajte so zdrojom." in texts
    assert "Values marked unverified should be checked against their source." in texts
    assert "unverified=true" not in texts
    assert "Jana Testová, pripravené " in texts and " v Zdravomate z dokumentov pacienta" in texts
    assert out["actions"] and all(a.startswith("openBriefSource|") for a in out["actions"])
    # the unverified demo point says so in words
    assert "neoverené | unverified" in texts
