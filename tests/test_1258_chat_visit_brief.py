"""Chat answers "what is new since my last visit" (#1258).

Locks: the ``visit_brief`` router intent (SK / EN phrases, a named place as
the brief's anchor) and that it never steals a lab or date question;
``visit_brief`` in the chat's read-only allowlist; the compact sections the
model sees (every item with ``doc:<id>``, unverified and generic flags said,
the caregiver's questions as notes); citations of the documents; an answer
end to end through the core with the answer note.

Synthetic data only (the #1020 chat fixture: invented values, dates 2027).
"""

from __future__ import annotations

from datetime import date

import pytest

from oncofiles.chat import prompts, router
from oncofiles.chat import tools as chat_tools
from oncofiles.chat.scope import chat_scope
from oncofiles.tools import visit_brief as vb
from tests.test_1020_chat_core import (  # noqa: F401 (fixtures)
    TODAY,
    A,
    _chat_state,
    _fake,
    _seq,
    ask,
    seeded,
)

WINDOW_START = "2027-03-07"  # TODAY minus the default 90 days (no past visit in the fixture)


@pytest.fixture(autouse=True)
def _brief_today(monkeypatch):
    monkeypatch.setattr(vb, "_today", lambda: date.fromisoformat(TODAY))


# ── router ──


@pytest.mark.parametrize(
    "question",
    [
        "Čo je nové od poslednej návštevy?",
        "co noveho?",
        "Čo nové?",
        "Pripravujem sa pred návštevou u lekára, čo mám vedieť?",
        "Čo sa zmenilo od mojej poslednej kontroly?",
        "What is new since my last visit?",
        "What changed before my next appointment?",
    ],
)
def test_visit_brief_questions_take_the_visit_brief_route(question):
    plan = router.route(question, router.Vocab(), TODAY, "sk")
    assert plan is not None and plan.intent == "visit_brief"
    assert plan.calls == [("visit_brief", {})]


def test_a_named_place_becomes_the_anchor_not_a_document_list():
    vocab = router.Vocab(institutions={"UstavLipova": {"ustavlipova"}})
    plan = router.route("Čo je nové od poslednej návštevy v UstavLipova?", vocab, TODAY, "sk")
    assert plan.intent == "visit_brief"
    assert plan.calls == [("visit_brief", {"institution": "UstavLipova"})]


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        ("Aký je HGB od poslednej návštevy?", "labs"),
        ("Aké dokumenty sú z 3. 5. 2027?", "documents_on_dates"),
        ("Kedy mám ďalšiu kontrolu?", "planned"),
    ],
)
def test_the_visit_brief_route_never_steals_lab_or_date_questions(question, intent):
    vocab = router.Vocab(codes={"HGB": {"HGB", "hemoglobin"}})
    plan = router.route(question, vocab, TODAY, "sk")
    assert plan is not None and plan.intent == intent


def test_an_open_since_day_becomes_the_brief_start():
    plan = router.route("Čo je nové od 3. 5. 2027?", router.Vocab(), TODAY, "sk")
    assert plan.intent == "visit_brief"
    assert plan.calls == [("visit_brief", {"since": "2027-05-03"})]


def test_visit_brief_is_in_the_read_only_allowlist():
    assert "visit_brief" in chat_tools.CHAT_TOOLS
    assert chat_tools.SPECS["visit_brief"].params == {
        "since": chat_tools.Param("date"),
        "institution": chat_tools.Param("str"),
    }
    assert "visit_brief(since: date, institution: str)" in chat_tools.tools_text()


# ── what the model sees ──


async def test_tool_result_is_compact_sections_with_sources(seeded, db):  # noqa: F811
    with chat_scope(A):
        result = await chat_tools.run_tool(db, "visit_brief", {})
    assert result.ok, result.error
    text = result.text
    assert text.startswith(f"visit_brief: since {WINDOW_START} (default_window)")
    assert f"doc:{seeded['lab_new']}" in text and f"doc:{seeded['lab_old']}" in text
    hgb = next(line for line in text.splitlines() if line.startswith("- HGB"))
    assert "109" in hgb and "previous: 118" in hgb
    wbc = next(line for line in text.splitlines() if line.startswith("- WBC"))
    assert "(unverified)" in wbc
    assert "MY QUESTIONS (the caregiver's own notes, not facts)" in text
    assert "source_ref" not in text and "dashboard_url" not in text
    assert len(text.encode()) <= chat_tools.result_budget("visit_brief")
    cited = {c.document_id for c in chat_tools.citation_candidates([result])}
    assert {seeded["lab_new"], seeded["report"]} <= cited


def test_render_over_budget_cuts_and_says_so():
    codes = [
        {
            "code": f"C{n}",
            "name_en": f"Code {n}",
            "values": [
                {"value": n, "unit": "g/L", "at": "2027-05-04", "source_ref": {"document_id": n}}
                for _ in range(5)
            ],  # fmt: skip
            "previous": None,
        }
        for n in range(80)
    ]
    data = {"window_start": WINDOW_START, "since": WINDOW_START, "since_source": "argument",
            "today": TODAY, "lab_values": {"codes": codes}}  # fmt: skip
    text = chat_tools.render("visit_brief", data)
    assert len(text.encode()) <= chat_tools.result_budget("visit_brief")
    assert chat_tools.OMITTED_MARK in text


def test_a_generic_flag_is_said_in_words():
    point = {"value": 7.9, "unit": "ug/L", "flag": "H", "flag_source": "generic",
             "at": "2027-05-04", "source_ref": {"document_id": 2}}  # fmt: skip
    assert "[H, generic range: the lab printed none]" in chat_tools._brief_value(point)


# ── end to end through the core ──


async def test_visit_brief_question_is_answered_with_cited_sources(seeded, db, monkeypatch):  # noqa: F811
    lab_new, lab_old = seeded["lab_new"], seeded["lab_old"]
    fake = _fake(monkeypatch, _seq(
        f"Od 7. 3. 2027: hemoglobín 109 g/L [doc {lab_new}], predtým 118 g/L [doc {lab_old}]."
    ))  # fmt: skip
    out = await ask(db, "Čo je nové od poslednej návštevy?")
    done = out["done"]
    assert done["route"] == "router:visit_brief" and done["model_calls"] == 1
    assert done["result"] == "answered" and done["grounding"]["ungrounded"] == 0
    assert "TOOL RESULT visit_brief({}):" in fake.calls[0]["user"]
    assert prompts.VISIT_BRIEF_ANSWER_NOTE in fake.calls[0]["system"]
    assert lab_new in {c["document_id"] for c in out["citations"]}
    assert "tool:visit_brief" in out["statuses"]


def test_answer_note_forbids_judgement_and_advice():
    note = prompts.VISIT_BRIEF_ANSWER_NOTE
    assert "Never judge a value or a change" in note and "never suggest what to do" in note
    assert prompts.PROMPT_REVISION == "chat-prompts-v10"
