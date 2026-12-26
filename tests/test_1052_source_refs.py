"""One source reference for every channel (#1051, epic #1052).

Synthetic data only: invented names, ids and values, dates in 2027 or later.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from oncofiles import chat_dashboard, chat_history, source_refs
from oncofiles.channels import signal as sig
from oncofiles.chat import core
from oncofiles.chat import tools as chat_tools
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_867_single_dashboard_acl import (  # noqa: F401 - fixture
    A_EMAIL,
    _caller,
    _doc_id,
    _request,
    acl_db,
)

ROOT = Path(__file__).parent.parent / "src" / "oncofiles"
JS = (ROOT / "dashboard.js").read_text()
DRIVE_ID = "1SynthDriveFileAbc_123-xyz"
FACT_UUID = "abcdefab-cdef-5abc-8def-abcdefabcdef"
DOC_LAB, DOC_HOLD, DOC_MONTH = 52001, 52002, 52003


def _js_fn(name: str) -> str:
    start = JS.index(f"function {name}(")
    nxt = re.search(r"\n    (?:async )?function \w+\(", JS[start + 10 :])
    return JS[start : start + 10 + nxt.start()] if nxt else JS[start:]


# ── 1. the pure builder ──


def test_builder_drive_backed_row_has_both_links_and_safe_title():
    row = {"id": 7, "title": "Krvny obraz", "category": "labs", "document_date": "2027-03-04",
           "gdrive_id": DRIVE_ID, "file_id": f"gdrive:{DRIVE_ID}"}  # fmt: skip
    ref = source_refs.build(row, page=2, verification="machine")
    assert set(ref) == set(source_refs.SOURCE_KEYS)
    assert ref["drive_url"] == f"https://drive.google.com/file/d/{DRIVE_ID}/view"
    assert ref["dashboard_url"] == "https://oncofiles.com/dashboard#doc=7&page=2"
    assert ref["title"] == "Krvny obraz"
    assert ref["date"] == "2027-03-04" and ref["date_kind"] == "document"
    assert ref["date_precision"] == "day"
    assert ref["verification_label"] == {"en": "machine-verified", "sk": "overené strojom"}
    assert ref["label"]["en"]  # the category label


def test_builder_holding_row_has_no_drive_url():
    row = {"id": 9, "file_id": "holding:synthetic", "gdrive_id": DRIVE_ID, "category": "labs"}
    ref = source_refs.build(row)
    assert ref["drive_url"] is None
    assert ref["dashboard_url"] == "https://oncofiles.com/dashboard#doc=9"
    assert source_refs.drive_url(None, f"gdrive:{DRIVE_ID}").endswith(f"/{DRIVE_ID}/view")
    assert source_refs.drive_url("bad id/../x", None) is None  # never an odd id in a URL


def test_builder_month_precision_and_sample_vs_document_date():
    month_row = {"id": 11, "file_id": "gdrive:" + DRIVE_ID, "document_date": None,
                 "structured_metadata": json.dumps({"curated": {"x": 1},
                                                    "doc_date_precision": "month",
                                                    "doc_month": "2027-03"})}  # fmt: skip
    ref = source_refs.build(month_row)
    assert (ref["date"], ref["date_kind"], ref["date_precision"]) == (
        "2027-03",
        "document",
        "month",
    )
    fact = source_refs.build(
        {"id": 11, "document_date": "2027-03-09"}, date="2027-03-08T07:30", fact_id=FACT_UUID
    )
    assert fact["date"] == "2027-03-08T07:30" and fact["date_kind"] == "sample"
    assert fact["fact_id"] == FACT_UUID
    planned = source_refs.build(None, date="2027-05-01", date_kind="planned")
    assert planned["date_kind"] == "planned" and planned["document_id"] is None
    assert planned["dashboard_url"] is None
    ranged = source_refs.build({"id": 3}, date="2027-04-09", date_precision="range")
    assert ranged["date_precision"] == "range"


def test_title_never_a_filename_nor_the_patient_name():
    tokens = source_refs.name_tokens("Alma Vzorova")
    assert source_refs.safe_title("20270504_Vzorova_Labs.pdf", tokens) is None
    assert source_refs.safe_title("Kontrola Alma Vzorova", tokens) is None
    assert source_refs.safe_title("Kontrola po cykle", tokens) == "Kontrola po cykle"
    ref = source_refs.build({"id": 4, "title": "Alma Vzorova kontrola", "category": "other"},
                            patient_tokens=tokens)  # fmt: skip
    assert ref["title"] is None and ref["label"]["en"] == "Other"
    # one implementation: the chat core's names are the source_refs functions
    assert core.doc_label is source_refs.doc_label and core._safe_title is source_refs.safe_title


def test_link_prefers_the_dashboard_and_urls_carry_ids_only():
    ref = source_refs.build({"id": 5, "gdrive_id": DRIVE_ID}, page=1)
    assert source_refs.link(ref) == ref["dashboard_url"]
    assert source_refs.link(source_refs.build({"gdrive_id": DRIVE_ID})) is not None
    assert re.fullmatch(r"https://oncofiles\.com/dashboard#doc=5&page=1", ref["dashboard_url"])
    assert source_refs.dashboard_url(5, demo=True) == "https://oncofiles.com/demo#doc=5"
    assert source_refs.dashboard_url(True) is None and source_refs.dashboard_url(-1) is None


# ── 2. MCP outputs ──


async def _seed(db):
    from tests.test_clinical_facts import _Ctx

    rows = [
        (DOC_LAB, "t:lab", "d_lab.pdf", "Krvny obraz", "labs", "2027-06-02", DRIVE_ID),
        (DOC_HOLD, "holding:abcd", "d_hold.pdf", None, "labs", "2027-06-09", None),
    ]
    for did, fid, fn, title, cat, day, gid in rows:
        await db.db.execute(
            "INSERT INTO documents (id, file_id, filename, original_filename, title, category, "
            "document_date, gdrive_id, mime_type, size_bytes, patient_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'application/pdf', 1, ?)",
            (did, fid, fn, fn, title, cat, day, gid, PRIMARY_TEST_UUID),
        )
    for did, day, value, fhir in ((DOC_LAB, "2027-06-01", 131.0, FACT_UUID),
                                  (DOC_HOLD, "2027-06-08", 99.0, None)):  # fmt: skip
        await db.db.execute(
            "INSERT INTO clinical_records (patient_id, record_type, source_document_id, param, "
            "code, occurred_at, value_canonical, verification, flag, page_number, evidence, "
            "fhir_id, metadata_json, source) "
            "VALUES (?, 'lab', ?, 'HGB', 'HGB', ?, ?, 'machine', 'L', 1, 'HGB 131', ?, '{}', 't')",
            (PRIMARY_TEST_UUID, did, day, value, fhir),
        )
    await db.db.commit()
    return _Ctx(db)


async def test_fact_series_points_carry_fact_id_and_source(db):
    from oncofiles.tools import clinical_facts as cf

    ctx = await _seed(db)
    out = json.loads(await cf.fact_series(ctx, codes=["HGB"]))
    points = {p["source"]["document_id"]: p for p in out["series"]["HGB"]["values"]}
    lab, hold = points[DOC_LAB], points[DOC_HOLD]
    ref = lab["source_ref"]
    assert lab["fact_id"] == FACT_UUID == ref["fact_id"]
    assert ref["dashboard_url"] == f"https://oncofiles.com/dashboard#doc={DOC_LAB}&page=1"
    assert ref["drive_url"].endswith(f"/{DRIVE_ID}/view")
    assert ref["date_kind"] == "sample" and ref["date"] == "2027-06-01"
    # the legacy ``source`` keeps its old meaning: the document date
    assert lab["source"]["date"] == "2027-06-02" and lab["source"]["title"] == "Krvny obraz"
    assert set(lab["source"]) == {"document_id", "title", "date", "url", "page"}
    # a NULL fhir_id gets the computed stable id, never an invented one
    async with db.db.execute("SELECT id FROM clinical_records") as cur:
        row_ids = [r[0] for r in await cur.fetchall()]
    computed = await db.fact_ids_for_rows(patient_id=PRIMARY_TEST_UUID, row_ids=row_ids)
    assert hold["fact_id"] and hold["fact_id"] in computed.values()
    assert hold["source_ref"]["drive_url"] is None  # holding: never a Drive link
    assert out["series"]["HGB"]["latest_any"]["fact_id"] == hold["fact_id"]


async def test_document_detail_timeline_and_search_carry_dashboard_url(db):
    from oncofiles.tools import clinical_facts as cf
    from oncofiles.tools import documents

    ctx = await _seed(db)
    detail = json.loads(await cf.document_detail(ctx, document_id=DOC_LAB))
    doc = detail["document"]
    assert doc["dashboard_url"] == f"https://oncofiles.com/dashboard#doc={DOC_LAB}"
    assert doc["gdrive_url"].endswith(f"/{DRIVE_ID}/view") and doc["source_ref"]["document_id"]
    [fact] = detail["facts"]
    assert fact["fact_id"] == FACT_UUID and fact["source_ref"]["page"] == 1

    rows = json.loads(await cf.timeline(ctx, kinds=["lab"]))["rows"]
    lab = next(r for r in rows if r["source_document_id"] == DOC_LAB)
    assert lab["source_ref"]["fact_id"] == FACT_UUID
    assert lab["source_ref"]["dashboard_url"].startswith(
        f"https://oncofiles.com/dashboard#doc={DOC_LAB}"
    )

    found = json.loads(await documents.search_documents(ctx, category="labs"))["documents"]
    by_id = {d["id"]: d for d in found}
    assert by_id[DOC_LAB]["dashboard_url"].endswith(f"#doc={DOC_LAB}")
    assert by_id[DOC_LAB]["source_ref"]["drive_url"].endswith(f"/{DRIVE_ID}/view")
    assert by_id[DOC_HOLD]["source_ref"]["drive_url"] is None


def test_feed_document_and_server_instructions_name_both_links():
    from oncofiles.tools import clinical_facts as cf

    d = cf._feed_document({"id": 3, "title": "t", "document_date": None, "category": "labs",
                           "institution": None, "gdrive_id": DRIVE_ID, "source_url": None,
                           "file_id": "holding:x"})  # fmt: skip
    # ``url`` keeps its pre-#1051 value (Drive link of gdrive_id); drive_url is new
    assert d["url"].endswith(f"/{DRIVE_ID}/view") and d["drive_url"] is None
    assert d["dashboard_url"] == "https://oncofiles.com/dashboard#doc=3"
    text = (ROOT / "server.py").read_text()
    assert "View original" in text and "`drive_url` / `gdrive_url`" in text
    assert '"Open in Oncofiles"' in text and "`dashboard_url`" in text


# ── 3. the dashboard deep link ──


def test_deep_link_js_parses_opens_and_falls_back_neutrally():
    block = JS[
        JS.index("// ── Deep link to one document (#1051)") : JS.index("function indexOfDoc(")
    ]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in block
    assert "DEEP_LINK_RE = /^#doc=(\\d{1,12})(?:&page=(\\d{1,5}))?$/" in block
    assert "'/api/doc-detail/' + Number(id)" in block  # the ACL'd route only
    assert "setI18n(el, sk, en)" in block
    assert "docLinkNotice('Tento dokument sa nenašiel.', 'This document was not found.')" in block
    assert "window.addEventListener('hashchange'" in block
    assert "!adminPatientIds.has(p.patient_id)" in block  # only the caregiver's own patients
    assert "switchPatient(others[i].patient_id)" in block  # the existing selector path
    assert "writeViewHash();" in block  # consumed once: the list state takes the URL back
    assert "history.replaceState" in _js_fn("writeViewHash")
    assert "openPendingDeepLink();" in _js_fn("refresh")


def test_chat_chip_falls_back_to_the_deep_link():
    fn = _js_fn("openChatCitation")
    assert "openQuickLook(docId, el)" in fn and "openDocById(docId, pg, el)" in fn
    chip = _js_fn("chatCitationChip")
    assert "'openChatCitation|' + Number(c.document_id) + '|@this|'" in chip


def test_demo_twin_answers_deep_links_for_its_documents():
    from oncofiles import demo_dashboard

    built = demo_dashboard.build([], "0.0.0-test")
    ids = {str(d["id"]) for d in built["documents"]["documents"] if not d.get("inbox")}
    assert ids and ids <= set(built["details"])
    fetch = _js_fn("fetchDocDetail")
    assert "if (DEMO)" in fetch and "apiFetch('/api/doc-detail/'" in fetch  # demoRoute, no network


async def test_deep_link_to_a_foreign_document_is_the_same_404(acl_db):  # noqa: F811
    from oncofiles import server

    foreign = _request(acl_db, "acl867-a")
    foreign.path_params = {"doc_id": str(await _doc_id(acl_db, "acl867-b-1"))}
    unknown = _request(acl_db, "acl867-a")
    unknown.path_params = {"doc_id": "987654"}
    with _caller(A_EMAIL):
        r1 = await server.api_doc_detail(foreign)
        r2 = await server.api_doc_detail(unknown)
    assert r1.status_code == r2.status_code == 404
    assert r1.body == r2.body


# ── 4. chat: provenance kept, citations carry the SourceRef ──


def test_no_provenance_key_is_dropped():
    assert not (chat_tools.PROVENANCE_KEYS & chat_tools._DROP_KEYS)
    for key in ("flag_source", "note", "gdrive_url", "url", "links", "source", "fact_id"):
        assert key in chat_tools.PROVENANCE_KEYS
    data = chat_tools._compact({"flag_source": "generic", "note": "n", "gdrive_url": "https://x",
                                "file_id": "f", "links": [{"a": 1}]})  # fmt: skip
    assert data == {"flag_source": "generic", "note": "n", "gdrive_url": "https://x",
                    "links": [{"a": 1}]}  # fmt: skip
    shown = chat_tools.model_data(data)
    assert shown == {}  # links, notes and flag_source only leave the model's copy


# The model's copy must stay what the model saw before #1052: the pre-#1052
# chat dropped exactly these keys (146b8fb ``_DROP_KEYS``); SourceRefs and
# fact ids are for the renderers only (production "eighth": +54 % prompt).
_PRE_1052_DROPPED = frozenset({
    "note", "llm_note", "gdrive_url", "source_url", "url", "file_id", "duplicates",
    "local_codes", "links", "extracted_by", "ai_tags", "flag_source",
})  # fmt: skip


def test_model_copy_matches_the_pre_1052_view():
    hidden = chat_tools.MODEL_TEXT_OMIT | chat_tools._DROP_KEYS
    assert hidden >= _PRE_1052_DROPPED
    assert {"source_ref", "fact_id", "drive_url", "dashboard_url"} <= chat_tools.MODEL_TEXT_OMIT
    row = {"id": 7, "document_date": "2027-03-04", "value": 12.5, "unit": "g/L",
           "fact_id": "fact-abc", "source_ref": {"document_id": 7, "dashboard_url": "u"},
           "source": {"document_id": 7, "date": "2027-03-04"},
           "flag_source": "printed"}  # fmt: skip
    shown = chat_tools.model_data(chat_tools._compact(row))
    assert shown == {"id": 7, "document_date": "2027-03-04", "value": 12.5, "unit": "g/L",
                     "source": {"document_id": 7, "date": "2027-03-04"}}  # fmt: skip


def test_data_unchanged_after_over_budget_render():
    docs = [{"id": i, "filename": f"d{i}.pdf", "document_date": "2027-01-02",
             "gdrive_url": "https://drive.google.com/file/d/x/view",
             "source": {"document_id": i, "dashboard_url": f"https://oncofiles.com/dashboard#doc={i}"}}
            for i in range(1, 400)]  # fmt: skip
    result = chat_tools.ToolResult("search_documents", {}, True, {"documents": docs}, "x" * 9000)
    before = json.dumps(result.data)
    view = core._model_view(result)
    assert json.dumps(result.data) == before
    assert "dashboard_url" not in view and "omitted" in view


def _series_result() -> chat_tools.ToolResult:
    ref = source_refs.build({"id": 41, "gdrive_id": DRIVE_ID}, fact_id=FACT_UUID, page=2,
                            date="2027-07-05", verification="machine")  # fmt: skip
    data = {"series": {"HGB": {"unit": "g/L", "values": [
        {"at": "2027-07-05", "value": 121, "verification": "machine", "fact_id": FACT_UUID,
         "flag_source": None, "source_ref": ref}]}}}  # fmt: skip
    return chat_tools.ToolResult("fact_series", {"codes": ["HGB"]}, True, data, "x")


def test_citations_carry_fact_id_and_links():
    [cand] = chat_tools.citation_candidates([_series_result()])  # the source is not a row
    assert cand.fact_id == FACT_UUID and cand.document_id == 41
    assert cand.dashboard_url == "https://oncofiles.com/dashboard#doc=41&page=2"
    assert cand.drive_url.endswith(f"/{DRIVE_ID}/view")
    [cite] = core._cited([cand])
    assert cite["fact_id"] == FACT_UUID and cite["dashboard_url"] and cite["drive_url"]


async def test_label_citations_completes_the_source(db):
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, "
        "document_date, mime_type, size_bytes, patient_id) "
        "VALUES (?, 'holding:q', 'Alma_Vzorova.pdf', 'x', 'labs', '2027-07-06', "
        "'application/pdf', 1, ?)",
        (DOC_HOLD, PRIMARY_TEST_UUID),
    )
    await db.db.commit()
    cites = [{"kind": "document", "document_id": DOC_HOLD, "page": 3, "fact_id": FACT_UUID,
              "date": "2027-07-05", "verification": "machine"}]  # fmt: skip
    frame = core.Frame(patient_name="Alma", vocab=None, patient_tokens={"alma", "vzorova"})
    await core._label_citations(db, PRIMARY_TEST_UUID, cites, frame)
    [c] = cites
    assert c["source"]["fact_id"] == FACT_UUID and c["source"]["date_kind"] == "sample"
    assert c["drive_url"] is None  # a holding row
    assert c["dashboard_url"] == f"https://oncofiles.com/dashboard#doc={DOC_HOLD}&page=3"
    assert c["doc_date"] == "2027-07-06" and "Vzorova" not in json.dumps(c)


def test_inline_refs_link_only_known_ids():
    shown = "Hodnota 121 [doc 41, 2027-07-05]; pozri aj [doc 999]."
    ids = core.linkable_ids(shown, [_series_result()], [{"document_id": 41}], [("2027-07-01", 7)])
    assert ids == [41]  # 999 was never in a result: the model invented it
    nf = "Nič. Najbližšie dokumenty: [doc 7, 2027-07-01] (pred)."
    assert core.linkable_ids(nf, [], [], [("2027-07-01", 7)]) == [7]  # server-built not-found
    assert core.linkable_ids("[doc 8]", [], [], [("2027-07-01", 7)]) == []


_FAKE_DOM = """
function El(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {};
  this.className = ''; this._text = ''; }
El.prototype.appendChild = function (c) { this.children.push(c); return c; };
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
Object.defineProperty(El.prototype, 'textContent', {
  get: function () {
    return this._text + this.children.map(function (c) { return c.textContent; }).join('');
  },
  set: function (v) { this._text = String(v); this.children = []; }
});
var document = { createElement: function (t) { return new El(t); },
  createTextNode: function (t) {
    return { tagName: '#text', textContent: String(t), children: [] };
  } };
var dashLang = 'en';
function clearEl(e) { e.children = []; e._text = ''; }
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_inline_doc_refs_render_as_buttons_only_for_known_ids():
    src = JS[JS.index("var CHAT_TABLE_ROW") : JS.index("function openChatCitation(")]
    script = (
        _FAKE_DOM
        + src
        + """
var el = new El('div');
var known = chatKnownIds([{document_id: 41}], []);
renderChatAnswer(el, 'HGB 121 [doc 41, 2027-07-05] and [doc 999].', known);
var p = el.children[0];
console.log(JSON.stringify(p.children.map(function (c) {
  var action = c.attrs ? c.attrs['data-action'] : null;
  return {tag: c.tagName, text: c.textContent, action: action}; })));
"""
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    parts = json.loads(out.stdout)
    buttons = [p for p in parts if p["tag"] == "BUTTON"]
    assert [b["text"] for b in buttons] == ["[doc 41, 2027-07-05]"]
    assert buttons[0]["action"] == "openChatCitation|41|@this|0"
    assert "[doc 999]" in "".join(p["text"] for p in parts if p["tag"] == "#text")


# ── 5. history ──


def test_clean_citations_keeps_fact_id_ids_only():
    out = chat_history.clean_citations([
        {"document_id": 4, "page": 2, "fact_id": FACT_UUID.upper(), "evidence": "HGB 121",
         "label": "x", "dashboard_url": "https://oncofiles.com/dashboard#doc=4"},
        {"document_id": 5, "page": None, "fact_id": "not-a-uuid"},
    ])  # fmt: skip
    assert out == [{"document_id": 4, "page": 2, "fact_id": FACT_UUID},
                   {"document_id": 5, "page": None}]  # fmt: skip


async def test_history_reload_resolves_titles_and_links(db):
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, title, category, "
        "document_date, gdrive_id, mime_type, size_bytes, patient_id) "
        "VALUES (?, 't:r', 'f.pdf', 'f.pdf', 'Kontrola', 'labs', '2027-08-01', ?, "
        "'application/pdf', 1, ?)",
        (DOC_LAB, DRIVE_ID, PRIMARY_TEST_UUID),
    )
    await db.db.commit()
    stored = [{"document_id": DOC_LAB, "page": 1, "fact_id": FACT_UUID},
              {"document_id": 777777, "page": None}]  # fmt: skip
    got = await chat_dashboard.resolve_citations(db, PRIMARY_TEST_UUID, stored)
    own = got[(DOC_LAB, 1, FACT_UUID)]
    assert own["dashboard_url"] == f"https://oncofiles.com/dashboard#doc={DOC_LAB}&page=1"
    assert own["drive_url"].endswith(f"/{DRIVE_ID}/view") and own["fact_id"] == FACT_UUID
    assert own["doc_date"] == "2027-08-01" and own["doc_label_en"]
    other = got[(777777, None, None)]  # foreign / unknown: generic label, no Drive link
    assert other["drive_url"] is None and other["doc_label_en"] == "Document"


# ── 6. Signal ──


async def test_signal_lines_end_with_the_deep_link(db):
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, "
        "document_date, gdrive_id, mime_type, size_bytes, patient_id) "
        "VALUES (?, 't:s', 'Alma_Vzorova_Labs.pdf', 'x', 'labs', '2027-09-01', ?, "
        "'application/pdf', 1, ?)",
        (DOC_MONTH, DRIVE_ID, PRIMARY_TEST_UUID),
    )
    await db.db.commit()
    lines = await sig.source_lines(
        db, PRIMARY_TEST_UUID, [{"document_id": DOC_MONTH, "page": 4, "date": "2027-08-31"}], "en"
    )
    # the category label, never the file name (it carries the name); then the deep link
    assert lines == [
        f"• Lab results, 2027-08-31, p. 4 https://oncofiles.com/dashboard#doc={DOC_MONTH}&page=4"
    ]


# ── 7. backward compatibility: no pre-existing key changes its value ──

SNAPSHOT = Path(__file__).parent / "fixtures" / "source_refs_compat_snapshot.json"


def _changed(old, new, path: str = "") -> list[str]:
    """Every key path of ``old`` whose value differs in ``new`` (new keys in
    ``new`` are allowed: #1051 only ADDS keys)."""
    if isinstance(old, dict):
        if not isinstance(new, dict):
            return [path or "/"]
        out: list[str] = []
        for k, v in old.items():
            out += [f"{path}/{k} missing"] if k not in new else _changed(v, new[k], f"{path}/{k}")
        return out
    if isinstance(old, list):
        if not isinstance(new, list) or len(old) != len(new):
            return [f"{path} length"]
        return [c for i, (a, b) in enumerate(zip(old, new, strict=True))
                for c in _changed(a, b, f"{path}[{i}]")]  # fmt: skip
    return [] if old == new else [f"{path}: {old!r} -> {new!r}"]


async def test_pre_existing_keys_keep_their_values(db):
    """The snapshot was made by ``tests/source_refs_compat_fixture.py`` on
    origin/main's code before #1051: fact_series, document_detail, timeline,
    search_documents and dashboard_feed may only gain keys (``source_ref``,
    ``fact_id``, ``dashboard_url``, ``drive_url``), never change one."""
    from tests import source_refs_compat_fixture as fx

    await fx.seed(db)
    now = await fx.outputs(db)
    snap = json.loads(SNAPSHOT.read_text())
    assert set(snap) == set(now)
    assert _changed(snap, now) == []
    # the legacy fact_series source still means the DOCUMENT date
    point = now["fact_series"]["series"]["HGB"]["values"][0]
    assert point["source"]["date"] == "2027-02-03" and point["source_ref"]["date"] == "2027-02-02"
    # the comparator itself notices a changed value
    tampered = json.loads(json.dumps(now))
    tampered["dashboard_feed"]["documents"][1]["url"] = None
    assert _changed(snap, tampered)
