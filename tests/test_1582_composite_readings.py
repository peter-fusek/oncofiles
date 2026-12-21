# ruff: noqa: F811 - pytest fixtures imported from the #1560 tests
"""#1582: a reading said as several numbers ("krvný tlak 128/82").

No composite mapping is hardcoded: a learned row (``fact_code_composites``)
splits deterministically; without one, the local model may propose the parts
(switch ``HEALTH_FACTS_LLM_ASSIST``), and only a deterministic validation
decides. The model here is a fake ``curated.llm.chat`` (no network).

Everything is invented: values and dates (2027+).
"""

from __future__ import annotations

import json

import pytest

from oncofiles import chat_split, chat_tidy
from oncofiles.curated import llm
from tests.chat_tidy_fixtures import TODAY as TIDY_TODAY
from tests.chat_tidy_fixtures import VOCAB_ROWS
from tests.test_health_facts_tools import (  # noqa: F401 - fixtures
    A,
    _all,
    _env,
    hdb,
    oauth,
    preview,
    retract,
    save,
)

SPAN = "krvný tlak bol dnes ráno 128/82 mmHg"
SPAN_NO_UNIT = "krvný tlak bol dnes ráno 128/82"
BP_ANSWER = json.dumps({"components": [{"code": "BP_SYS"}, {"code": "BP_DIA"}]})


def bp_item(ext: str = "e-bp-1", *, span: str = SPAN, value: str = "128/82",
            unit: str | None = "mmHg", name: str = "krvný tlak") -> dict:  # fmt: skip
    out = {
        "external_id": ext,
        "kind": "vital_sign",
        "name_as_said": name,
        "said_span": span,
        "value_as_said": value,
        "when_iso": "2027-06-20",
    }
    if unit:
        out["unit_as_said"] = unit
    return out


class FakeModel:
    """Stands in for ``curated.llm.chat``: records the calls, answers a fixed
    text or raises."""

    def __init__(self, answer: str | Exception = BP_ANSWER):
        self.answer = answer
        self.calls: list[dict] = []

    def __call__(self, system, user, **kw):
        self.calls.append({"system": system, "user": user, **kw})
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def model(monkeypatch) -> FakeModel:
    fake = FakeModel()
    monkeypatch.setattr(llm, "chat", fake)
    return fake


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setenv(chat_split.SWITCH_ENV, "true")


async def _rows(db) -> list[dict]:
    return await _all(db, "SELECT * FROM fact_code_composites")


async def _stored(db) -> list[dict]:
    return await _all(db, "SELECT external_id, code, value_num FROM chat_statements ORDER BY id")


# ── switch off: today's behaviour ───────────────────────────────────────────


async def test_switch_off_keeps_the_refusal_and_never_asks(hdb, model, monkeypatch):
    monkeypatch.delenv(chat_split.SWITCH_ENV, raising=False)
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item()])
    items = out["data"]["items"]
    assert len(items) == 1 and items[0]["outcome"] == "needs_info"
    assert items[0]["reason"] in chat_tidy.SPLIT_REASONS
    assert model.calls == [] and await _rows(hdb) == [] and await _stored(hdb) == []


def test_switch_must_be_exactly_true(monkeypatch):
    monkeypatch.setenv(chat_split.SWITCH_ENV, "TRUE")
    assert not chat_split.enabled()
    monkeypatch.setenv(chat_split.SWITCH_ENV, "true")
    assert chat_split.enabled()


# ── model proposal ──────────────────────────────────────────────────────────


async def test_model_proposal_accepted_saves_parts_and_learns(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item()])
    items = out["data"]["items"]
    assert [i["external_id"] for i in items] == ["e-bp-1:BP_SYS", "e-bp-1:BP_DIA"]
    assert [i["value"] for i in items] == [128, 82]
    assert all(i["index"] == 0 for i in items)
    assert all(i["code_status"] == "proposed" and "split_by_model" in i["flags"] for i in items)
    assert all(i["outcome"] == "stored" for i in items)
    assert [(r["code"], r["value_num"]) for r in await _stored(hdb)] == [
        ("BP_SYS", 128), ("BP_DIA", 82)]  # fmt: skip
    rows = await _rows(hdb)
    assert len(rows) == 1
    row = rows[0]
    assert row["name_key"] == "krvny tlak"
    assert json.loads(row["components_json"]) == ["BP_SYS", "BP_DIA"]
    assert (row["separator"], row["source"], row["uses"], row["confirmations"]) == (
        "/", "llm", 0, 0)  # fmt: skip
    # the one model call: local caller code, interactive lane, thinking off
    assert len(model.calls) == 1
    call = model.calls[0]
    assert call["caller"] == "health_facts_split" and call["lane"] == "interactive"
    assert call["thinking"] is False and call["reasoning_marker"] is True
    sent = json.loads(call["user"])
    assert sent["value_as_said"] == "128/82" and sent["name_as_said"] == "krvný tlak"
    assert "ráno" not in call["user"]  # never the person's words
    assert {c["code"] for c in sent["candidates"]} >= {"BP_SYS", "BP_DIA"}


async def test_preview_asks_but_learns_nothing(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        out = await preview(hdb, [bp_item()])
    assert [i["would_save"] for i in out["data"]["items"]] == [True, True]
    assert await _rows(hdb) == [] and await _stored(hdb) == []


async def _confirm_row(db) -> None:
    # stands in for a person confirming a fact from the split (TODO #1582)
    await db.db.execute("UPDATE fact_code_composites SET confirmations = 1")
    await db.db.commit()


async def test_unconfirmed_model_row_is_never_reused_alone(hdb, model, switch_on, monkeypatch):
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
    # switch off: an unconfirmed model row does not split by itself
    monkeypatch.delenv(chat_split.SWITCH_ENV)
    model.calls.clear()
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item("e-bp-2", value="131/85",
                                       span="krvný tlak večer 131/85 mmHg")])  # fmt: skip
    assert model.calls == [] and len(out["data"]["items"]) == 1
    assert out["data"]["items"][0]["outcome"] == "needs_info"
    # switch on: the model is asked again; the same validated split counts a use
    monkeypatch.setenv(chat_split.SWITCH_ENV, "true")
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item("e-bp-3", value="131/85",
                                       span="krvný tlak večer 131/85 mmHg")])  # fmt: skip
    assert len(model.calls) == 1
    assert all("split_by_model" in i["flags"] for i in out["data"]["items"])
    row = (await _rows(hdb))[0]
    assert (row["uses"], row["confirmations"]) == (1, 0)


async def test_unconfirmed_row_takes_the_newest_validated_proposal(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
    model.answer = json.dumps({"components": [{"code": "BP_DIA"}, {"code": "BP_SYS"}]})
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item("e-bp-2", value="80/120", span="krvný tlak 80/120 mmHg")])
    row = (await _rows(hdb))[0]
    assert json.loads(row["components_json"]) == ["BP_DIA", "BP_SYS"] and row["uses"] == 0


async def test_confirmed_row_is_never_overwritten(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
    await _confirm_row(hdb)
    learned = await hdb.learn_fact_code_composite(
        name_key="krvny tlak", components=["BP_DIA", "BP_SYS"], separator="/",
        source="llm", model="synthetic-model",
    )  # fmt: skip
    assert learned is False
    assert json.loads((await _rows(hdb))[0]["components_json"]) == ["BP_SYS", "BP_DIA"]


async def test_confirmed_row_is_reused_without_the_model(hdb, model, switch_on, monkeypatch):
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
    await _confirm_row(hdb)
    monkeypatch.delenv(chat_split.SWITCH_ENV)
    model.calls.clear()
    span = "tlak večer: krvný tlak 131/85 mmHg"
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item("e-bp-2", span=span, value="131/85")])
    items = out["data"]["items"]
    assert model.calls == []
    assert [i["value"] for i in items] == [131, 85]
    assert all(i["code_status"] == "matched" and "composite_split" in i["flags"] for i in items)
    row = (await _rows(hdb))[0]
    assert (row["uses"], row["confirmations"]) == (1, 1)  # reuse is never a confirmation


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"components": [{"code": "BP_SYS"}, {"code": "NO_SUCH"}]}),  # unknown code
        json.dumps({"components": [{"code": "BP_SYS"}]}),  # wrong count
        json.dumps({"components": [{"code": "BP_SYS"}, {"code": "BP_SYS"}]}),  # repeated
        json.dumps({"components": [{"code": "BP_SYS"}, {"code": "GLU"}]}),  # not offered
        "the first is systolic",  # not JSON
    ],
)
async def test_invalid_proposal_is_refused_and_nothing_learned(hdb, model, switch_on, answer):
    model.answer = answer
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item()])
    items = out["data"]["items"]
    assert len(items) == 1 and items[0]["outcome"] == "needs_info"
    assert items[0]["reason"] in chat_tidy.SPLIT_REASONS
    assert await _rows(hdb) == [] and await _stored(hdb) == []


async def test_model_error_is_the_refusal(hdb, model, switch_on):
    model.answer = llm.LocalLLMTransportError("synthetic outage")
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item()])
    assert out["data"]["items"][0]["reason"] in chat_tidy.SPLIT_REASONS
    assert await _rows(hdb) == []


async def test_number_not_in_the_words_is_refused(hdb, model, switch_on):
    span = "krvný tlak bol dnes ráno 128/80 mmHg"  # the value says 82
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item(span=span)])
    assert len(out["data"]["items"]) == 1
    assert out["data"]["items"][0]["outcome"] == "needs_info"
    assert await _rows(hdb) == [] and await _stored(hdb) == []


async def test_no_unit_said_asks_for_the_unit(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item(span=SPAN_NO_UNIT, unit=None)])
    items = out["data"]["items"]
    assert [i["external_id"] for i in items] == ["e-bp-1:BP_SYS", "e-bp-1:BP_DIA"]
    assert all(i["outcome"] == "needs_info" and i["reason"] == "unit_missing" for i in items)
    assert await _rows(hdb) == [] and await _stored(hdb) == []


async def test_retract_by_the_base_id_retracts_every_part(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
        res = await retract(hdb, reason="wrong", external_ids=["e-bp-1"])
    results = res["data"]["results"]
    assert [(r["external_id"], r["result"]) for r in results] == [
        ("e-bp-1:BP_SYS", "retracted"), ("e-bp-1:BP_DIA", "retracted")]  # fmt: skip
    stored = await _all(hdb, "SELECT split_of FROM chat_statements ORDER BY id")
    assert [r["split_of"] for r in stored] == ["e-bp-1", "e-bp-1"]


async def test_retract_matches_parts_by_marker_not_by_prefix(hdb, model, switch_on):
    # a plain item whose own id merely looks like a part id is not a part
    med = {"external_id": "e-bp-1:NOTE", "kind": "medication", "name_as_said": "Metformin",
           "said_span": "beriem Metformin 500 mg ráno", "dose_as_said": "500 mg"}  # fmt: skip
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item(), med])
        res = await retract(hdb, reason="wrong", external_ids=["e-bp-1"])
    assert [r["external_id"] for r in res["data"]["results"]] == [
        "e-bp-1:BP_SYS", "e-bp-1:BP_DIA"]  # fmt: skip


async def test_retract_caps_count_the_expanded_parts(hdb, model, switch_on, monkeypatch):
    from oncofiles import health_facts as hf

    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
    monkeypatch.setattr(hf, "MAX_RETRACT_PER_CALL", 1)
    with oauth("owner-1560@example.test"):
        res = await retract(hdb, reason="wrong", external_ids=["e-bp-1"])
    assert "too_many_items" in json.dumps(res)
    monkeypatch.setattr(hf, "MAX_RETRACT_PER_CALL", 20)
    monkeypatch.setattr(hf, "MAX_RETRACT_PER_DAY", 1)
    with oauth("owner-1560@example.test"):
        res = await retract(hdb, reason="wrong", external_ids=["e-bp-1"])
    assert "daily_limit" in json.dumps(res)
    stored = await _all(hdb, "SELECT status FROM chat_statements")
    assert all(r["status"] != "retracted" for r in stored)


# ── the pure tidy ───────────────────────────────────────────────────────────

BP_ROWS = [
    {"code": "BP_SYS", "category": "vital", "name_sk": "Krvný tlak systolický",
     "name_en": "Systolic blood pressure", "unit_canonical": "mmHg",
     "aliases": ["TK sys"], "unit_conversions": {}, "plausible_low": 30, "plausible_high": 300},
    {"code": "BP_DIA", "category": "vital", "name_sk": "Krvný tlak diastolický",
     "name_en": "Diastolic blood pressure", "unit_canonical": "mmHg",
     "aliases": ["TK dia"], "unit_conversions": {}, "plausible_low": 20, "plausible_high": 200},
]  # fmt: skip
LEARNED = [{"name_key": "blood pressure", "components": ["BP_SYS", "BP_DIA"], "separator": "/",
            "source": "user", "confirmations": 0}]  # fmt: skip


def _ctx(composites=None) -> chat_tidy.TidyContext:
    return chat_tidy.TidyContext.from_rows(
        VOCAB_ROWS + BP_ROWS, today=TIDY_TODAY, composites=composites
    )


def _en(value: str = "128/82", span: str = "my blood pressure was 128/82 mmHg", ext="e-1"):
    return {"external_id": ext, "kind": "vital_sign", "name_as_said": "Blood Pressure",
            "said_span": span, "value_as_said": value, "unit_as_said": "mmHg"}  # fmt: skip


def test_without_learned_rows_nothing_changes():
    plain = chat_tidy.tidy_items([_en()], _ctx())
    empty = chat_tidy.tidy_items([_en()], _ctx([]))
    assert [t.to_dict() for t in plain] == [t.to_dict() for t in empty]
    assert len(plain) == 1 and plain[0].reason in chat_tidy.SPLIT_REASONS


def test_learned_english_name_splits():
    out = chat_tidy.tidy_items([_en()], _ctx(LEARNED))
    assert [(t.external_id, t.code, t.value_num, t.unit_canonical) for t in out] == [
        ("e-1:BP_SYS", "BP_SYS", 128, "mmHg"), ("e-1:BP_DIA", "BP_DIA", 82, "mmHg")]  # fmt: skip
    assert all(t.composite_key == "blood pressure" and t.item_index == 0 for t in out)


@pytest.mark.parametrize(
    "value, span",
    [
        ("128", "my blood pressure was 128 mmHg"),  # one number
        ("128/82/70", "my blood pressure was 128/82/70 mmHg"),  # wrong count
        ("120-130", "my blood pressure was 120-130 mmHg"),  # a range
        ("vysoký", "my blood pressure was vysoký"),  # words
        ("400/82", "my blood pressure was 400/82 mmHg"),  # implausible
    ],
)
def test_learned_row_never_guesses(value, span):
    out = chat_tidy.tidy_items([_en(value, span)], _ctx(LEARNED))
    assert len(out) == 1 and out[0].outcome != chat_tidy.OUTCOME_TIDIED


def test_sibling_numbers_with_spaces_are_not_several_values():
    out = chat_tidy.tidy_items(
        [_en("128 / 82", "my blood pressure was 128 / 82 mmHg")], _ctx(LEARNED)
    )
    assert [t.value_num for t in out] == [128, 82]


def test_too_long_external_id_is_invalid():
    out = chat_tidy.tidy_items([_en(ext="x" * 60)], _ctx(LEARNED))
    assert len(out) == 1 and out[0].outcome == chat_tidy.OUTCOME_INVALID
    assert (out[0].reason, out[0].field) == ("invalid_value", "external_id")


def test_composite_with_unknown_code_is_ignored():
    rows = [{"name_key": "blood pressure", "components": ["BP_SYS", "NOPE"], "separator": "/",
             "source": "user"}]  # fmt: skip
    assert _ctx(rows).composites == ()


def test_unconfirmed_model_row_never_splits_in_the_tidy():
    rows = [{**LEARNED[0], "source": "llm", "confirmations": 0}]
    assert _ctx(rows).composites == ()
    out = chat_tidy.tidy_items([_en()], _ctx(rows))
    assert len(out) == 1 and out[0].outcome != chat_tidy.OUTCOME_TIDIED
    confirmed = [{**LEARNED[0], "source": "llm", "confirmations": 2}]
    assert len(chat_tidy.tidy_items([_en()], _ctx(confirmed))) == 2


@pytest.mark.parametrize(
    "name",
    [
        "krvný tlak Jany Novákovej",  # a person's name
        "krvný tlak ráno po káve",  # extra words
        "tlak 2",  # a digit
    ],
)
async def test_free_text_name_splits_once_but_is_not_learned(hdb, model, switch_on, name):
    span = f"{name} bol 128/82 mmHg"
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item(name=name, span=span)])
    items = out["data"]["items"]
    assert [i["value"] for i in items] == [128, 82]
    assert all("not_learned" in i["flags"] for i in items)
    assert await _rows(hdb) == []


def test_learnable_names_are_vocabulary_words():
    ctx = _ctx()
    comp = chat_tidy.composite_from_codes
    for name in ("krvný tlak", "Blood pressure", "tlak"):
        assert chat_split.learnable(comp(name, ["BP_SYS", "BP_DIA"], "/", ctx.vocab))
    for name in ("krvný tlak Jana", "blood pressure today", "BP 2"):
        assert not chat_split.learnable(comp(name, ["BP_SYS", "BP_DIA"], "/", ctx.vocab))


# ── a clear unit decided by the local model (Peter, 2026-12-21) ─────────────

BP_UNITS_ANSWER = json.dumps({"components": [
    {"code": "BP_SYS", "unit": "mmHg", "clear": True},
    {"code": "BP_DIA", "unit": "mmHg", "clear": True}]})  # fmt: skip


async def test_no_unit_reading_is_saved_in_the_clear_unit(hdb, model, switch_on):
    model.answer = BP_UNITS_ANSWER
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item(span=SPAN_NO_UNIT, unit=None)])
    items = out["data"]["items"]
    assert [(i["code"], i["value"], i["unit"], i["outcome"]) for i in items] == [
        ("BP_SYS", 128, "mmHg", "stored"), ("BP_DIA", 82, "mmHg", "stored")]  # fmt: skip
    assert all("unit_inferred_by_model" in i["flags"] for i in items)
    assert len(model.calls) == 1  # split and unit in ONE call
    assert json.loads(model.calls[0]["user"])["candidates"][0]["units"]
    stored = await _all(hdb, "SELECT unit_source, unit_canonical FROM chat_statements ORDER BY id")
    assert stored == [{"unit_source": "inferred", "unit_canonical": "mmHg"}] * 2


async def test_unit_said_unclear_by_the_model_asks_the_person(hdb, model, switch_on):
    model.answer = json.dumps({"components": [
        {"code": "BP_SYS", "unit": "mmHg", "clear": False},
        {"code": "BP_DIA", "unit": "mmHg", "clear": False}]})  # fmt: skip
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item(span=SPAN_NO_UNIT, unit=None)])
    assert all(i["reason"] == "unit_missing" for i in out["data"]["items"])
    assert await _stored(hdb) == []


async def test_unit_not_of_the_code_is_refused(hdb, model, switch_on):
    model.answer = json.dumps({"components": [
        {"code": "BP_SYS", "unit": "kPa", "clear": True},
        {"code": "BP_DIA", "unit": "kPa", "clear": True}]})  # fmt: skip
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item(span=SPAN_NO_UNIT, unit=None)])
    assert all(i["reason"] == "unit_missing" for i in out["data"]["items"])


async def test_trusted_row_asks_only_the_unit(hdb, model, switch_on):
    with oauth("owner-1560@example.test"):
        await save(hdb, [bp_item()])
    await hdb.db.execute("UPDATE fact_code_composites SET confirmations = 1")
    await hdb.db.commit()
    model.calls.clear()
    model.answer = BP_UNITS_ANSWER
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [bp_item("e-bp-2", span="krvný tlak večer 117/76",
                                       value="117/76", unit=None)])  # fmt: skip
    items = out["data"]["items"]
    assert [i["outcome"] for i in items] == ["stored", "stored"]
    assert all("composite_split" in i["flags"] and "unit_inferred_by_model" in i["flags"]
               for i in items)  # fmt: skip
    assert "Choose, for each number" not in model.calls[0]["system"]


async def test_single_value_ambiguous_unit_asks_the_person(hdb, model, switch_on):
    # glucose: mmol/L and mg/dl both read 5,8 plausibly, so it is never "clear"
    model.answer = json.dumps({"components": [{"code": "GLU", "unit": "mmol/L", "clear": True}]})
    item = {"external_id": "e-glu-1", "kind": "lab_result", "name_as_said": "glukóza",
            "said_span": "glukóza mi ráno vyšla 5,8", "value_as_said": "5,8",
            "when_iso": "2027-06-20"}  # fmt: skip
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [item])
    assert len(model.calls) == 1
    assert out["data"]["items"][0]["reason"] == "unit_missing"
    assert await _stored(hdb) == []


async def test_switch_off_never_asks_for_a_unit(hdb, model, monkeypatch):
    monkeypatch.delenv(chat_split.SWITCH_ENV, raising=False)
    item = {"external_id": "e-glu-1", "kind": "lab_result", "name_as_said": "glukóza",
            "said_span": "glukóza mi ráno vyšla 5,8", "value_as_said": "5,8"}  # fmt: skip
    with oauth("owner-1560@example.test"):
        out = await save(hdb, [item])
    assert out["data"]["items"][0]["reason"] == "unit_missing" and model.calls == []


def test_unit_is_clear_is_vocabulary_data_only():
    glu = next(r for r in VOCAB_ROWS if r["code"] == "GLU")  # mmol/L, mg/dl, 0-60
    assert chat_tidy.unit_is_clear(glu, 108, "mg/dl")  # 108 mmol/L is implausible
    assert not chat_tidy.unit_is_clear(glu, 5.8, "mmol/L")  # both units plausible
    assert not chat_tidy.unit_is_clear(glu, 108, "mmol/L")  # implausible in it
    assert not chat_tidy.unit_is_clear(glu, 108, "kPa")  # not a unit of the code
    assert chat_tidy.unit_is_clear(BP_ROWS[0], 128, "mmHg")  # the one unit


def test_single_value_clear_unit_in_the_tidy():
    item = {"external_id": "e-1", "kind": "lab_result", "name_as_said": "glukóza",
            "said_span": "glukóza 108 včera", "value_as_said": "108"}  # fmt: skip
    assert chat_tidy.unit_question(item, _ctx())["code"] == "GLU"
    out = chat_tidy.tidy_item_parts(item, _ctx(), units={"GLU": "mg/dl"})
    assert out[0].outcome == chat_tidy.OUTCOME_TIDIED
    assert (out[0].unit_source, "unit_inferred_by_model" in out[0].flags) == ("inferred", True)
    assert "unit_as_said" not in out[0].text  # never shown as said
    assert round(out[0].value_num, 2) == 5.99
