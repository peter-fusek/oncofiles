# ruff: noqa: F811 - pytest fixtures imported from the #1560 tests
"""#1560: everyday vitals said in a conversation (weight, height, temperature, pulse).

Production observation: "… dnes ráno som vážil <N> kg" was refused
(``name_unrecognised``) although the vocabulary holds the weight code,
because the quote has the verb, not the noun, and the assistant then stored
the value with ``add_clinical_record``, outside the confirmation card.

Locks: a coded value said without its noun is kept when the value and its
unit are in the quote and the quote names no other code; the code's own
sk / en name and its SAID aliases (migration 152, never printed-label
aliases) match; a name no code matches comes back with candidates and a hint
that forbids the fallback; the local model may name one offered code (switch
``HEALTH_FACTS_LLM_ASSIST``); the texts of ``add_clinical_record`` and the
server instructions.

Everything is invented: values and dates (2027+). The fact codes are the
migrated ones (the real ``fact_codes`` rows), read through the tools.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from oncofiles import chat_split, chat_tidy
from oncofiles import health_facts as hf
from oncofiles.curated import llm
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import clinical_records
from oncofiles.tools import health_facts as tools
from tests.test_1582_composite_readings import FakeModel
from tests.test_health_facts_tools import (  # noqa: F401 - fixtures
    OWNER,
    A,
    _all,
    _env,
    hdb,
    oauth,
    preview,
    save,
)

ROOT = Path(__file__).resolve().parents[1]
WEIGHT_KG = 97
SENTENCE = f"Ulož si do môjho záznamu, že dnes ráno som vážil {WEIGHT_KG} kg."
TODAY = date(2027, 7, 1)
_SEQ = iter(range(1, 1_000_000))


def vital(name: str, value: str, unit: str | None, span: str, *, kind: str = "vital_sign",
          **kw) -> dict:  # fmt: skip
    out = {"external_id": f"v-{next(_SEQ)}", "kind": kind, "name_as_said": name,
           "said_span": span, "value_as_said": value}  # fmt: skip
    if unit:
        out["unit_as_said"] = unit
    out.update(kw)
    return out


@pytest.fixture
async def ctx(db) -> chat_tidy.TidyContext:
    """The tidy context the tools build, from the migrated vocabulary."""
    return await tools._tidy_context(db, A)


def tidy(item: dict, ctx) -> chat_tidy.TidiedItem:
    parts = chat_tidy.tidy_item_parts(item, ctx)
    assert len(parts) == 1
    return parts[0]


@pytest.fixture
def switch_on(monkeypatch):
    chat_split.reset_assist()
    monkeypatch.setenv(chat_split.SWITCH_ENV, "true")


def fake_model(monkeypatch, answer) -> FakeModel:
    fake = FakeModel(json.dumps(answer) if not isinstance(answer, Exception) else answer)
    monkeypatch.setattr(llm, "chat", fake)
    return fake


# ── the production sentence, in the shapes an assistant sends ───────────────


@pytest.mark.parametrize(
    "name", ["váha", "hmotnosť", "Hmotnosť", "weight", "telesná hmotnosť", "body weight"]
)
async def test_weight_said_with_a_verb_is_kept(ctx, name):
    t = tidy(vital(name, str(WEIGHT_KG), "kg", SENTENCE, when_as_said="dnes ráno"), ctx)
    assert (t.outcome, t.code, t.code_status) == ("tidied", "WEIGHT", "matched")
    assert (t.value_num, t.unit_canonical) == (float(WEIGHT_KG), "kg")
    assert t.effective_date == "2027-07-01" and t.date_source == "said"
    assert "name_not_in_quote" in t.flags


async def test_weight_other_shapes(ctx):
    # the wrong kind by mistake: the lab side holds the vital codes too
    t = tidy(vital("váha", str(WEIGHT_KG), "kg", SENTENCE, kind="lab_result"), ctx)
    assert (t.outcome, t.code) == ("tidied", "WEIGHT")
    # value and unit in one string
    t = tidy(vital("váha", f"{WEIGHT_KG} kg", None, SENTENCE), ctx)
    assert (t.outcome, t.code, t.value_num) == ("tidied", "WEIGHT", float(WEIGHT_KG))
    # the noun in the quote: no flag
    t = tidy(vital("váha", "96,4", "kg", "ráno bola moja váha 96,4 kg"), ctx)
    assert t.outcome == "tidied" and t.value_num == 96.4 and "name_not_in_quote" not in t.flags


@pytest.mark.parametrize("name", ["ranná váha", "vážil", "Váha (ráno)"])
async def test_a_name_no_code_matches_is_refused_at_the_name(ctx, name):
    t = tidy(vital(name, str(WEIGHT_KG), "kg", SENTENCE), ctx)
    assert (t.outcome, t.reason, t.field) == ("needs_info", "name_unrecognised", "name_as_said")


# ── the unnamed-value rule stays a consistency check ────────────────────────


async def test_unnamed_value_needs_its_unit_in_the_quote(ctx):
    # no unit said: the name must be in the quote (it is not)
    t = tidy(vital("váha", str(WEIGHT_KG), None, f"dnes som vážil {WEIGHT_KG}"), ctx)
    assert (t.outcome, t.reason) == ("needs_info", "unit_missing")
    # a unit the assistant added is not in the person's words
    t = tidy(vital("váha", str(WEIGHT_KG), "kg", f"dnes som vážil {WEIGHT_KG}"), ctx)
    assert (t.outcome, t.reason, t.field) == ("needs_info", "name_unrecognised", "said_span")
    # the value must still be in the quote
    t = tidy(vital("váha", "95", "kg", SENTENCE), ctx)
    assert (t.outcome, t.reason) == ("needs_info", "value_not_in_quote")


async def test_a_quote_naming_another_code_is_still_refused(ctx):
    # the assistant's name says weight, the person's words say height
    t = tidy(vital("váha", "181", "cm", "moja výška je 181 cm"), ctx)
    assert t.outcome == "needs_info"  # cm is not a unit of the weight
    t = tidy(vital("hemoglobín", "132", "g/l", "albumín mi vyšiel 132 g/l"), ctx)
    assert (t.outcome, t.reason, t.field) == ("needs_info", "name_unrecognised", "said_span")
    # a short alias of another code as a whole word
    t = tidy(vital("AST", "0,52", "µkat/l", "ALT bolo 0,52 µkat/l"), ctx)
    assert (t.outcome, t.reason, t.field) == ("needs_info", "name_unrecognised", "said_span")


async def test_uncoded_kinds_keep_the_name_rule(ctx):
    item = vital("Metformin", None, None, "beriem tabletku 500 mg ráno", kind="medication")
    del item["value_as_said"]
    t = tidy(item, ctx)
    assert (t.outcome, t.reason, t.field) == ("needs_info", "name_unrecognised", "said_span")


# ── height, temperature, pulse ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "value", "unit", "span", "code", "num"),
    [
        ("výška", "181", "cm", "meriam 181 cm", "HEIGHT", 181.0),
        ("height", "181", "cm", "I am 181 cm tall", "HEIGHT", 181.0),
        ("telesná výška", "181", "cm", "mám výšku 181 cm", "HEIGHT", 181.0),
        ("teplota", "37,4", "°C", "večer som mal 37,4 °C", "TEMP", 37.4),
        ("telesná teplota", "37,4", "°C", "mala som teplotu 37,4 °C", "TEMP", 37.4),
        ("temperature", "37.4", "°C", "my temperature was 37.4 °C", "TEMP", 37.4),
        ("pulz", "64", "/min", "pulz som mal 64/min", "HR_SPOT", 64.0),
        ("tep", "64", "za minútu", "tep 64 za minútu", "HR_SPOT", 64.0),
        ("puls", "64", "bpm", "puls 64 bpm", "HR_SPOT", 64.0),
        ("heart rate", "64", "bpm", "my heart rate was 64 bpm", "HR_SPOT", 64.0),
        ("srdcová frekvencia", "64", "bpm", "namerali mi 64 bpm", "HR_SPOT", 64.0),
        ("pulse", "64", "per minute", "pulse 64 per minute", "HR_SPOT", 64.0),
    ],
)
async def test_everyday_vitals(ctx, name, value, unit, span, code, num):
    t = tidy(vital(name, value, unit, span), ctx)
    assert (t.outcome, t.code, t.code_status, t.value_num) == ("tidied", code, "matched", num)


async def test_pulse_plausible_range_and_missing_unit(ctx):
    t = tidy(vital("pulz", "640", "bpm", "pulz 640 bpm"), ctx)
    assert (t.outcome, t.reason) == ("needs_info", "implausible_value")
    t = tidy(vital("pulz", "64", None, "pulz som mal 64"), ctx)
    assert (t.outcome, t.reason) == ("needs_info", "unit_missing")


# ── said aliases are data the document parsers never read ───────────────────


async def test_said_aliases_never_reach_the_document_vocabulary(db):
    rows = await db.fact_code_vocabulary()
    assert all("said_aliases" not in r and "said_aliases_json" not in r for r in rows)
    said = await db.fact_code_said_aliases()
    assert {"HR_SPOT", "WEIGHT", "HEIGHT"} <= set(said)
    vocab = Vocabulary.from_rows(rows)
    for names in said.values():
        for name in names:
            assert vocab.match(name) is None  # no printed label maps through them
    for label in ("Pulz", "Tep", "Pulse", "Heart rate", "Srdcová frekvencia"):
        assert vocab.match(label) is None and vocab.match_fuzzy(label) is None
    hr = vocab.by_code["HR_SPOT"]
    assert hr["aliases"] == [] and hr["loinc"] is None and vocab.by_loinc.get("8867-4") is None
    assert (hr["category"], hr["unit_canonical"]) == ("vital", "/min")
    assert (hr["plausible_low"], hr["plausible_high"]) == (20, 250)


def test_said_names_skip_printed_aliases_and_shared_keys():
    rows = [
        {"code": "AA", "category": "lab", "name_sk": "Prvá vec", "name_en": "Shared name",
         "aliases": ["Alfa"], "said_aliases": ["Beta", "alfa"]},
        {"code": "BB", "category": "lab", "name_sk": "Druhá vec", "name_en": "Shared name",
         "aliases": ["Prvá vec"], "said_aliases": ["Gama"]},
        {"code": "DD", "category": "device_metric", "name_sk": "Zariadenie", "name_en": "Device",
         "aliases": [], "said_aliases": ["Delta"]},
        {"code": "GG", "category": "biomarker", "name_sk": "Gén", "name_en": "Gene",
         "aliases": [], "said_aliases": ["Epsilon"]},
    ]  # fmt: skip
    said = chat_tidy.said_names(rows, Vocabulary.from_rows(rows))
    assert {k: v["code"] for k, v in said.items()} == {
        "beta": "AA", "druha vec": "BB", "gama": "BB"}  # fmt: skip


# ── receipts: candidates, hints, guidance ───────────────────────────────────


async def test_refusal_lists_candidates_and_forbids_the_fallback(hdb):
    with oauth(OWNER):
        out = await save(hdb, [
            vital("ranná váha", str(WEIGHT_KG), "kg", SENTENCE),
            vital("vážil", str(WEIGHT_KG), "kg", SENTENCE),
        ])  # fmt: skip
    data = out["data"]
    for item in data["items"]:
        assert (item["outcome"], item["reason"]) == ("needs_info", "name_unrecognised")
        assert item["candidates"] == [
            {"code": "WEIGHT", "name_sk": "Hmotnosť", "name_en": "Body weight", "unit": "kg"}
        ]
        assert item["hint"] == hf.ITEM_HINTS["name_unrecognised:candidates"]
    assert data["guidance"] == [hf.NOT_SAVED_GUIDANCE]
    assert "add_clinical_record is not a fallback" in hf.NOT_SAVED_GUIDANCE
    assert await _all(hdb, "SELECT id FROM chat_statements") == []
    # the assistant sends it again under the candidate's name: saved
    with oauth(OWNER):
        out = await save(hdb, [vital("Hmotnosť", str(WEIGHT_KG), "kg", SENTENCE)])
    (item,) = out["data"]["items"]
    assert (item["outcome"], item["code"], item["value"]) == ("stored", "WEIGHT", WEIGHT_KG)
    assert "hint" not in item and "candidates" not in item
    assert out["data"]["guidance"] == [hf.CONFIRM_GUIDANCE]
    assert "human_approval_required" in hf.CONFIRM_GUIDANCE


async def test_preview_carries_the_same_hints(hdb):
    with oauth(OWNER):
        out = await preview(hdb, [
            vital("váha", str(WEIGHT_KG), "kg", SENTENCE),
            vital("pulz", "64", None, "pulz som mal 64"),
            vital("obvod pása", "101", "cm", "obvod pása mám 101 cm"),
        ])  # fmt: skip
    a, b, c = out["data"]["items"]
    assert a["would_save"] is True and "hint" not in a
    assert (b["reason"], b["hint"]) == ("unit_missing", hf.ITEM_HINTS["unit_missing"])
    # a unit one code has is offered, never chosen: the assistant decides or asks
    assert c["reason"] == "name_unrecognised"
    assert "HEIGHT" in [x["code"] for x in c["candidates"]]
    assert out["data"]["guidance"] == [hf.NOT_SAVED_GUIDANCE]


async def test_no_candidates_for_a_unit_many_codes_share(hdb):
    with oauth(OWNER):
        out = await preview(
            hdb, [vital("zvláštna vec", "4,1", "mmol/l", "zvláštna vec 4,1 mmol/l")]
        )
    (item,) = out["data"]["items"]
    assert item["reason"] == "name_unrecognised" and "candidates" not in item
    assert item["hint"] == hf.ITEM_HINTS["name_unrecognised"]


def test_every_needs_info_code_has_a_hint():
    for code in chat_tidy.NEEDS_INFO_CODES:
        assert hf.item_hint(code, None)
    assert hf.item_hint("name_unrecognised", "name") == hf.ITEM_HINTS["name_unrecognised:proposed"]
    assert (
        hf.item_hint("name_unrecognised", "said_span")
        == hf.ITEM_HINTS["name_unrecognised:said_span"]
    )
    assert hf.item_hint(None, None) is None and hf.item_hint("birth_number", None) is None
    assert hf.guidance([]) == [] and hf.guidance([{"outcome": "would_store"}]) == []
    both = hf.guidance([{"outcome": "stored"}, {"outcome": "refused"}])
    assert both == [hf.NOT_SAVED_GUIDANCE, hf.CONFIRM_GUIDANCE]


# ── the local model names one offered code (switch) ─────────────────────────


async def test_model_names_the_code_and_the_tidy_validates(hdb, switch_on, monkeypatch):
    model = fake_model(monkeypatch, {"components": [{"code": "WEIGHT"}]})
    with oauth(OWNER):
        out = await save(hdb, [vital("ranná váha", str(WEIGHT_KG), "kg", SENTENCE)])
    (item,) = out["data"]["items"]
    assert (item["outcome"], item["code"], item["code_status"]) == ("stored", "WEIGHT", "proposed")
    assert "code_by_model" in item["flags"] and item["value"] == WEIGHT_KG
    assert len(model.calls) == 1
    call = model.calls[0]
    assert call["system"] == chat_split.CODE_PROMPT and call["caller"] == chat_split.CALLER
    sent = json.loads(call["user"])
    # only the name, the value, the unit and the candidates: never the quote
    assert set(sent) == {"name_as_said", "value_as_said", "unit_as_said", "candidates"}
    assert [c["code"] for c in sent["candidates"]] == ["WEIGHT"]
    assert "záznamu" not in call["user"]
    assert await _all(hdb, "SELECT name_key FROM fact_code_composites") == []  # nothing learned


@pytest.mark.parametrize(
    "answer",
    [
        {"components": []},
        {"components": [{"code": "HEIGHT"}]},  # not offered for kg
        {"components": [{"code": "WEIGHT"}, {"code": "HEIGHT"}]},
        {"components": [{"code": "NOT_A_CODE"}]},
        RuntimeError("model down"),
    ],
)
async def test_model_answers_that_change_nothing(hdb, switch_on, monkeypatch, answer):
    model = fake_model(monkeypatch, answer)
    with oauth(OWNER):
        out = await save(hdb, [vital("vážil", str(WEIGHT_KG), "kg", SENTENCE)])
    (item,) = out["data"]["items"]
    assert (item["outcome"], item["reason"]) == ("needs_info", "name_unrecognised")
    assert [c["code"] for c in item["candidates"]] == ["WEIGHT"]
    assert len(model.calls) == 1 and await _all(hdb, "SELECT id FROM chat_statements") == []


async def test_model_code_still_passes_every_tidy_rule(hdb, switch_on, monkeypatch):
    fake_model(monkeypatch, {"components": [{"code": "HR_SPOT"}]})
    with oauth(OWNER):
        out = await save(hdb, [vital("srdiečko", "640", "bpm", "srdiečko mi bilo 640 bpm")])
    (item,) = out["data"]["items"]
    assert item["outcome"] == "needs_info" and item["reason"] == "name_unrecognised"


async def test_switch_off_never_asks_the_model(hdb, monkeypatch):
    monkeypatch.delenv(chat_split.SWITCH_ENV, raising=False)
    model = fake_model(monkeypatch, {"components": [{"code": "WEIGHT"}]})
    with oauth(OWNER):
        out = await save(hdb, [vital("ranná váha", str(WEIGHT_KG), "kg", SENTENCE)])
    assert out["data"]["items"][0]["outcome"] == "needs_info" and model.calls == []


def test_tidy_with_code_refuses_other_kinds_and_unknown_codes():
    from tests.chat_tidy_fixtures import context

    c = context()
    row = c.vocab.by_code["WEIGHT"]
    med = vital("vec", "5", "kg", "vec 5 kg", kind="medication")
    assert chat_tidy.tidy_with_code(med, row, c) is None
    assert chat_tidy.tidy_with_code({"kind": "vital_sign"}, row, c) is None
    ok = vital("vážil", "88", "kg", "vážil som 88 kg")
    assert chat_tidy.tidy_with_code(ok, {"code": "NOPE"}, c) is None
    assert chat_tidy.tidy_with_code(ok, row, c).outcome == "tidied"
    assert chat_tidy.code_question(vital("x", "120/80", None, "x 120/80")) is None
    assert chat_tidy.code_question(vital("x", "88 kg", None, "x 88 kg"))["unit_for_code"] == "kg"


# ── add_clinical_record and the server instructions ─────────────────────────


def test_add_clinical_record_texts():
    doc = " ".join((clinical_records.add_clinical_record.__doc__ or "").split())
    # #1256 (directory review): the description states what the tool takes and
    # answers; the guidance for the model stays in the server instructions and
    # in the result's note (ASSISTANT_RECORD_NOTE)
    assert "does not take an item health_facts_save refused" in doc
    assert "human_approval_required" in doc
    assert "do not offer" not in doc.lower()
    assert "until a person verifies it with" not in doc
    note = clinical_records.ASSISTANT_RECORD_NOTE
    assert "human_approval_required" in note and "health_facts_save" in note


async def test_add_clinical_record_result_says_who_confirms(db):
    from tests.test_health_facts_tools import _Ctx

    out = json.loads(
        await clinical_records.add_clinical_record(
            _Ctx(db), record_type="vital", source="mcp-claude", param="Hmotnosť",
            value_num=float(WEIGHT_KG), unit="kg", occurred_at="2027-07-01",
        )
    )  # fmt: skip
    assert out["verification"] == "unverified" and out["method"] == "assistant"
    assert out["note"] == clinical_records.ASSISTANT_RECORD_NOTE


def test_instructions_name_the_path_and_who_confirms():
    text = hf.INSTRUCTIONS
    assert "not add_clinical_record" in text and "confirmation card" in text
    assert "verify_fact does not accept facts an assistant entered" in text
    assert "Oncofiles" not in text and "always" not in text.lower()


def test_migration_152_is_additive():
    sql = (ROOT / "migrations" / "152_fact_code_said_aliases.sql").read_text()
    body = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    assert "ADD COLUMN said_aliases_json" in body and "INSERT OR IGNORE" in body
    for word in ("DROP", "DELETE", "aliases =", "plausible_low ="):
        assert word not in body
