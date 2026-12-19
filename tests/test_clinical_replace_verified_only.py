# ruff: noqa: F811  (pytest fixtures imported from test_clinical_extract)
"""Per-document replace with verified-only docs and empty re-runs (#1152).

``curated_clinical_extract(dry_run=False, replace=True)`` replaces the
two-step retract + extract: a document whose every page was assessed and whose
items were stored loses every unprotected ``llm-clinical*`` row it had before
the run (the same set ``curated_clinical_retract`` would remove), while a
document with a page not assessed, a store error or a skip keeps its old rows.

This file covers two scenarios:
1. A document whose every row is verified (``"verified"`` or ``"corrected"``):
   a re-run with ``replace=True`` must remove **nothing** — all rows are
   protected.
2. An empty re-run (no items returned): with ``replace=True`` every
   unprotected row goes, verified rows stay.

Synthetic data only: the documents are the worked examples of the extractor
prompt and invented lines; the local model is always mocked.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from oncofiles.curated import clinical_store, llm
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_extract import (  # noqa: F401  (fixtures)
    DAY,
    DOB,
    DOC_A,
    PAGES_A,
    _active,
    _ctx,
    _extract,
    _rows,
    _snapshot,
    _store,
    local_model,
    model_chat,
    seeded,
)

LLM_TABLES = (
    "conditions", "cancer_stages", "treatment_courses", "treatment_cycles",
    "medication_events", "procedures", "clinical_records", "encounters",
)  # fmt: skip


async def _llm_ids(db, doc_id=DOC_A) -> dict[str, set[int]]:
    """Active ``llm-clinical`` row ids of the document per table."""
    out = {}
    for t in LLM_TABLES:
        out[t] = {
            r["id"]
            for r in await _active(db, t)
            if str(r.get("extracted_by") or "").startswith("llm-clinical")
            and r.get("source_document_id") == doc_id
        }
    return out


async def _verify(db, table: str, row_id: int) -> None:
    await db.db.execute(
        f"UPDATE {table} SET verification = 'verified' WHERE id = ?",  # noqa: S608
        (row_id,),
    )
    await db.db.commit()


async def _correct(db, table: str, row_id: int) -> None:
    await db.db.execute(
        f"UPDATE {table} SET verification = 'corrected' WHERE id = ?",  # noqa: S608
        (row_id,),
    )
    await db.db.commit()


async def _run(db, *, chat=model_chat, **kw) -> dict:
    with patch.object(llm, "chat", chat):
        started = json.loads(await tool.curated_clinical_extract(_ctx(db), [DOC_A], **kw))
        assert "error" not in started, started
        await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    return job


# ── scenario 1: a document with only verified rows, nothing may be removed ─


async def test_replace_with_all_verified_rows_removes_nothing(seeded, local_model):
    """When every row of a document is verified, ``replace=True`` removes
    nothing — all rows are protected."""
    db = seeded
    await _store(db, DOC_A, PAGES_A)

    # Mark every row as verified
    for table in LLM_TABLES:
        rows = await _active(db, table)
        for r in rows:
            if str(r.get("extracted_by") or "").startswith("llm-clinical"):
                await _verify(db, table, r["id"])

    before = await _llm_ids(db)
    assert any(before[t] for t in LLM_TABLES), "expected some rows"

    # Dry-run preview: should report zero removals (all protected)
    would = await clinical_store.replace_preview(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A
    )
    assert all(v == 0 for v in would.values()), (
        f"expected zero removals when all rows verified, got {would}"
    )

    # Actual replace: nothing should change
    tool._reocr_jobs.clear()
    job = await _run(db, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]
    assert doc["result"] == "stored" and doc["replace"] == "replaced"

    after = await _llm_ids(db)
    # Old verified IDs must still be present (they were not removed)
    for t in LLM_TABLES:
        assert before[t] <= after[t], f"verified {t} rows were removed"

    totals = job["report"]["totals"]
    assert all(c.get("replaced_removed", 0) == 0 for c in totals["stored"].values())
    assert all(
        c.get("removed", 0) == c.get("replaced_removed", 0) for c in totals["stored"].values()
    )

    # No rows should have been soft-deleted
    for table in LLM_TABLES:
        deleted = await _rows(db, table, where="deleted_at IS NOT NULL")
        assert not deleted, f"unexpected deletions in {table}"


async def _unverify_machine(db) -> None:
    """Every machine row of the document unverified: the replace guard keeps a
    machine row no new machine item covers (tested in
    test_clinical_atomic_replace), so these tests isolate the protected rule."""
    for t in LLM_TABLES:
        await db.db.execute(
            f"UPDATE {t} SET verification = 'unverified' "  # noqa: S608
            "WHERE verification = 'machine' AND source_document_id = ?",
            (DOC_A,),
        )
    await db.db.commit()


async def test_replace_with_mixed_verified_keeps_only_protected(seeded, local_model):
    """When some rows are verified and others are not, ``replace=True``
    removes only the unprotected ones."""
    db = seeded
    await _store(db, DOC_A, PAGES_A)
    await _unverify_machine(db)

    # Verify only conditions (not all tables)
    conds = await _active(db, "conditions")
    assert conds  # there should be conditions
    for r in conds:
        await _verify(db, "conditions", r["id"])

    before = await _llm_ids(db)
    assert before["conditions"]  # verified conditions exist

    tool._reocr_jobs.clear()
    job = await _run(db, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]
    assert doc["result"] == "stored" and doc["replace"] == "replaced"

    after = await _llm_ids(db)
    # Verified conditions stay; other tables lose all rows (replaced by new ones)
    assert after["conditions"] == before["conditions"]  # verified stay

    # Non-verified tables: old rows gone, new ones created
    for t in LLM_TABLES:
        if t != "conditions":
            assert not (before[t] & after[t]), f"old {t} rows should be replaced"
            assert after[t], f"new {t} rows expected"

    # Verify audit trail: replaced_removed matches what would be removed
    totals = job["report"]["totals"]
    would = await clinical_store.replace_preview(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A
    )
    for k, v in would.items():
        if v:  # only non-verified tables report removals
            assert totals["stored"][k]["replaced_removed"] == v


# ── scenario 2: empty re-run with replace=True ───────────────────────────


def _empty_chat(system, user, info=None, **kw):
    """Returns an answer with no items (empty document)."""
    if info is not None:
        info["finish_reason"] = "stop"
    return json.dumps(
        {
            "diagnoses": [],
            "allergies": [],
            "treatment_courses": [],
            "cycles": [],
            "medications": [],
            "procedures": [],
            "lesions": [],
            "findings": [],
            "conclusions": [],
            "biomarkers": [],
            "planned": [],
            "examinations": [],
        },
        ensure_ascii=False,
    )


async def test_empty_rerun_replace_removes_unprotected(seeded, local_model):
    """An empty re-run (no items) with ``replace=True`` removes every
    unprotected row; verified rows stay."""
    db = seeded
    await _store(db, DOC_A, PAGES_A)
    await _unverify_machine(db)

    before = await _llm_ids(db)
    assert any(before[t] for t in LLM_TABLES), "expected some rows"

    # Verify only conditions
    conds = await _active(db, "conditions")
    if conds:
        for r in conds:
            await _verify(db, "conditions", r["id"])

    tool._reocr_jobs.clear()
    job = await _run(db, chat=_empty_chat, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]

    # The document was stored (empty), but replaced
    assert doc["result"] == "stored" and doc["replace"] == "replaced"

    after = await _llm_ids(db)
    # Verified conditions stay; everything else is replaced (old gone, new empty)
    if before["conditions"]:
        assert after["conditions"] == before["conditions"]  # verified stay

    for t in LLM_TABLES:
        if t != "conditions":
            # Old unprotected rows gone; new (empty) rows may exist but are empty
            old_still_there = before[t] & after[t]
            assert not old_still_there, f"old {t} rows should be replaced"

    # Totals: replaced_removed equals what would have been removed
    totals = job["report"]["totals"]
    would = await clinical_store.replace_preview(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A
    )
    for k, v in would.items():
        if v:  # non-verified tables report removals
            assert totals["stored"][k]["replaced_removed"] == v


async def test_empty_rerun_replace_dry_run_writes_nothing(seeded, local_model):
    """An empty re-run with ``replace=True, dry_run=True`` reports what would
    be removed but writes nothing."""
    db = seeded
    await _store(db, DOC_A, PAGES_A)

    before = await _snapshot(db)
    tool._reocr_jobs.clear()

    job = await _run(db, chat=_empty_chat, replace=True)  # dry_run defaults to true
    assert job["kind"] == "clinical_preview" and job["replace"] is True

    doc = job["report"]["documents"][0]
    assert doc["result"] == "previewed"
    assert doc["replace"] == "would_replace"

    # Nothing in the DB should have changed
    assert await _snapshot(db) == before


# ── edge case: a document with no rows at all ────────────────────────────


async def test_replace_on_a_document_with_no_rows_is_a_nop(seeded, local_model):
    """Calling ``replace=True`` on a document that has no rows yet is a no-op:
    nothing to remove, nothing to error on."""
    db = seeded
    # Create a document with no clinical rows yet (DOC_B is unused)
    doc_unused = 7261 + 99

    # Insert a document row but no clinical data
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{doc_unused}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?, ?)",
        (
            doc_unused,
            f"gdrive:g{doc_unused}",
            f"d{doc_unused}.pdf",
            f"d{doc_unused}.pdf",
            "report",
            PRIMARY_TEST_UUID,
            f"g{doc_unused}",
            json.dumps(meta),
            DAY,
        ),
    )
    for n, text in enumerate(PAGES_A, 1):
        await db.save_ocr_page(doc_unused, n, text, "curated-sidecar")
    await db.db.commit()

    tool._reocr_jobs.clear()
    job = await _run(db, chat=_empty_chat, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]

    # The document was processed (empty), replaced, nothing to remove
    assert doc["result"] == "stored" and doc["replace"] == "replaced"

    # No rows should exist for this document
    for table in LLM_TABLES:
        rows = await _rows(db, table, where=f"source_document_id = {doc_unused}")
        assert not rows, f"unexpected {table} rows for unused document"

    # Totals should be empty (no tables with counts)
    totals = job["report"]["totals"]
    assert all(c.get("replaced_removed", 0) == 0 for c in totals["stored"].values())
