"""A review on a curated row without a sidecar says so (#1073 G1): a curated
text note is its own text (an original is never written), so its review can
only live in the DB. The tool answers ``drive_journal: "not_journaled"`` with
``drive_journal_reason`` and operator ``/readiness.fact_review_outbox`` counts
such reviewed facts as ``not_journalable``. Legacy rows stay unchanged.
Synthetic data only (the #1052 test environment)."""

from __future__ import annotations

import json

from oncofiles.tools import curated as tool
from oncofiles.tools import fact_review as fr
from tests import test_1052_fact_review_journal as base
from tests.helpers import PRIMARY_TEST_UUID

# the #1052 test environment's fixtures (pytest finds them by module name)
_Ctx, _fact = base._Ctx, base._fact
lab_env, caller = base.lab_env, base.caller
_hash_key, _no_curated_state = base._hash_key, base._no_curated_state


async def _make_text_note(db, doc_id: int, *, drop_sidecar_only: bool = False) -> None:
    async with db.db.execute(
        "SELECT structured_metadata FROM documents WHERE id = ?", (doc_id,)
    ) as cur:
        meta = json.loads((await cur.fetchone())[0])
    if drop_sidecar_only:
        meta.get("curated", {}).pop("sidecar_id", None)
    else:
        meta["text_source"] = True
    await db.update_structured_metadata(doc_id, json.dumps(meta))


async def test_review_on_a_text_note_is_not_journaled(db, lab_env, caller):
    d, _src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    await _make_text_note(db, hgb["source_document_id"])
    d.writes.clear()

    out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["status"] == "verified"
    assert out["drive_journal"] == "not_journaled"
    assert out["drive_journal_reason"] == "text_note"
    assert d.writes == []  # nothing written into Drive, no original touched
    assert await db.fact_review_outbox_counts(patient_id=PRIMARY_TEST_UUID) == {}
    overview = await db.fact_review_outbox_overview()
    assert overview["not_journalable"] == 1

    await fr.unverify_fact(_Ctx(db), hgb["id"])
    assert (await db.fact_review_outbox_overview())["not_journalable"] == 0


async def test_curated_row_without_a_sidecar_id(db, lab_env, caller):
    d, _src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    await _make_text_note(db, hgb["source_document_id"], drop_sidecar_only=True)
    d.writes.clear()

    out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["drive_journal"] == "not_journaled"
    assert out["drive_journal_reason"] == "no_sidecar"
    assert d.writes == []


async def test_a_journaled_review_carries_no_reason(db, lab_env, caller):
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["drive_journal"] == "written" and "drive_journal_reason" not in out
    assert (await db.fact_review_outbox_overview())["not_journalable"] == 0


async def test_legacy_row_keeps_its_old_answer(db, caller):
    from tests.test_fact_review import _lab, _seed

    ids = await _seed(db, facts=[_lab("HGB", 120.0)])
    out = json.loads(await fr.verify_fact(_Ctx(db), ids["HGB"]))
    assert "drive_journal" not in out and "drive_journal_reason" not in out
    assert (await db.fact_review_outbox_overview())["not_journalable"] == 0
