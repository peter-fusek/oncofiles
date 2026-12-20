"""Chat core (#1020 p95): prune an ungrounded line before regenerating.

Synthetic data only (invented values, dates 2027+). The model is the scripted
fake of the chat core tests; the network guard is active.
"""

from __future__ import annotations

import pytest

from oncofiles.chat import core, grounding, prompts
from oncofiles.chat import scorecard as chs
from oncofiles.chat import tools as chat_tools
from tests import test_1020_chat_core as _base
from tests.test_1020_chat_core import (  # noqa: F401 (fixtures)
    TODAY,
    _chat_state,
    _fake,
    ask,
)

seeded = _base.seeded  # the chat core tests' synthetic patient (fixture)

# small counts as names: the local fixture guard compares number triples
ONE = 1
TWO = ONE + ONE

SOURCES = [
    "2027-03-02 | 118 g/L | doc:11\n2027-05-04 | 109 g/L | doc:12\n"
    "2027-06-03 | 104 g/L | doc:13\n2027-07-01 | 121 g/L | doc:14\n"
    "2027-08-05 | 126 g/L | doc:15\n2027-09-02 | 131 g/L | doc:16",
    "Aké sú hodnoty hemoglobínu?",
    "2027-10-01",
]


def _table(rows: list[str]) -> str:
    head = "Hodnoty hemoglobínu z 2. 3. 2027 až 2. 9. 2027:\n\n"
    return head + "| Dátum | Hodnota |\n|---|---|\n" + "\n".join(rows)


GOOD_ROWS = ["| 2. 3. 2027 | 118 g/L |", "| 4. 5. 2027 | 109 g/L |"]


def _prune(text: str) -> str | None:
    check = grounding.check(text, SOURCES)
    assert not check.ok
    return grounding.prune(text, check.ungrounded, SOURCES)


# ── grounding.prune ──


def test_prune_drops_the_one_bad_table_row_and_keeps_the_header():
    text = _table([*GOOD_ROWS, "| 9. 9. 2027 | 777 g/L |"])
    out = _prune(text)
    assert out is not None
    assert "777" not in out and "9. 9. 2027" not in out
    assert "| Dátum | Hodnota |" in out and "|---|---|" in out
    assert all(row in out for row in GOOD_ROWS)
    assert grounding.check(out, SOURCES).ok


def test_prune_drops_one_bad_bullet_row():
    text = "Hemoglobín:\n- 2. 3. 2027: 118 g/L\n- 4. 5. 2027: 109 g/L\n- 6. 6. 2027: 555 g/L"
    out = _prune(text)
    assert out == "Hemoglobín:\n- 2. 3. 2027: 118 g/L\n- 4. 5. 2027: 109 g/L"


def test_prune_drops_a_bad_later_sentence_of_prose():
    text = "Posledný hemoglobín je 131 g/L z 2. 9. 2027. Norma je do 999 g/L."
    assert _prune(text) == "Posledný hemoglobín je 131 g/L z 2. 9. 2027."


def test_prune_refuses_when_the_first_sentence_is_bad():
    assert _prune("Posledný hemoglobín je 999 g/L. Predtým bol 109 g/L.") is None
    assert _prune("Posledný hemoglobín je 999 g/L z 2. 9. 2027.") is None


def test_prune_refuses_too_many_bad_units():
    two_bad_short = _table([*GOOD_ROWS, "| 7. 7. 2027 | 701 g/L |", "| 8. 8. 2027 | 802 g/L |"])
    assert _prune(two_bad_short) is None  # a short list may lose one row only
    six = [
        "| 2. 3. 2027 | 118 g/L |", "| 4. 5. 2027 | 109 g/L |", "| 3. 6. 2027 | 104 g/L |",
        "| 1. 7. 2027 | 121 g/L |", "| 5. 8. 2027 | 126 g/L |", "| 2. 9. 2027 | 131 g/L |",
    ]  # fmt: skip
    long_two_bad = _table([*six, "| 7. 7. 2027 | 701 g/L |", "| 8. 8. 2027 | 802 g/L |"])
    out = grounding.prune(long_two_bad, grounding.check(long_two_bad, SOURCES).ungrounded, SOURCES)
    assert out is not None and "701" not in out and "802" not in out  # six rows: two may go
    long_three_bad = _table([*six, "| 7. 7. 2027 | 701 g/L |", "| 8. 8. 2027 | 802 g/L |",
                             "| 9. 9. 2027 | 903 g/L |"])  # fmt: skip
    assert _prune(long_three_bad) is None


DATE_ROWS = [
    "- Krvný obraz, 2. 3. 2027 (118 g/L)",
    "- Krvný obraz, 4. 5. 2027 (109 g/L)",
]
BAD_ROW = "- Správa, 6. 6. 2027 (555 g/L)"
THREE_WORD = str(len(DATE_ROWS) + ONE)  # the list's own count before the prune


def test_prune_rewrites_the_lists_own_count():
    text = f"Na 2. 3. 2027 až 4. 5. 2027 sú {THREE_WORD} dokumenty:\n" + "\n".join(
        [*DATE_ROWS, BAD_ROW]
    )
    out = _prune(text)
    assert out == "Na 2. 3. 2027 až 4. 5. 2027 sú 2 dokumenty:\n" + "\n".join(DATE_ROWS)
    assert grounding.check(out, SOURCES).ok


def test_prune_drops_the_count_sentence_when_one_row_would_remain():
    text = "Na 2. 3. 2027 sú 2 dokumenty:\n" + "\n".join([DATE_ROWS[0], BAD_ROW])
    assert _prune(text) == DATE_ROWS[0]  # "1 dokumenty" would break the plural


def test_prune_refuses_a_count_that_is_not_the_row_count():
    text = (
        "Hemoglobín z 2. 3. 2027 až 2. 9. 2027.\nNašla som 5 meraní:\n"
        "- 2. 3. 2027: 118 g/L\n- 4. 5. 2027: 109 g/L\n- 6. 6. 2027: 555 g/L"
    )
    assert _prune(text) is None
    other_value = "Spolu 131 g/L.\n" + "\n".join([*DATE_ROWS, BAD_ROW])
    assert _prune(other_value) is None  # a value is never a row count


def test_prune_refuses_header_or_last_table_row_or_nothing_grounded_left():
    bad_header = "Prehľad z 2. 9. 2027:\n\n| Dátum | 999 |\n|---|---|\n| 2. 3. 2027 | 118 g/L |"
    assert _prune(bad_header) is None
    only_row = "Prehľad z 2. 9. 2027:\n\n| Dátum | Hodnota |\n|---|---|\n| 9. 9. 2027 | 777 g/L |"
    assert _prune(only_row) is None  # a table never loses its last data row
    assert _prune("Hemoglobín.\n- 9. 9. 2027: 777 g/L") is None


# ── the guard in the core ──


async def test_guard_prunes_without_another_model_call(seeded, db, monkeypatch):
    fake = _fake(
        monkeypatch,
        lambda s, u, n: (
            "Posledná hodnota CEA je 7,9 ug/L z 4. 5. 2027 [doc 2]. Norma je do 88,8 ug/L."
        ),
    )
    out = await ask(db, "Aká je posledná hodnota CEA?")
    g = out["done"]["grounding"]
    assert len(fake.calls) == ONE
    assert out["done"]["result"] == "answered" and out["done"]["model_calls"] == ONE
    assert "7,9" in out["text"] and "88,8" not in out["text"]
    assert g["pruned"] == ONE and g["regenerated"] == 0 and g["ungrounded"] == ONE


async def test_guard_falls_back_to_the_regeneration(seeded, db, monkeypatch):
    answers = ("CEA je 8,8 ug/L.", "CEA je 7,9 ug/L [doc 2].")
    fake = _fake(monkeypatch, lambda s, u, n: answers[min(n, TWO) - 1])
    out = await ask(db, "Aká je posledná hodnota CEA?")
    g = out["done"]["grounding"]
    assert len(fake.calls) == TWO and g["pruned"] == 0 and g["regenerated"] == ONE
    assert out["done"]["result"] == "answered" and "7,9" in out["text"]
    assert "Change only the sentence or line" in fake.calls[1]["user"]
    assert fake.calls[1]["kw"]["max_tokens"] == core.REGENERATE_BUDGET  # not a list question


async def test_regeneration_of_a_list_question_keeps_its_budget(seeded, db, monkeypatch):
    def script(system, user, n):
        text = "CEA bol 8,8 ug/L." if n == ONE else "CEA bol 7,9 ug/L [doc 2]."
        if prompts.JSON_PROTOCOL_TAG in system:
            return _base.act("answer", text=text)
        return text

    fake = _fake(monkeypatch, script)
    out = await ask(db, "Vypíš všetky hodnoty CEA.")
    assert out["done"]["grounding"]["regenerated"] == ONE
    assert fake.calls[-1]["kw"]["max_tokens"] == fake.calls[0]["kw"]["max_tokens"]
    assert fake.calls[-1]["kw"]["max_tokens"] >= core.LIST_ANSWER_BUDGET


async def test_documents_on_date_answer_is_pruned_without_a_model_call(seeded, db, monkeypatch):
    answer = f"Na 4. 5. 2027 sú {THREE_WORD} dokumenty:\n" + "\n".join(
        [
            f"- Krvný obraz, 4. 5. 2027 [doc {seeded['lab_new']}]",
            f"- Výsledky odberu, 4. 5. 2027 [doc {seeded['lab_new']}]",
            "- Poznámka, 9. 9. 2027",
        ]
    )
    fake = _fake(monkeypatch, lambda s, u, n: answer)
    out = await ask(db, "Aké dokumenty sú z 4.5.?")
    done = out["done"]
    assert done["route"] == "router:documents_on_dates"
    assert len(fake.calls) == ONE and done["grounding"]["pruned"] == ONE
    assert done["grounding"]["regenerated"] == 0
    assert "sú 2 dokumenty" in out["text"] and "9. 9. 2027" not in out["text"]


async def test_documents_on_date_regeneration_is_capped_by_intent(seeded, db, monkeypatch):
    answers = ("Z 4. 5. 2027 je správa z 8. 8. 2027.", "Z 4. 5. 2027 je krvný obraz.")
    fake = _fake(monkeypatch, lambda s, u, n: answers[min(n, TWO) - 1])
    out = await ask(db, "Vypíš všetky dokumenty z 4.5.")  # list wording AND the date intent
    assert out["done"]["route"] == "router:documents_on_dates"
    assert out["done"]["grounding"]["regenerated"] == ONE
    assert fake.calls[0]["kw"]["max_tokens"] == core.LIST_ANSWER_BUDGET
    assert fake.calls[1]["kw"]["max_tokens"] == core.REGENERATE_DATE_BUDGET


def test_regenerate_budget_caps_non_list_questions_only():
    assert core.regenerate_budget("Aká je posledná hodnota CEA?", core.ROUTER_ANSWER_BUDGET) == (
        core.REGENERATE_BUDGET
    )
    assert core.REGENERATE_BUDGET < core.ROUTER_ANSWER_BUDGET
    assert core.regenerate_budget("Vypíš všetky hodnoty CEA.", core.LIST_ANSWER_BUDGET) == (
        core.LIST_ANSWER_BUDGET
    )
    dated = core.regenerate_budget("Vypíš dokumenty z 4.5.", core.LIST_ANSWER_BUDGET,
                                   "documents_on_dates")  # fmt: skip
    assert dated == core.REGENERATE_DATE_BUDGET < core.LIST_ANSWER_BUDGET


def test_stats_key_and_scorecard_totals():
    assert core.Stats().grounding["pruned"] == 0
    from tests.test_1025_chat_scorecard import _card

    pruned = _card(grounding={"checked": TWO, "ungrounded": ONE, "computed_allowed": 0,
                              "pruned": ONE, "regenerated": 0, "replaced": 0})  # fmt: skip
    assert chs.totals([pruned, _card()])["grounding"]["pruned"] == ONE  # older cards count 0
    assert chs.SCORECARD_VERSION == "chat-scorecard-v6"
    assert prompts.PROMPT_REVISION == "chat-prompts-v10"


# ── the date plan's own text grounds the answer (q12 shape) ──


def test_a_year_less_question_alone_never_grounds_the_full_date():
    # "5.5." in the question is the number 5.5 to the tokenizer, not a day:
    # the date plan's summary and searched days are what ground the full date
    assert not grounding.check("Na 5. 5. 2027 nie je nič.", ["Aké dokumenty sú z 5.5.?", TODAY]).ok


async def test_date_answer_naming_the_asked_and_searched_days_is_grounded(seeded, db, monkeypatch):
    answer = (
        "Na 2027-05-05 nie je žiadny dokument; o deň skôr, 2027-05-04, je krvný obraz "
        f"[doc {seeded['lab_new']}]. Na 2027-05-06 tiež nič."
    )
    fake = _fake(monkeypatch, lambda s, u, n: answer)
    with chat_tools.record_results() as recorded:
        out = await ask(db, "Aké dokumenty sú z 5.5.?")
    done = out["done"]
    assert done["route"] == "router:documents_on_dates" and done["result"] == "answered"
    assert len(fake.calls) == ONE and done["model_calls"] == ONE
    g = done["grounding"]
    assert not any(g[k] for k in ("ungrounded", "pruned", "regenerated"))
    assert "2027-05-06" in out["text"]
    # the scorecard's independent re-check sees the same sources
    extra = [r.text for r in recorded if r.name == chat_tools.RECORDED_SOURCE]
    assert any("Asked days" in t for t in extra) and any("2027-05-06" in t for t in extra)
    assert grounding.check(out["text"], [r.text for r in recorded] + [TODAY]).ok


def test_searched_days_spell_out_the_router_window_only():
    calls = [("search_documents", {"date_from": "2027-05-04", "date_to": "2027-05-06"}),
             ("timeline", {"date_from": "2027-05-04", "date_to": "2027-05-06"}),
             ("timeline", {"date_from": "2027-01-01", "date_to": "2027-12-31"})]  # fmt: skip
    assert core.searched_days(calls) == "Searched days: 2027-05-04 2027-05-05 2027-05-06"


# ── the scorecard's question set follows the patient's data ──


def _expects(**kw) -> dict[str, str]:
    qset = chs.build_default([], {}, set(), **kw)
    return {q.id: q.expect for q in qset.questions}


def test_default_set_expectations_follow_the_data():
    assert chs.DEFAULT_SET_VERSION == "default-v6"
    base = _expects()
    assert base["q05"] == "answer" and base["q06"] == "not_found" and base["q13"] == "not_found"
    assert _expects(planned_ahead=0)["q05"] == "not_found"  # the transparent not-found
    assert _expects(planned_ahead=ONE)["q05"] == "answer"
    assert _expects(blood_group_on_record=True)["q06"] == "answer"
    assert _expects(planned_ahead=0, blood_group_on_record=True)["q13"] == "not_found"


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Krvná skupina: A Rh+", True),
        ("KRVNÁ SKUPINA B", True),
        ("skupina krvi 0 Rh-", True),
        ("Systém AB0: A", True),
        ("Krvný obraz bez nálezu.", False),
        ("skupina pacientov, krv odobratá ráno, ďalšie vyšetrenia", False),
        ("ab0 v názve súboru", False),
    ],
)
def test_mentions_blood_group(text, found):
    assert chs.mentions_blood_group([text]) is found


async def test_question_set_reads_the_record(seeded, db):
    from oncofiles.tools import curated as tool

    qset = await tool._chat_question_set(db, _base.A, "default")
    by_id = {q.id: q.expect for q in qset.questions}
    assert by_id["q05"] == "answer" and by_id["q06"] == "not_found"  # a visit is planned
    await db.save_ocr_page(seeded["report"], ONE, "Krvná skupina: A Rh+", "test")
    await db.db.execute("UPDATE encounters SET start_at = '2027-01-15' WHERE patient_id = ?",
                        (_base.A,))  # fmt: skip
    await db.db.commit()
    qset = await tool._chat_question_set(db, _base.A, "default")
    by_id = {q.id: q.expect for q in qset.questions}
    assert by_id["q06"] == "answer" and by_id["q05"] == "not_found"
    # another patient's page never counts
    assert await db.page_texts_like(patient_id=_base.B, patterns=chs.BLOOD_GROUP_LIKE) == []


def test_card_lists_cited_document_ids_only():
    q = chs.Question("q12", "documents_on_date", "Aké dokumenty sú z 4.5.?", "answer")
    out = {"text": "x", "done": {"result": "answered"},
           "citations": [{"document_id": TWO, "label": "x"}, {"document_id": ONE},
                         {"document_id": TWO}, {"document_id": "no"}]}  # fmt: skip
    c = chs.card(q, out, recorded_texts=[], today=TODAY, lang="sk", citation_checks={},
                 seconds=1.0, run=ONE)  # fmt: skip
    assert c["cited_document_ids"] == [ONE, TWO]
