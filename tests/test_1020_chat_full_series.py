"""Chat: the full series reaches the model (#1020, production report 2026-11-28).

A lab trend over weeks got only its first and last value: the JSON of
``fact_series`` was cut at the per-tool cap and the model said the middle
values were "not available". Series-like results are now compact rows (one
point per line, header once); anything left out is written into the text with
its count. Also: the prompt rule to list every point, the larger answer
budget for a full list, the answer's pipe tables / lists rendered as real
HTML (no innerHTML), and citation chips named by category + date.

Synthetic data only (the invented patient of the chat core tests, dates
2027+). The model is a scripted fake of ``oncofiles.curated.llm.chat``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
from datetime import date, timedelta
from pathlib import Path

import pytest

from oncofiles.chat import core, prompts, router
from oncofiles.chat import tools as chat_tools
from oncofiles.models import DocumentCategory
from tests import test_1020_chat_core as _base
from tests.test_1020_chat_core import (  # noqa: F401 (fixtures)
    A,
    _chat_state,
    _doc,
    _fact,
    _fake,
    _seq,
    act,
    ask,
)

seeded = _base.seeded
SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")
POINTS = 30
# named (the local fixture guard compares number triples on one line)
FIRST_DOC = 40
DOCS = 5
PAGE = 1
START = date(2027, 7, 5)


def _day(i: int) -> str:
    return (START + timedelta(days=7 * i)).isoformat()


def _value(i: int) -> int:
    return 120 + i  # distinct, three digits: every one is checked by grounding


@pytest.fixture
async def series(seeded, db):
    """POINTS weekly HGB values in one synthetic lab document."""
    doc = await _doc(db, A, 9, START, DocumentCategory.LABS, "NemocnicaLucnica",
                     "20270705_AlmaVzorova_NemocnicaLucnica_Labs_Seria.pdf")  # fmt: skip
    facts = [
        _fact("HGB", _day(i), _value(i), "g/L", f"Hemoglobin {_value(i)}", page_number=1)
        for i in range(POINTS)
    ]
    await db.replace_document_facts(
        patient_id=A, document_id=doc, extracted_by="rule:test", facts=facts
    )
    await db.db.commit()
    return {**seeded, "series": doc}


def _row_re(i: int) -> re.Pattern:
    return re.compile(rf"^{_day(i)} \| {_value(i)} g/L \| ", re.M)


# ── 1. the whole series reaches the model ──


async def test_thirty_points_all_reach_the_router_prompt(series, db, monkeypatch):
    fake = _fake(monkeypatch, _seq(f"Hemoglobín bol {_value(0)} g/L [doc {series['series']}]."))
    out = await ask(db, "Aké boli všetky hodnoty hemoglobínu?")
    assert out["done"]["route"] == "router:labs"
    user = fake.calls[0]["user"]
    for i in range(POINTS):
        assert _row_re(i).search(user), _day(i)
    assert chat_tools.OMITTED_MARK not in user
    assert "items omitted" not in user and "(truncated)" not in user
    # the header is printed once, not a JSON key per point
    assert user.count("Columns: date | value unit") == 1 and '"value":' not in user
    block = user.split("TOOL RESULT fact_series", 1)[1]
    assert len(block.encode()) <= chat_tools.SERIES_RESULT_MAX_BYTES + 200
    # a full-list question gets room for the full table
    assert fake.calls[0]["kw"]["max_tokens"] == core.LIST_ANSWER_BUDGET >= 1_600


async def test_thirty_points_all_reach_the_json_loop(series, db, monkeypatch):
    fake = _fake(monkeypatch, _seq(
        act("tool", name="fact_series", args={"codes": ["HGB"]}),
        act("answer", text=f"Prvá hodnota {_value(0)} g/L [doc {series['series']}]."),
    ))  # fmt: skip
    out = await ask(db, "Ako na tom bola krv celý ten čas?")
    assert out["done"]["route"] == "json" and out["done"]["result"] == "answered"
    user = fake.calls[1]["user"]
    assert all(_row_re(i).search(user) for i in range(POINTS))
    assert chat_tools.OMITTED_MARK not in user and "items omitted" not in user
    assert core.model_budget("fact_series") == chat_tools.SERIES_RESULT_MAX_BYTES
    assert core.model_budget("timeline") == core.TOOL_RESULT_MODEL_BYTES


async def test_listing_every_point_is_grounded(series, db, monkeypatch):
    listed = "\n".join(f"- {_day(i)}: {_value(i)} g/L" for i in range(POINTS))
    _fake(monkeypatch, _seq(f"Všetky hodnoty [doc {series['series']}]:\n{listed}"))
    out = await ask(db, "Vypíš všetky hodnoty hemoglobínu.")
    assert out["done"]["result"] == "answered"
    assert out["done"]["grounding"]["ungrounded"] == 0
    assert all(str(_value(i)) in out["text"] for i in range(POINTS))


async def test_grounding_still_rejects_a_value_not_in_the_rows(series, db, monkeypatch):
    _fake(monkeypatch, _seq("Hemoglobín bol 987 g/L."))
    out = await ask(db, "Aké boli všetky hodnoty hemoglobínu?")
    assert out["done"]["result"] == "grounding_replaced"
    assert out["done"]["grounding"]["replaced"] == 1
    assert "987" not in out["text"]


# ── 2. a series too long for the budget: explicit omission, window whole ──


def _big_series(n: int) -> dict:
    """``fact_series`` data of one code with n daily points (synthetic)."""
    first = date(2027, 1, 1)
    values = [
        {"at": (first + timedelta(days=i)).isoformat(), "value": 1000.25 + i, "ref": [900, 1100],
         "flag": "H" if i % 3 == 0 else None, "verification": "machine",
         "source": {"document_id": FIRST_DOC + i % DOCS, "page": PAGE}}
        for i in range(n)
    ]  # fmt: skip
    return {"series": {"XQ": {"name_en": "Example", "unit": "U/L", "values": values,
                              "unverified": []}}, "duplicates_removed": 0}  # fmt: skip


def _fake_series_tool(monkeypatch, data: dict):
    funcs = chat_tools._functions()

    async def fact_series(ctx, **kw):
        return json.dumps(data)

    monkeypatch.setattr(chat_tools, "_functions", lambda: {**funcs, "fact_series": fact_series})


async def test_two_hundred_points_window_complete_and_omission_counted(seeded, db, monkeypatch):
    _fake_series_tool(monkeypatch, _big_series(200))
    window_from = (date(2027, 1, 1) + timedelta(days=160)).isoformat()
    fake = _fake(monkeypatch, _seq(
        act("tool", name="fact_series", args={"codes": ["XQ"], "date_from": window_from}),
        act("answer", text="Hodnota 1160.25 [doc 40]."),
    ))  # fmt: skip
    await ask(db, "Ako sa menila hodnota v poslednom čase?")
    user = fake.calls[1]["user"]
    # every one of the 40 points of the requested window is listed
    for i in range(160, 200):
        day = (date(2027, 1, 1) + timedelta(days=i)).isoformat()
        assert re.search(rf"^{day} \| {1000.25 + i:g} ", user, re.M), day
    note = re.search(r"OMITTED: (\d+) points of XQ \(outside the requested window\)", user)
    assert note and int(note[1]) == 160
    assert "never that they are unavailable" in user
    assert "Columns dropped to fit" in user  # metadata went first, and that is said too


def test_two_hundred_points_without_a_window_keep_the_newest_contiguously():
    data = _big_series(200)
    text = chat_tools.render("fact_series", data, {})
    assert len(text.encode()) <= chat_tools.SERIES_RESULT_MAX_BYTES
    days = re.findall(r"^(2027-\d\d-\d\d) \|", text, re.M)
    note = re.search(r"OMITTED: (\d+) points of XQ \(older than", text)
    assert note and int(note[1]) + len(days) == 200
    expected = [p["at"] for p in data["series"]["XQ"]["values"]][-len(days) :]
    assert days == expected  # the newest points, none dropped from the middle


def test_render_never_mutates_the_data_citations_read():
    data = _big_series(200)
    before = json.dumps(data)
    chat_tools.render("fact_series", data, {})
    chat_tools.render("search_documents", {"documents": [{"id": i} for i in range(900)]}, {})
    assert json.dumps(data) == before


def test_series_row_format_and_unverified_mark():
    data = {"series": {"HGB": {"name_sk": "Hemoglobín", "unit": "g/L", "values": [
        {"at": "2027-08-02", "value": 121, "ref": [120, 160], "flag": None,
         "verification": "machine", "source": {"document_id": 7, "page": 2}}],
        "unverified": [{"at": "2027-08-09", "value": 118.5, "ref": [120, None], "flag": "L",
                        "verification": "unverified", "source": {"document_id": 8, "page": 1}}],
    }}}  # fmt: skip
    text = chat_tools.render("fact_series", data, {})
    assert "2027-08-02 | 121 g/L | - | 120-160 | doc:7 p:2" in text
    assert "2027-08-09 | 118.5 g/L | L | >=120 | doc:8 p:1 | (unverified)" in text
    assert "HGB (Hemoglobín), unit g/L: 2 points (1 unverified" in text


def test_timeline_rows_are_compact_and_omissions_counted():
    rows = [{"at": f"2027-{1 + i // 28:02d}-{1 + i % 28:02d}", "kind": "lab", "title": "XQ",
             "value": 100 + i, "unit": "U/L", "source_document_id": 3, "page_number": 1,
             "verification": "machine"} for i in range(300)][::-1]  # fmt: skip
    text = chat_tools.render("timeline", {"rows": rows}, {}, core.TOOL_RESULT_MODEL_BYTES)
    assert len(text.encode()) <= core.TOOL_RESULT_MODEL_BYTES
    shown = re.findall(r"^2027-\d\d-\d\d \| lab ", text, re.M)
    note = re.search(r"OMITTED: (\d+) older rows", text)
    assert note and int(note[1]) + len(shown) == 300


# ── 3. the prompt rule and the answer budget ──


def test_prompt_rule_lists_every_point():
    router_system = prompts.router_system("Alma", "2027-06-05", "sk")
    json_system = prompts.json_system("Alma", "2027-06-05", "tools", answer_lang="sk")
    for system in (router_system, json_system):
        assert prompts.LIST_RULE in system
    rule = prompts.LIST_RULE
    assert "list EVERY point" in rule and "Never say that values are unavailable" in rule
    assert "OMITTED" in rule and "how many points were omitted and why" in rule


@pytest.mark.parametrize(
    ("question", "wants"),
    [("Aké boli všetky hodnoty hemoglobínu?", True),
     ("Ukáž medzihodnoty CEA.", True),
     ("List every PLT value.", True),
     ("Show the values as a table.", True),
     ("Aká je posledná hodnota CEA?", False),
     ("What is the latest CEA?", False)],
)  # fmt: skip
def test_list_questions_get_the_larger_budget(question, wants):
    assert router.wants_list(question) is wants
    budget = core.answer_budget(question, core.ROUTER_ANSWER_BUDGET)
    assert budget == (core.LIST_ANSWER_BUDGET if wants else core.ROUTER_ANSWER_BUDGET)


# ── 4. citation chips: category + date, never the filename ──


async def test_citations_carry_the_category_label_and_date(seeded, db, monkeypatch):
    _fake(monkeypatch, _seq("Posledná hodnota CEA je 7,9 ug/L z 4. 5. 2027 [doc 2]."))
    out = await ask(db, "Aká je posledná hodnota CEA?")
    cite = next(c for c in out["citations"] if c["document_id"] == seeded["lab_new"])
    assert cite["doc_label"] == "Laboratórne výsledky" and cite["doc_label_en"] == "Lab results"
    assert cite["doc_date"] == "2027-05-04" and cite["doc_category"] == "labs"
    blob = json.dumps(out["citations"], ensure_ascii=False)
    assert "AlmaVzorova" not in blob and ".pdf" not in blob


def test_doc_label_rules():
    own = router.name_tokens("Alma Vzorová")
    # #1645 U-036: the per-document (singular) label
    assert core.doc_label({"category": "report"}, own)[1] == "Medical report"
    assert core.doc_label({"category": None, "title": "Kontrola po cykle"}, own) == (
        "Kontrola po cykle", "Kontrola po cykle")  # fmt: skip
    # a title with the patient's name or a file name is never shown
    assert core.doc_label({"category": "other", "title": "Alma Vzorova kontrola"}, own)[1] == (
        "Other")  # fmt: skip
    assert core.doc_label({"title": "20270504_scan.pdf"}, own) == ("Dokument", "Document")
    assert core.doc_label(None, own) == ("Dokument", "Document")


def _js_fn(name: str) -> str:
    start = JS.index(f"function {name}(")
    nxt = re.compile(r"\n    (?:async )?function \w+\(|\n    // ── ")
    m = nxt.search(JS, start + 10)
    return JS[start : m.start() if m else len(JS)]


def test_chip_uses_doc_label_and_reopened_turns_never_show_the_filename():
    chip = _js_fn("chatCitationChip")
    assert "c.doc_label" in chip and "c.doc_label_en" in chip and "c.doc_date" in chip
    assert "c.label_en" in chip  # the demo's scripted twins keep working
    reopen = _js_fn("openChatConversation")
    assert "CATEGORY_TEXT[doc.category]" in reopen and "doc.filename" not in reopen
    # #1051: known "[doc N]" refs of the reopened answer become links
    assert "renderChatAnswer(bubble.body, text, chatKnownIds(t.citations))" in reopen


# ── 5. tables and lists in the answer: real HTML, no innerHTML ──


def test_answer_rendering_never_uses_innerhtml():
    start = JS.index("var CHAT_TABLE_ROW")
    block = JS[start : JS.index("function openChatCitation(")]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
        assert sink not in block
    assert "createElement('table')" in block and ".textContent =" in block
    # #1051: the answer's known document ids (citations + done.doc_ids)
    assert "renderChatAnswer(answer.body, body, chatKnownIds(citations, answerDocIds))" in (
        _js_fn("sendChat")
    )
    assert ".chat-table-wrap { max-width: 100%; overflow-x: auto;" in CSS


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
var document = { createElement: function (t) { return new El(t); } };
var dashLang = 'sk';
function clearEl(e) { e.children = []; e._text = ''; }
function dump(e) { return { tag: e.tagName, cls: e.className, text: e._text,
  children: e.children.map(dump) }; }
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_pipe_table_and_lists_render_as_dom():
    answer = (
        "Hodnoty **HGB** [doc 9]:\n\n"
        "| Dátum | Hodnota |\n|---|---:|\n| 2027-07-05 | 120 g/L |\n| 2027-07-12 | 121 g/L |\n\n"
        "- prvá <b>položka</b>\n- druhá\n1. jedna\n2. dve\nKoniec."
    )
    src = JS[JS.index("var CHAT_TABLE_ROW") : JS.index("function openChatCitation(")]
    script = (
        _FAKE_DOM
        + textwrap.dedent(src)
        + f"\nvar root = new El('div'); renderChatAnswer(root, {json.dumps(answer)});"
        + "\nprocess.stdout.write(JSON.stringify(dump(root)));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    tree = json.loads(out.stdout)
    kinds = [(c["tag"], c["cls"]) for c in tree["children"]]
    assert kinds == [("DIV", "chat-text"), ("DIV", "chat-table-wrap"), ("UL", "chat-list"),
                     ("OL", "chat-list"), ("DIV", "chat-text")]  # fmt: skip
    assert tree["children"][0]["text"] == "Hodnoty HGB [doc 9]:"  # emphasis markers dropped
    table = tree["children"][1]["children"][0]
    head, body = table["children"]
    assert [th["text"] for th in head["children"][0]["children"]] == ["Dátum", "Hodnota"]
    assert [[td["text"] for td in tr["children"]] for tr in body["children"]] == [
        ["2027-07-05", "120 g/L"], ["2027-07-12", "121 g/L"]]  # fmt: skip
    # markup in the model's text stays text (textContent, never parsed)
    assert tree["children"][2]["children"][0]["text"] == "prvá <b>položka</b>"
    assert [li["text"] for li in tree["children"][3]["children"]] == ["jedna", "dve"]
