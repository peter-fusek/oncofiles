"""Chat answers exercise-program questions (#1353 phase 4).

Locks: the ``exercises`` router intent (keywords, the patient's own exercise
names, one body part as a filter) and that it never steals a lab, date,
institution, report or planned question; ``exercise_program`` in the chat's
read-only allowlist; the compact rows the model sees; grounding of a
repetition count; citations of the source document (unverified items marked);
the transparent not-found without a model call; the scorecard question; the
scripted demo answer.

Everything is invented: an imaginary therapist's words, dates 2027 and later.
"""

from __future__ import annotations

from datetime import date

import pytest

from oncofiles import demo_dashboard
from oncofiles.chat import prompts, router
from oncofiles.chat import scorecard as chs
from oncofiles.chat import tools as chat_tools
from oncofiles.chat.scope import chat_scope
from oncofiles.models import DocumentCategory
from tests.helpers import make_doc
from tests.test_1020_chat_core import (  # noqa: F401 (fixtures)
    TODAY,
    A,
    _chat_state,
    _fake,
    _seq,
    ask,
    seeded,
)

SETS = 4
PER_SIDE = 7
HOLD = 6
PER_WEEK = 2
B_SETS = 5
B_REPS = 11
DAY = "2027-05-17"
DOC_BASE = 40


async def _source(db, n: int, category, day=date(2027, 5, 17)) -> int:
    doc = make_doc(
        file_id=f"gdrive:synthChatExercise{n:04d}",
        gdrive_id=f"synthChatExercise{n:04d}",
        filename=f"20270517_AlmaVzorova_Unknown_Doc{n}.txt",
        original_filename=f"synthetic_{n}.txt",
        document_date=day,
        institution="Unknown",
        category=category,
        mime_type="text/plain",
    )
    return (await db.insert_document(doc, patient_id=A)).id


@pytest.fixture
async def program(seeded, db):  # noqa: F811
    transcript = await _source(db, 1, DocumentCategory.TRANSCRIPT)
    report = await _source(db, 2, DocumentCategory.REPORT)
    await db.insert_exercise_prescription(
        {
            "name_as_spoken": "chrobák",
            "exercise_code": "dead_bug",
            "body_region": "core",
            "side": "alternating",
            "sets": SETS,
            "reps_per_side": PER_SIDE,
            "hold_s": HOLD,
            "frequency_per_week": PER_WEEK,
            "instructions": ["Driek stále pritlačený k podložke"],
            "mistakes": ["Neprehýbať sa v driekovej chrbtici"],
            "prescribed_date": DAY,
            "source_document_id": transcript,
            "source_offset_s": 120.5,
            "evidence": "chrobák, štyri série po sedem na každú stranu",
            "extracted_by": "synthetic-test",
        },
        patient_id=A,
    )
    await db.insert_exercise_prescription(
        {
            "name_as_spoken": "mostík",
            "exercise_code": "glute_bridge",
            "body_region": "hip",
            "sets": B_SETS,
            "reps": B_REPS,
            "frequency_text": "každý druhý deň",
            "prescribed_date": DAY,
            "source_document_id": report,
            "page_number": 1,
            "evidence": f"Mostík {B_SETS} x {B_REPS}, každý druhý deň",
            "extracted_by": "synthetic-test",
            "verification": "machine",
        },
        patient_id=A,
    )
    return {"transcript": transcript, "report": report}


def _vocab(**over) -> router.Vocab:
    vocab = router.Vocab(
        codes={"HGB": {"hemoglob"}, "CEA": set()},
        institutions={"NemocnicaLucnica": {"nemocnicalucnica", "lucnica"}},
        doc_days=[(DAY, 1)],
    )
    for key, value in over.items():
        setattr(vocab, key, value)
    return vocab


def _route(question: str, vocab: router.Vocab | None = None, lang: str | None = None):
    return router.route(question, vocab or _vocab(), TODAY, lang)


# ── router ──


@pytest.mark.parametrize(
    ("question", "region"),
    [
        ("Aké cviky mám robiť?", None),
        ("Na aké partie mám cvičiť a koľko opakovaní?", None),
        ("Koľko sérií mám robiť na bedro?", "hip"),
        ("What exercises should I do for my knee?", "knee"),
        ("How many reps and sets for the lower back?", "lumbar_spine"),
        ("Aké cvičenia mám na lopatky?", "scapula_shoulder_girdle"),
        ("Ukáž mi moju rehabilitáciu", None),
        ("Show my physiotherapy program", None),
    ],
)
def test_exercise_questions_take_the_exercises_route(question, region):
    plan = _route(question)
    assert plan is not None and plan.intent == "exercises", question
    expected = {"body_region": region} if region else {}
    assert plan.calls == [("exercise_program", expected)]


def test_a_named_exercise_of_the_patients_program_routes_without_a_keyword():
    rows = [{"name_as_spoken": "chrobák", "exercise_name_sk": "Chrobák (dead bug)",
             "exercise_name_en": "Dead bug", "exercise_code": "dead_bug"}]  # fmt: skip
    names = router.exercise_names(rows)
    assert {"dead bug", "chrobak"} <= names
    vocab = _vocab(exercises=names)
    assert _route("Ako často mám robiť dead bug?", vocab).intent == "exercises"
    assert _route("Ako často mám robiť chrobáka?", vocab).intent == "exercises"
    # without that exercise in the patient's program: no route (the JSON loop)
    assert _route("Ako často mám robiť dead bug?") is None


@pytest.mark.parametrize(
    ("question", "intent"),
    [
        ("Aká je posledná hodnota CEA?", "labs"),
        ("Ako sa vyvíjal hemoglobín po cvičení?", "labs"),
        ("Aké dokumenty sú z 17.5.2027?", "documents_on_dates"),
        ("Aké cviky mi dali 17.5.2027?", "documents_on_dates"),
        ("Aké cvičenia mám z Nemocnice Lúčnica?", "institution"),
        ("Čo písala správa z rehabilitácie?", "report"),
        ("Kedy mám najbližší termín rehabilitácie?", "planned"),
    ],
)
def test_the_exercises_route_never_steals_other_intents(question, intent):
    assert _route(question).intent == intent, question


@pytest.mark.parametrize(
    "question",
    [
        "Aká je moja krvná skupina?",
        "Ukáž mi opakované CT vyšetrenie",
        "Akú mám diagnózu?",
        "Who set the dose of my medicine?",
    ],
)
def test_other_questions_are_not_exercise_questions(question):
    plan = _route(question)
    assert plan is None or plan.intent != "exercises", question


def test_a_non_sk_en_question_never_takes_the_keyword_route():
    assert _route("Welche Übungen soll ich machen?", lang="de") is None


@pytest.mark.parametrize(
    ("text", "region"),
    [
        ("koleno", "knee"),
        ("na kolená", "knee"),
        ("shoulder blades", "scapula_shoulder_girdle"),
        ("rameno", "shoulder"),
        ("krčná chrbtica", "cervical_spine"),
        ("koleno a bedro", None),
        ("celkovo", None),
    ],
)
def test_body_region_of_names_one_region_or_none(text, region):
    assert router.body_region_of(text) == region


def test_model_arguments_map_body_part_words_to_a_region_code():
    def norm(value):
        return chat_tools.normalize_args("exercise_program", {"body_region": value}, TODAY)

    assert norm("knee") == ({"body_region": "knee"}, 0)
    assert norm("lower back") == ({"body_region": "lumbar_spine"}, 1)
    assert norm("Koleno") == ({"body_region": "knee"}, 1)
    assert norm("something else") == ({}, 1)  # unknown: the whole program, never a guess


def test_exercise_program_is_in_the_read_only_allowlist():
    assert "exercise_program" in chat_tools.CHAT_TOOLS
    assert chat_tools.SPECS["exercise_program"].params == {"body_region": chat_tools.Param("str")}
    assert "exercise_program(body_region: str)" in chat_tools.tools_text()


# ── what the model sees ──


def _item(n: int, **over) -> dict:
    item = {
        "name": {"sk": f"Cvik {n}", "en": f"Exercise {n}"},
        "side": "both",
        "dose": {"sets": SETS, "reps_per_side": PER_SIDE, "hold_s": float(HOLD)},
        "frequency": {"per_week": float(PER_WEEK)},
        "instructions": ["Pomaly a s výdychom"],
        "mistakes": ["Nedvíhať panvu"],
        "prescribed_date": DAY,
        "source_document_id": DOC_BASE + n,
        "verification": "unverified",
        "unverified": True,
    }
    item.update(over)
    return item


def test_render_is_one_line_per_exercise_with_dose_frequency_and_source():
    data = {
        "count": len(("core", "hip")),
        "groups": [
            {"body_region": "core", "label": {"sk": "Stred tela (core)", "en": "Core"},
             "exercises": [_item(1)]},
            {"body_region": "hip", "label": {"sk": "Bedro", "en": "Hip"},
             "exercises": [_item(2, verification="machine", unverified=False,
                                 dose={"sets": B_SETS, "reps": B_REPS},
                                 frequency={"text": "každý druhý deň"})]},
        ],
    }  # fmt: skip
    text = chat_tools.render("exercise_program", data)
    lines = text.splitlines()
    one, two = 1, 2
    assert lines[0].startswith(f"exercise_program: {two} exercises ({one} unverified")
    assert chat_tools.EXERCISE_COLUMNS in lines[0]
    assert (
        f"Cvik {one} / Exercise {one} (both) | Core / Stred tela (core) | {SETS} sets, "
        f"{PER_SIDE} reps per side, hold {HOLD} s | {PER_WEEK}x per week | {DAY} | "
        f"doc:{DOC_BASE + one} | (unverified)"
    ) in lines
    assert (
        f"Cvik {two} / Exercise {two} (both) | Hip / Bedro | {B_SETS} sets, {B_REPS} reps | "
        f'"každý druhý deň" | {DAY} | doc:{DOC_BASE + two}'
    ) in lines
    assert '  instructions: "Pomaly a s výdychom"' in lines
    assert '  mistakes to avoid: "Nedvíhať panvu"' in lines


def test_render_over_budget_drops_quotes_then_summarises_the_last_exercises():
    many = [_item(n, instructions=["x" * 100], mistakes=["y" * 100]) for n in range(40)]
    data = {"count": 40, "groups": [{"body_region": "core", "label": {"en": "Core"},
                                     "exercises": many}]}  # fmt: skip
    text = chat_tools.render("exercise_program", data)
    assert len(text.encode()) <= chat_tools.RESULT_MAX_BYTES
    assert "instructions:" not in text and "Cvik 0 /" in text
    assert chat_tools.OMITTED_MARK in text and "more exercises to fit" in text


async def test_tool_result_names_the_source_document_and_cites_it(program, db):
    with chat_scope(A):
        result = await chat_tools.run_tool(db, "exercise_program", {})
    assert result.ok and result.data["count"] == len(program)
    assert f"doc:{program['transcript']}" in result.text
    assert f"doc:{program['report']}" in result.text
    assert "source_ref" not in result.text and "speakable" not in result.text
    cands = chat_tools.citation_candidates([result])
    by_doc = {c.document_id: c for c in cands}
    assert by_doc[program["transcript"]].verification == "unverified"
    assert by_doc[program["transcript"]].label == "Dead bug"  # never a dict as a label
    assert by_doc[program["report"]].verification == "machine"


# ── end to end through the core ──


async def test_exercise_question_is_answered_with_cited_unverified_source(program, db, monkeypatch):
    doc = program["transcript"]
    fake = _fake(monkeypatch, _seq(
        f"Chrobák (stred tela): {SETS} série po {PER_SIDE} opakovaní na každú stranu, "
        f"výdrž {HOLD} sekúnd, {PER_WEEK}-krát týždenne [doc {doc}] (neoverené)."
    ))  # fmt: skip
    out = await ask(db, "Aké cviky mám robiť a koľko opakovaní?")
    done = out["done"]
    assert done["route"] == "router:exercises" and done["model_calls"] == 1
    assert done["result"] == "answered" and done["grounding"]["ungrounded"] == 0
    assert "TOOL RESULT exercise_program({}):" in fake.calls[0]["user"]
    assert prompts.EXERCISE_ANSWER_NOTE in fake.calls[0]["system"]
    cited = {c["document_id"]: c for c in out["citations"]}
    assert doc in cited and cited[doc]["unverified"] is True
    assert prompts.UNVERIFIED_NOTE["sk"] in out["text"]
    assert "tool:exercise_program" in out["statuses"]


async def test_a_repetition_count_not_in_the_program_is_never_shown(program, db, monkeypatch):
    doc = program["transcript"]
    invented = PER_SIDE * B_REPS  # a count the program never holds
    wrong = f"Chrobák: {SETS} série po {invented} opakovaní [doc {doc}]."
    _fake(monkeypatch, _seq(wrong, wrong))
    out = await ask(db, "Koľko opakovaní chrobáka mám robiť?")
    assert out["done"]["route"] == "router:exercises"
    assert out["done"]["grounding"]["ungrounded"] >= 1
    assert str(invented) not in out["text"]


async def test_a_body_part_without_exercises_shows_the_whole_program(program, db, monkeypatch):
    fake = _fake(monkeypatch, _seq("Pre koleno v programe nie je žiadny cvik; sú tam cviky "
                                   "na stred tela a bedro [doc 1]."))  # fmt: skip
    out = await ask(db, "Aké cviky mám robiť na koleno?")
    assert out["done"]["route"] == "router:exercises"
    user = fake.calls[0]["user"]
    assert 'TOOL RESULT exercise_program({"body_region": "knee"})' in user
    assert "TOOL RESULT exercise_program({}):" in user and "Chrob" in user


async def test_no_program_is_the_transparent_not_found_without_a_model_call(
    seeded,  # noqa: F811
    db,
    monkeypatch,
):
    fake = _fake(monkeypatch, _seq("nesmie sa volať"))
    out = await ask(db, "Aké cviky mám robiť?")
    done = out["done"]
    assert done["route"] == "router:exercises" and done["model_calls"] == 0 and not fake.calls
    assert done["result"] == "not_found" and done["not_found_reason"] == "no_data"
    assert prompts.NOT_FOUND["sk"] in out["text"] and "exercise_program" in out["text"]
    assert out["citations"] == []


async def test_a_capitalised_exercise_name_is_not_another_person(program, db, monkeypatch):
    doc = program["transcript"]
    _fake(monkeypatch, _seq(f"Dead bug: {PER_WEEK}-krát týždenne [doc {doc}] (neoverené)."))
    out = await ask(db, "Ako často mám robiť Dead Bug?")
    assert out["done"]["route"] == "router:exercises" and out["done"]["result"] == "answered"


# ── scorecard ──


def test_scorecard_asks_for_the_exercise_program_only_when_there_is_one():
    without = chs.build_default([], {}, set())
    assert ("exercise_program", "no_exercise_program") in without.skipped
    assert all(q.category != "exercise_program" for q in without.questions)
    built = chs.build_default([], {}, set(), exercise_document_id=77)
    q = next(q for q in built.questions if q.category == "exercise_program")
    assert q.id == "q15" and q.expect == "answer" and q.expect_document_id == 77
    assert router.route(q.text, _vocab(), TODAY).intent == "exercises"
    assert chs.DEFAULT_SET_VERSION == "default-v6"


# ── demo ──


def test_demo_script_answers_the_exercise_question_from_its_invented_program():
    entry = next(e for e in demo_dashboard.CHAT_SCRIPT if e["status"] == ["exercise_program"])
    assert entry["q"].startswith("Aké cviky") and "exercises" in entry["q_en"]
    assert [c["document_id"] for c in entry["citations"]] == [7]
    assert entry["citations"][0]["unverified"] is True
    assert "neoverené" in entry["text"] and "unverified" in entry["text_en"]
    for word in ("dead bug", "bird dog", "monster walk"):
        assert word in entry["text"] and word in entry["text_en"]
    assert {"sk": entry["q"], "en": entry["q_en"]} in demo_dashboard.CHAT_SUGGESTIONS
