"""Chat date questions (#1020): parser, router intent, argument normalisation,
sample date vs document date, transparent not-found, diagnostics, scorecard.

Synthetic data only (the invented patient of the chat core tests, dates
2027+). The model is a scripted fake of ``oncofiles.curated.llm.chat``.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from oncofiles.chat import core, dates, prompts, router
from oncofiles.chat import scorecard as chs
from oncofiles.chat import tools as chat_tools
from oncofiles.chat.scope import chat_scope
from oncofiles.models import DocumentCategory
from oncofiles.tools import documents as doc_tools
from tests.test_1020_chat_core import (  # noqa: F401 (fixture)
    TODAY,
    A,
    _chat_state,
    _doc,
    _fact,
    _fake,
    _seq,
    act,
    ask,
    seeded,
)

NOW = date(2027, 11, 28)
ONE, TWO = 1, 2


@pytest.fixture
def docs(seeded):  # noqa: F811 (the imported fixture)
    """The seeded documents of the chat core tests (name → id)."""
    return seeded


def _w(text, today=NOW, data_days=None):
    return [w.iso() for w in dates.parse(text, today, data_days)]


# ── the parser ──


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("hľadaj 18.11. a 19.11", [("2027-11-18", "2027-11-18"), ("2027-11-19", "2027-11-19")]),
        ("dokumenty z 11. nov či 12. nov",
         [("2027-11-11", "2027-11-11"), ("2027-11-12", "2027-11-12")]),
        ("návšteva 11.11.2027", [("2027-11-11", "2027-11-11")]),
        ("Aké dokumenty sú z 18.11.?", [("2027-11-18", "2027-11-18")]),
        ("18. 11. 2027", [("2027-11-18", "2027-11-18")]),
        ("18/11/2027", [("2027-11-18", "2027-11-18")]),
        ("2027-11-18", [("2027-11-18", "2027-11-18")]),
        ("z 11. novembra", [("2027-11-11", "2027-11-11")]),
        ("11. listopadu 2027", [("2027-11-11", "2027-11-11")]),
        ("am 18. November 2027", [("2027-11-18", "2027-11-18")]),
        ("November 18, 2027", [("2027-11-18", "2027-11-18")]),
        ("the 18th of November", [("2027-11-18", "2027-11-18")]),
        ("dokumenty z 19.11", [("2027-11-19", "2027-11-19")]),
        ("medzi 10. a 20. novembrom", [("2027-11-10", "2027-11-20")]),
        ("between 10 and 20 November", [("2027-11-10", "2027-11-20")]),
        ("zwischen 10. und 20. November", [("2027-11-10", "2027-11-20")]),
        ("od 10. do 20. 11.", [("2027-11-10", "2027-11-20")]),
        ("17.–19. 11. 2027", [("2027-11-17", "2027-11-19")]),
        ("10.11.–20.11.2027", [("2027-11-10", "2027-11-20")]),
        ("v štvrtok 18.11.", [("2027-11-18", "2027-11-18")]),
        ("minulý štvrtok", [("2027-11-25", "2027-11-25")]),
        ("last Thursday", [("2027-11-25", "2027-11-25")]),
        ("letzten Donnerstag", [("2027-11-25", "2027-11-25")]),
        ("včera", [("2027-11-27", "2027-11-27")]),
    ],
)  # fmt: skip
def test_parser_forms(text, expected):
    assert _w(text) == expected


@pytest.mark.parametrize(
    "text",
    ["CEA 7.9", "od marca 2027", "v novembri", "Kontrola po 5. cykle", "Kedy mám termín v piatok?",
     "Aká je moja krvná skupina?"],
)  # fmt: skip
def test_parser_ignores_non_days(text):
    assert _w(text) == []


def test_year_inference_across_the_year_boundary():
    # asked in January: the last 28 December is in the previous year
    assert _w("28.12.", today=date(2028, 1, 5)) == [("2027-12-28", "2027-12-28")]
    assert _w("28.12. – 3.1.", today=date(2028, 1, 10)) == [("2027-12-28", "2028-01-03")]
    # a day not yet reached this year is last year's
    later = date(2028, 11, 28)
    assert _w("30.11.", today=later) == [("2027-11-30", "2027-11-30")]
    assert dates.infer_year(30, 11, later) == date(later.year - 1, 11, 30)


def test_year_inference_prefers_the_year_with_data():
    data = [date(2027, 3, 2)]
    # most recent 2 March before 2028-06-01 is 2028-03-02, but the data is in 2027
    assert _w("2.3.", today=date(2028, 6, 1), data_days=data) == [("2027-03-02", "2027-03-02")]
    # with data near the recent occurrence, the recent year stays
    near = [date(2028, 3, 3)]
    assert _w("2.3.", today=date(2028, 6, 1), data_days=near) == [("2028-03-02", "2028-03-02")]


def test_a_list_shares_its_explicit_year():
    assert _w("18.11. a 19.11.2027", today=date(2028, 6, 1)) == [
        ("2027-11-18", "2027-11-18"), ("2027-11-19", "2027-11-19")]  # fmt: skip


def test_strip_removes_dates_and_filler():
    assert dates.strip_dates("dokumenty 18.11.2027") == ""
    assert dates.strip_dates("CT brucha 18.11.") == "CT brucha"
    assert dates.strip_dates("Kontrola") == "Kontrola"


def test_window_text():
    a, b = date(2027, 11, 17), date(2027, 11, 19)
    assert dates.window_text(a, b, "sk") == "17.–19. 11. 2027"
    assert dates.window_text(a, a, "sk") == "17. 11. 2027"
    assert dates.window_text(a, b, "en") == "2027-11-17 – 2027-11-19"


# ── the router intent ──


def test_router_intent_pads_every_asked_day():
    plan = router.route("Aké dokumenty sú z 18.11. a 19.11?", router.Vocab(), "2027-11-28", "sk")
    assert plan.intent == "documents_on_dates" and plan.dates_parsed == TWO
    assert plan.windows == [("2027-11-18", "2027-11-18"), ("2027-11-19", "2027-11-19")]
    assert plan.calls == [
        ("search_documents", {"date_from": "2027-11-17", "date_to": "2027-11-19", "limit": 20}),
        ("timeline", {"date_from": "2027-11-17", "date_to": "2027-11-19", "limit": 20}),
        ("search_documents", {"date_from": "2027-11-18", "date_to": "2027-11-20", "limit": 20}),
        ("timeline", {"date_from": "2027-11-18", "date_to": "2027-11-20", "limit": 20}),
    ]


def test_a_lab_code_with_a_date_stays_a_lab_question():
    vocab = router.Vocab(codes={"HGB": {"hemoglob"}})
    assert router.route("Aký bol HGB 18.11.?", vocab, "2027-11-28", "sk").intent == "labs"


def test_german_date_question_takes_the_date_route():
    plan = router.route("Welche Dokumente gibt es vom 3. Juni 2027?", router.Vocab(),
                        "2027-11-28", "de")  # fmt: skip
    assert plan is not None and plan.intent == "documents_on_dates"
    assert router.route("Was war der letzte Befund?", router.Vocab(), "2027-11-28", "de") is None


async def test_neighbouring_day_is_found_and_cited(docs, db, monkeypatch):
    def script(system, user, n):
        assert prompts.DATE_ANSWER_NOTE in system and "Asked days" in user
        block = user.rpartition("Asked days")[2]
        assert f"neighbouring day: doc {docs['lab_new']} (2027-05-04)" in block
        return "Z 4. 5. 2027 je krvný obraz, o deň skôr než ste sa pýtali."

    fake = _fake(monkeypatch, script)
    out = await ask(db, "Aké dokumenty sú z 5.5.?")
    done = out["done"]
    assert done["route"] == "router:documents_on_dates" and done["result"] == "answered"
    assert done["date_intent"] is True and done["dates_parsed"] == ONE
    assert done["model_calls"] == ONE and len(fake.calls) == ONE
    assert any(c["document_id"] == docs["lab_new"] for c in out["citations"])
    assert done["tool_trace"] == [
        {"tool": "search_documents", "arg_keys": ["date_from", "date_to", "limit"]},
        {"tool": "timeline", "arg_keys": ["date_from", "date_to", "limit"]},
    ]


async def test_list_and_range_questions(docs, db, monkeypatch):
    seen: list[str] = []

    def script(system, user, n):
        seen.append(user.rpartition("Asked days")[2])
        return "Dňa 3. 6. 2027 je správa a 15. 7. 2027 je plánované kontrolné CT."

    _fake(monkeypatch, script)
    out = await ask(db, "hľadaj 3.6. a 15.7.")
    assert out["done"]["dates_parsed"] == TWO and out["done"]["tool_calls"] == 4
    block = seen[0]
    assert f"- 2027-06-03: exact: doc {docs['report']} (2027-06-03)" in block
    assert f"- 2027-07-15: exact: planned doc {docs['report']} (2027-07-15)" in block
    out = await ask(db, "Aké dokumenty sú medzi 1. a 5. júnom?")
    assert out["done"]["dates_parsed"] == ONE and out["done"]["tool_calls"] == TWO
    assert "- 2027-06-01 to 2027-06-05: exact:" in seen[1]


# ── document date vs sample date ──


async def _sampled_earlier(db):
    """A lab report dated 2027-04-11 whose sample was taken on 2027-04-08."""
    doc = await _doc(db, A, 9, date(2027, 4, 11), DocumentCategory.LABS, "UstavLipova",
                     "20270411_AlmaVzorova_UstavLipova_Labs_Odber.pdf")  # fmt: skip
    await db.replace_document_facts(patient_id=A, document_id=doc, extracted_by="rule:test",
                                    facts=[_fact("PLT", "2027-04-08", 211, "10^9/L",
                                                 "Trombocyty 211")])  # fmt: skip
    return doc


class _Ctx:
    class _R:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._R(db)


async def test_search_documents_event_dates_is_opt_in(docs, db):
    doc = await _sampled_earlier(db)
    window = {"date_from": "2027-04-07", "date_to": "2027-04-09"}
    with chat_scope(A):
        old = json.loads(await doc_tools.search_documents(_Ctx(db), **window))
        new = json.loads(await doc_tools.search_documents(_Ctx(db), **window,
                                                          match_event_dates=True))  # fmt: skip
    assert old["documents"] == []  # the default keeps the document-date semantics
    (row,) = new["documents"]
    assert row["id"] == doc and row["matched_on"] == "event_date"
    assert row["event_dates"] == ["2027-04-08"]


async def test_sample_date_question_finds_the_later_report(docs, db, monkeypatch):
    doc = await _sampled_earlier(db)

    def script(system, user, n):
        assert f"exact: doc {doc} (2027-04-08, 2027-04-11)" in user
        return "Vzorka z 8. 4. 2027 je v laboratórnej správe z 11. 4. 2027."

    _fake(monkeypatch, script)
    out = await ask(db, "Aké dokumenty sú z 8.4.?")
    assert out["done"]["result"] == "answered"
    assert any(c["document_id"] == doc for c in out["citations"])


# ── argument normalisation of the JSON loop ──


def test_normalize_args_moves_a_date_out_of_text_and_reads_dotted_dates():
    args, n = chat_tools.normalize_args("search_documents", {"text": "dokumenty 3.6.2027"}, TODAY)
    assert args == {"date_from": "2027-06-02", "date_to": "2027-06-04"} and n == ONE
    args, n = chat_tools.normalize_args("search_documents", {"text": "CT 3.6.2027"}, TODAY)
    assert args["text"] == "CT" and args["date_from"] == "2027-06-02"
    args, n = chat_tools.normalize_args(
        "timeline", {"date_from": "02.03.2027", "date_to": "4.5."}, TODAY
    )
    assert args == {"date_from": "2027-03-02", "date_to": "2027-05-04"} and n == TWO
    args, n = chat_tools.normalize_args("timeline", {"date_from": "2027-03-02T08:15:00"}, TODAY)
    assert args == {"date_from": "2027-03-02"} and n == ONE
    args, n = chat_tools.normalize_args("timeline", {"date_from": "2027-03-02"}, TODAY)
    assert n == 0 and chat_tools.clean_args("timeline", args)[1] == []
    # unreadable stays as it was, and clean_args refuses it
    args, n = chat_tools.normalize_args("timeline", {"date_from": "soon"}, TODAY)
    assert n == 0 and chat_tools.clean_args("timeline", args)[1] == ["bad_date_from"]


async def test_json_loop_normalises_a_date_in_text(docs, db, monkeypatch):
    report = docs["report"]

    def script(system, user, n):
        if n == 1:
            return act("tool", name="search_documents", args={"text": "kontrola 3.6.2027"})
        assert '"date_from": "2027-06-02"' in user and f'"id":{report}' in user
        return act("answer", text="Kontrola je v správe z 2027-06-03.")

    _fake(monkeypatch, script)
    out = await ask(db, "Ktorá je tá kontrola?")
    done = out["done"]
    assert done["route"] == "json" and done["result"] == "answered"
    assert done["date_args_normalized"] == ONE and done["date_intent"] is False
    assert done["tool_trace"][0]["arg_keys"] == ["date_from", "date_to", "limit", "text"]


async def test_json_loop_accepts_dotted_dates(docs, db, monkeypatch):
    def script(system, user, n):
        if n == 1:
            return act("tool", name="timeline",
                       args={"date_from": "01.07.2027", "date_to": "31.07.2027"})  # fmt: skip
        assert "2027-07-15" in user
        return act("answer", text="V júli je plánované CT na 2027-07-15.")

    _fake(monkeypatch, script)
    out = await ask(db, "Čo sa dialo v lete?")
    assert out["done"]["tool_errors"] == 0 and out["done"]["date_args_normalized"] == TWO
    assert out["done"]["result"] == "answered"


# ── transparent not-found ──


async def test_not_found_lists_the_searched_days_and_the_nearest_documents(docs, db, monkeypatch):
    fake = _fake(monkeypatch, _seq("should never be called"))
    out = await ask(db, "Aké dokumenty sú z 10.4.?")
    done = out["done"]
    assert done["result"] == "not_found" and done["not_found_reason"] == "no_data"
    assert done["model_calls"] == 0 and fake.calls == []
    text = out["text"]
    assert text.startswith(prompts.NOT_FOUND["sk"])
    assert "Hľadané: dokumenty a udalosti 9.–11. 4. 2027." in text
    assert "Prehľadané: search_documents, timeline." in text
    assert (
        f"Najbližšie dokumenty: [doc {docs['lab_old']}, 2027-03-02] (pred), "
        f"[doc {docs['lab_new']}, 2027-05-04] (po)."
    ) in text
    assert out["citations"] == []


async def test_not_found_in_english(docs, db, monkeypatch):
    _fake(monkeypatch, _seq("never"))
    out = await ask(db, "Which documents are from April 10, 2027?", lang="en")
    assert "Searched: documents and events 2027-04-09 – 2027-04-11." in out["text"]
    assert "Nearest documents:" in out["text"]


# ── diagnostics ──


async def test_diagnostics_carry_keys_and_counts_only(docs, db, monkeypatch):
    _fake(monkeypatch, _seq("Z 4. 5. 2027 je krvný obraz, o deň skôr než ste sa pýtali."))
    out = await ask(db, "Aké dokumenty sú z 5.5.?")
    done = out["done"]
    for key in ("date_intent", "dates_parsed", "date_args_normalized", "tool_trace"):
        assert key in done
    assert "2027" not in json.dumps(done["tool_trace"])
    async with db.db.execute(
        "SELECT output_summary FROM activity_log WHERE tool_name = 'chat_turn'"
    ) as cur:
        (row,) = [dict(r) for r in await cur.fetchall()]
    summary = json.loads(row["output_summary"])
    assert summary["date_intent"] is True and summary["dates_parsed"] == ONE
    assert summary["tool_trace"] == done["tool_trace"]
    assert "2027-05" not in row["output_summary"]


# ── scorecard ──


def test_scorecard_default_set_asks_the_newest_document_day():
    days = [("2027-03-02", 7), ("2027-06-03", 9), ("2027-08-01", 11)]
    qset = chs.build_default([], {}, set(), document_days=days, today=TODAY)
    (q,) = [q for q in qset.questions if q.category == "documents_on_date"]
    assert q.text == "Aké dokumenty sú z 3.6.?" and q.expect == "answer"
    assert q.expect_document_id == 9  # the newest on or before today, never a future one
    empty = chs.build_default([], {}, set())
    assert ("documents_on_date", "no_document_dates") in empty.skipped


def test_scorecard_card_is_met_only_with_a_citation_of_that_document():
    q = chs.Question("q12", "documents_on_date", "Aké dokumenty sú z 3.6.?", "answer",
                     expect_document_id=9)  # fmt: skip
    done = {
        "result": "answered",
        "model_calls": 1,
        "date_intent": True,
        "dates_parsed": 1,
        "date_args_normalized": 0,
        "seconds": 1.0,
        "tool_trace": [{"tool": "search_documents", "arg_keys": ["date_from", "date_to"]}],
    }
    kw = {"recorded_texts": [], "today": TODAY, "lang": "sk", "citation_checks": {},
          "seconds": 1.0, "run": 1}  # fmt: skip
    good = chs.card(q, {"text": "Správa.", "citations": [{"document_id": 9}], "done": done}, **kw)
    bad = chs.card(q, {"text": "Správa.", "citations": [{"document_id": 7}], "done": done}, **kw)
    assert good["expected_met"] and good["expected_document_cited"] is True
    assert not bad["expected_met"] and bad["expected_document_cited"] is False
    assert good["date_intent"] and good["dates_parsed"] == 1
    assert good["tool_trace"] == done["tool_trace"]
    t = chs.totals([good, bad])
    assert t["dates"]["date_intent_turns"] == TWO and t["dates"]["expected_document_cited"] == ONE
    assert t["dates"]["expected_document_turns"] == TWO


def test_phrase_tables_have_every_language():
    for table in (prompts.SEARCHED_DATES, prompts.NEAREST_DOCUMENTS, prompts.BEFORE,
                  prompts.AFTER):  # fmt: skip
        assert set(table) == set(prompts.PHRASE_LANGS)


def test_core_date_matches_classifies_exact_and_neighbouring():
    res = chat_tools.ToolResult("search_documents", {}, True, {"documents": [
        {"id": 5, "document_date": "2027-11-18", "filename": "a.pdf"},
        {"id": 6, "document_date": "2027-11-19", "filename": "b.pdf"},
        {"id": 7, "document_date": "2027-11-21", "filename": "c.pdf",
         "event_dates": ["2027-11-18"]},
    ]}, "")  # fmt: skip
    block, found = core.date_matches([("2027-11-18", "2027-11-18")], [res])
    assert found
    assert "exact: doc 5 (2027-11-18); doc 7 (2027-11-18, 2027-11-21)" in block
    assert "neighbouring day: doc 6 (2027-11-19)" in block
    _block, found = core.date_matches([("2027-12-24", "2027-12-24")], [res])
    assert not found
