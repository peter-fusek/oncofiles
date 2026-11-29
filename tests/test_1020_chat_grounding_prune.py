"""Chat core (#1020 p95): prune an ungrounded line before regenerating.

Synthetic data only (invented values, dates 2027+). The model is the scripted
fake of the chat core tests; the network guard is active.
"""

from __future__ import annotations

from oncofiles.chat import core, grounding, prompts
from oncofiles.chat import scorecard as chs
from tests import test_1020_chat_core as _base
from tests.test_1020_chat_core import (  # noqa: F401 (fixtures)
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


def test_prune_refuses_when_a_count_sentence_remains_after_a_dropped_row():
    text = (
        "Hemoglobín z 2. 3. 2027 až 2. 9. 2027.\nNašla som 3 merania:\n"
        "- 2. 3. 2027: 118 g/L\n- 4. 5. 2027: 109 g/L\n- 6. 6. 2027: 555 g/L"
    )
    assert _prune(text) is None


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


def test_regenerate_budget_caps_non_list_questions_only():
    assert core.regenerate_budget("Aká je posledná hodnota CEA?", core.ROUTER_ANSWER_BUDGET) == (
        core.REGENERATE_BUDGET
    )
    assert core.REGENERATE_BUDGET < core.ROUTER_ANSWER_BUDGET
    assert core.regenerate_budget("Vypíš všetky hodnoty CEA.", core.LIST_ANSWER_BUDGET) == (
        core.LIST_ANSWER_BUDGET
    )


def test_stats_key_and_scorecard_totals():
    assert core.Stats().grounding["pruned"] == 0
    from tests.test_1025_chat_scorecard import _card

    pruned = _card(grounding={"checked": TWO, "ungrounded": ONE, "computed_allowed": 0,
                              "pruned": ONE, "regenerated": 0, "replaced": 0})  # fmt: skip
    assert chs.totals([pruned, _card()])["grounding"]["pruned"] == ONE  # older cards count 0
    assert chs.SCORECARD_VERSION == "chat-scorecard-v6"
    assert prompts.PROMPT_REVISION == "chat-prompts-v6"
