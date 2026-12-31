"""`update_patient_context` writes only the context's own fields, within size bounds.

The context is read back by every later session of the record, so a write
through an assistant is limited: no new field of an arbitrary name, no text
or structure larger than a clinical summary needs. A refused update writes
nothing.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from oncofiles import patient_context
from oncofiles.database import Database
from oncofiles.tools import patient as patient_tools

PID = "00000000-0000-4000-8000-0000000000c1"


@pytest.fixture
async def mem_db():
    db = Database(":memory:")
    await db.connect()
    await db.migrate()
    yield db
    await db.close()


@pytest.fixture
def isolated_contexts():
    saved = dict(patient_context._contexts)
    patient_context._contexts.clear()
    yield
    patient_context._contexts.clear()
    patient_context._contexts.update(saved)


async def _call(monkeypatch, db, updates) -> dict:
    async def fake_resolve(slug, ctx):
        return PID

    monkeypatch.setattr(patient_tools, "_resolve_patient_id", fake_resolve)
    monkeypatch.setattr(patient_tools, "_get_db", lambda ctx: db)
    raw = updates if isinstance(updates, str) else json.dumps(updates)
    return json.loads(await patient_tools.update_patient_context(SimpleNamespace(), raw))


async def _stored(db) -> dict:
    patient_context._contexts.clear()
    return await patient_context.load_from_db(db.db, patient_id=PID)


def test_standard_and_stored_fields_pass():
    check = patient_tools.context_update_problem
    assert check({"diagnosis": "synthetic", "treatment": {"cycle": 3}}, {}) is None
    assert check({"primary_institution": "Lucnica"}, {}) is None
    assert check({"care_team_note": "x"}, {"care_team_note": "old"}) is None


def test_a_new_field_of_another_name_is_refused_without_its_name():
    assert patient_tools.context_update_problem({"standing_rule": "x"}, {}) == ("unknown_field", "")


@pytest.mark.parametrize(
    "value",
    [
        "x" * (patient_tools.CONTEXT_TEXT_MAX_CHARS + 1),
        {"a": {"b": {"c": {"d": {"e": 1}}}}},
        ["x"] * (patient_tools.CONTEXT_MAX_ITEMS + 1),
        {"inner": "y" * (patient_tools.CONTEXT_TEXT_MAX_CHARS + 1)},
    ],
)
def test_oversized_values_are_refused(value):
    assert patient_tools.context_update_problem({"note": value}, {}) == ("too_long", "note")


def test_a_bad_nested_key_is_refused():
    long_key = "k" * (patient_tools.CONTEXT_KEY_MAX_CHARS + 1)
    assert patient_tools.context_update_problem({"biomarkers": {long_key: 1}}, {}) == (
        "invalid_input",
        "biomarkers",
    )


def test_the_merged_context_is_bounded():
    text = "x" * patient_tools.CONTEXT_TEXT_MAX_CHARS
    current = {"biomarkers": {f"k{i}": text for i in range(31)}}
    assert patient_tools.context_update_problem({"note": text}, current) == ("too_long", "context")


async def test_refused_update_writes_nothing(monkeypatch, isolated_contexts, mem_db):
    await patient_context.save_to_db(mem_db.db, {"name": "Testa Gamma"}, patient_id=PID)
    patient_context._contexts.clear()

    out = await _call(monkeypatch, mem_db, {"note": "kept out", "standing_rule": "do this"})
    assert out == {"error": "unknown_field"}
    stored = await _stored(mem_db)
    assert "standing_rule" not in stored and stored.get("note", "") == ""

    out = await _call(monkeypatch, mem_db, {"note": "x" * 5000})
    assert out == {"error": "too_long", "field": "note"}
    assert (await _stored(mem_db)).get("note", "") == ""


async def test_too_large_request_is_refused_before_parsing(monkeypatch, isolated_contexts, mem_db):
    raw = json.dumps({"note": "x" * patient_tools.CONTEXT_UPDATE_MAX_CHARS})
    assert await _call(monkeypatch, mem_db, raw) == {"error": "too_long", "field": "updates_json"}


async def test_allowed_update_is_stored(monkeypatch, isolated_contexts, mem_db):
    await patient_context.save_to_db(
        mem_db.db, {"name": "Testa Gamma", "team_note": "old"}, patient_id=PID
    )
    patient_context._contexts.clear()

    out = await _call(monkeypatch, mem_db, {"treatment": {"cycle": 3}, "team_note": "new"})
    assert out["status"] == "updated"
    stored = await _stored(mem_db)
    assert stored["treatment"] == {"cycle": 3} and stored["team_note"] == "new"
