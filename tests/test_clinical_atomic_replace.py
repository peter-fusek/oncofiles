# ruff: noqa: F811  (pytest fixtures imported from test_clinical_extract)
"""Atomic per-document replace of the clinical extractor's rows (#1146).

``curated_clinical_extract(dry_run=False, replace=True)`` replaces the
two-step retract + extract: a document whose every page was assessed and whose
items were stored loses every unprotected ``llm-clinical*`` row it had before
the run (the same set ``curated_clinical_retract`` would remove), while a
document with a page not assessed, a store error or a skip keeps its old rows.
Synthetic data only: the documents are the worked examples of the extractor
prompt and invented lines; the local model is always mocked.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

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
    "conditions", "cancer_stages", "treatment_courses", "treatment_cycles", "medication_events",
    "procedures", "clinical_records", "encounters",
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


async def _replace_store(db, items, **kw):
    return await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, items=items, document_date=DAY,
        birth_dates={DOB}, model="mock-model", replace=True, **kw,
    )  # fmt: skip


async def _verify(db, table: str, row_id: int) -> None:
    await db.db.execute(
        f"UPDATE {table} SET verification = 'verified' WHERE id = ?",  # noqa: S608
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


def _fails_page_two(system, user, info=None, **kw):
    if user.startswith("Page 2"):
        info["finish_reason"] = "length"
        return ""
    return model_chat(system, user, info=info, **kw)


# ── the store: a full success replaces everything unprotected ───────────


async def test_full_success_removes_unreturned_rows_but_keeps_verified_ones(seeded):
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    primary = next(
        c for c in await _active(db, "conditions") if c["printed_text"] == "Zhubný nádor sigmoidea"
    )
    kras = next(r for r in await _active(db, "clinical_records") if r["code"] == "KRAS")
    await _verify(db, "conditions", primary["id"])
    await _verify(db, "clinical_records", kras["id"])
    # every other row unverified: the replace guard keeps only machine rows
    # (tested on its own below), so here every unprotected row goes
    for t in LLM_TABLES:
        await db.db.execute(
            f"UPDATE {t} SET verification = 'unverified' "  # noqa: S608
            "WHERE verification = 'machine' AND source_document_id = ?",
            (DOC_A,),
        )
    await db.db.commit()
    before = await _llm_ids(db)
    would = await clinical_store.replace_preview(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A
    )
    retract_would = await clinical_store.retract_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, reason="", dry_run=True
    )
    assert would == {
        k: c["removed"] for k, c in retract_would["stored"].items() if c.get("removed")
    }  # the same set the retract would remove

    # a sampled re-run that returns only one biomarker and nothing else
    fewer = [i for i in items if i["kind"] == "biomarkers"][:1]
    res = await _replace_store(db, fewer)

    after = await _llm_ids(db)
    old_left = {t: ids & before[t] for t, ids in after.items()}
    assert old_left["conditions"] == {primary["id"]}  # the verified diagnosis stays
    assert old_left["clinical_records"] == {kras["id"]}  # the verified marker stays
    assert not any(old_left[t] for t in LLM_TABLES if t not in ("conditions", "clinical_records"))
    stored = res["stored"]
    assert not any(c.get("kept_missing_in_rerun") for c in stored.values())  # no union
    assert {k: c["replaced_removed"] for k, c in stored.items() if c.get("replaced_removed")} == (
        would
    )
    assert all(c.get("replaced_removed", 0) == c.get("removed", 0) for c in stored.values())
    deleted = await _rows(db, "conditions", where="deleted_at IS NOT NULL")
    assert deleted and all(d["deleted_by"].startswith("replace by llm-clinical") for d in deleted)
    assert all(d["verification"] == "unverified" for d in deleted)


async def test_the_guard_keeps_machine_rows_no_new_machine_item_covers(seeded):
    """2026-12-18 (a production NGS report): a replace whose re-run returned no
    procedures dropped two machine-verified ones. A machine row is now only
    replaced by a NEW machine item of the same key; the others stay."""
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    before = await _llm_ids(db)
    machine_procs = {
        r["id"]
        for r in await _active(db, "procedures")
        if r["verification"] == "machine" and r["source_document_id"] == DOC_A
    }
    assert machine_procs  # the example page has machine-verified procedures
    detail = await clinical_store.replace_preview_detail(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A,
        items=[i for i in items if i["kind"] == "biomarkers"],
    )  # fmt: skip
    assert detail["kept_machine"].get("procedures") == len(machine_procs)
    # the re-run returns only the biomarkers: no procedure covers the old ones
    res = await _replace_store(db, [i for i in items if i["kind"] == "biomarkers"])
    after = await _llm_ids(db)
    assert machine_procs <= after["procedures"]  # they stayed
    assert res["stored"]["procedures"].get("kept_machine") == len(machine_procs)
    assert res["stored"]["procedures"].get("removed", 0) == 0
    # a machine biomarker the new run returns again (same key) is replaced
    old_markers = before["clinical_records"] & after["clinical_records"]
    assert not any(
        r["id"] in old_markers for r in await _active(db, "clinical_records")
        if r["verification"] == "machine" and r["code"] == "KRAS"
    )  # fmt: skip


async def test_undo_restores_the_replaced_rows_and_removes_the_new_ones(seeded):
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    for t in LLM_TABLES:  # unverified: the replace removes every old row
        await db.db.execute(
            f"UPDATE {t} SET verification = 'unverified' "  # noqa: S608
            "WHERE verification = 'machine' AND source_document_id = ?",
            (DOC_A,),
        )
    await db.db.commit()
    before = await _llm_ids(db)
    await _replace_store(db, [i for i in items if i["kind"] == "biomarkers"][:1])
    replaced = await _llm_ids(db)
    assert replaced != before
    dry = await clinical_store.undo_replace_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, reason="", dry_run=True
    )
    assert dry["result"] == "would_undo" and dry["would_restore"] and dry["would_remove"]
    assert await _llm_ids(db) == replaced  # a dry run writes nothing
    wrong = await clinical_store.undo_replace_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, reason="x", dry_run=False,
        expect_replaced_at="not-the-run",
    )  # fmt: skip
    assert wrong["result"] == "refused" and wrong["code"] == "replaced_at_mismatch"
    done = await clinical_store.undo_replace_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, reason="undo by test",
        dry_run=False, expect_replaced_at=dry["replaced_at"],
    )  # fmt: skip
    assert done["result"] == "undone"
    assert await _llm_ids(db) == before  # exactly the rows from before the replace


async def test_undo_without_a_replace_says_so(seeded):
    db = seeded
    await _store(db, DOC_A, PAGES_A)
    out = await clinical_store.undo_replace_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, reason="", dry_run=True
    )
    assert out == {"result": "no_replace"}


async def test_a_store_error_removes_nothing(seeded):
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    before = await _llm_ids(db)

    async def boom(*a, **kw):
        raise RuntimeError("invented store failure")

    with (
        patch.object(db, "insert_extracted_record", boom),
        pytest.raises(RuntimeError),
    ):
        await _replace_store(db, items)
    after = await _llm_ids(db)
    assert all(before[t] <= after[t] for t in LLM_TABLES)  # every old row is still active


# ── the tool: a failed page keeps the old rows ──────────────────────────


async def test_a_page_not_assessed_keeps_the_old_rows(seeded, local_model):
    db = seeded
    await _store(db, DOC_A, PAGES_A)
    before = await _llm_ids(db)
    assert before["conditions"]

    job = await _run(db, chat=_fails_page_two, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]
    assert doc["result"] == "skipped" and doc["pages_not_assessed"] == [2]
    assert doc["replace"] == "kept_old_rows" and doc["replace_code"] == "page_not_assessed"
    assert await _llm_ids(db) == before  # nothing removed, nothing added
    totals = job["report"]["totals"]["replace"]
    assert totals["results"] == {"kept_old_rows": 1}
    assert totals["codes"] == {"page_not_assessed": 1}
    assert job["report"]["replace"] is True


async def test_a_store_failure_in_the_job_is_reported_and_keeps_old_rows(seeded, local_model):
    db = seeded
    await _store(db, DOC_A, PAGES_A)
    before = await _llm_ids(db)

    async def boom(*a, **kw):
        raise RuntimeError("invented store failure")

    with patch.object(clinical_store, "store_document", boom):
        job = await _run(db, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]
    assert doc["result"] == "failed"
    assert doc["replace"] == "kept_old_rows" and doc["replace_code"] == "store_failed"
    assert await _llm_ids(db) == before


async def test_a_full_replace_run_reports_counts_and_audits_them(seeded, local_model):
    db = seeded
    first = await _run(db, dry_run=False)
    added = {
        k: c["added"] for k, c in first["report"]["totals"]["stored"].items() if c.get("added")
    }
    before = await _llm_ids(db)
    tool._reocr_jobs.clear()

    job = await _run(db, dry_run=False, replace=True)
    doc = job["report"]["documents"][0]
    assert doc["result"] == "stored" and doc["replace"] == "replaced"
    assert doc["replaced_removed"] == added  # every unprotected row of the first run
    after = await _llm_ids(db)
    assert all(not (after[t] & before[t]) for t in LLM_TABLES)  # all old rows replaced
    assert all(after[t] for t in LLM_TABLES if before[t])
    assert job["report"]["totals"]["replace"]["replaced_removed"] == added

    logs = await _rows(
        db,
        "activity_log",
        where="tool_name = 'curated_clinical_extract'",
    )
    last = logs[-1]
    assert json.loads(last["input_summary"])["replace"] is True
    assert json.loads(last["output_summary"])["replaced_removed"] == added
    dumped = last["input_summary"] + last["output_summary"]
    assert "Zhubný" not in dumped and "C18.7" not in dumped  # counts only


# ── the dry run reports what would be removed and writes nothing ─────────


async def test_replace_with_dry_run_reports_counts_and_writes_nothing(seeded, local_model):
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    would = (await clinical_store.replace_preview_detail(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, items=items
    ))["remove"]  # fmt: skip
    assert would
    before = await _snapshot(db)

    job = await _run(db, replace=True)  # dry_run defaults to true
    assert job["kind"] == "clinical_preview" and job["replace"] is True
    doc = job["report"]["documents"][0]
    assert doc["result"] == "previewed"
    # the job's own items decide the guard (its document date may key the
    # biomarkers differently from this test's extraction): only the shape
    assert doc["replace"] == "would_replace" and doc["replace_would_remove"]
    assert set(doc["replace_would_remove"]) <= set(would) | set(doc["replace_kept_machine"])
    assert job["report"]["totals"]["replace"]["would_remove"] == doc["replace_would_remove"]
    assert await _snapshot(db) == before

    tool._reocr_jobs.clear()
    job = await _run(db, chat=_fails_page_two, replace=True)
    doc = job["report"]["documents"][0]
    assert doc["replace"] == "would_keep_old_rows" and doc["replace_code"] == "page_not_assessed"
    assert await _snapshot(db) == before


# ── the default keeps today's behaviour ─────────────────────────────────


async def test_default_has_no_replace_keys_and_keeps_the_union(seeded, local_model):
    db = seeded
    await _run(db, dry_run=False)
    tool._reocr_jobs.clear()
    job = await _run(db, dry_run=False)
    assert "replace" not in job and "replace" not in job["report"]
    assert "replace" not in job["report"]["totals"]
    doc = job["report"]["documents"][0]
    assert not {k for k in doc if k.startswith("replace")}
    assert not any(c.get("replaced_removed") for c in doc["stored"].values())
    deleted = await _rows(db, "conditions", where="deleted_at IS NOT NULL")
    assert all(d["deleted_by"].startswith("re-extraction by") for d in deleted)
    logs = await _rows(db, "activity_log", where="tool_name = 'curated_clinical_extract'")
    assert "replace" not in json.loads(logs[-1]["input_summary"])
    assert "replaced_removed" not in json.loads(logs[-1]["output_summary"])


async def test_replace_must_be_a_boolean(seeded, local_model):
    db = seeded
    for dry_run in (True, False):
        out = json.loads(
            await tool.curated_clinical_extract(_ctx(db), [DOC_A], dry_run=dry_run, replace="yes")
        )
        assert out == {"error": "invalid_value", "param": "replace"}
    assert PRIMARY_TEST_UUID not in tool._reocr_jobs


async def test_dry_replace_reports_machine_verified_rows_it_would_remove(seeded, local_model):
    """A dry replace also says how many removed rows are machine-verified, so
    verified text a re-run does not return is visible before a write."""
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    plain = await clinical_store.replace_preview_detail(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A
    )
    assert plain["remove"] == await clinical_store.replace_preview(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A
    )
    assert plain["machine"]  # the stored rows include machine-verified ones
    for target, n in plain["machine"].items():
        assert 0 < n <= plain["remove"][target]
    detail = await clinical_store.replace_preview_detail(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, items=items
    )  # with the new run's items: only machine rows a new machine item covers go
    for target, n in detail["machine"].items():
        assert n <= plain["machine"][target]

    job = await _run(db, replace=True)
    doc = job["report"]["documents"][0]
    for target, n in doc["replace_would_remove_machine"].items():
        assert 0 < n <= plain["machine"][target]
    # every machine row is either replaced by a new machine item or kept
    for target, n in plain["machine"].items():
        removed = doc["replace_would_remove_machine"].get(target, 0)
        assert removed + doc["replace_kept_machine"].get(target, 0) == n
    assert (
        job["report"]["totals"]["replace"]["would_remove_machine"]
        == (doc["replace_would_remove_machine"])
    )


async def test_the_undo_tool_needs_the_dry_runs_replaced_at(seeded):
    db = seeded
    items = (await _extract(db, PAGES_A))["items"]
    await _store(db, DOC_A, PAGES_A)
    await _replace_store(db, [i for i in items if i["kind"] == "biomarkers"][:1])
    dry = json.loads(await tool.curated_clinical_undo_replace(_ctx(db), DOC_A))
    (doc,) = dry["documents"]
    undo = doc["undo"]
    assert dry["dry_run"] is True and undo["result"] == "would_undo"
    missing = json.loads(await tool.curated_clinical_undo_replace(
        _ctx(db), DOC_A, dry_run=False, reason="test"
    ))  # fmt: skip
    assert missing == {"error": "missing_field", "param": "expect_replaced_at"}
    with patch("oncofiles.pre_store.make_copy", lambda db, job: "copy.db"):
        real = json.loads(await tool.curated_clinical_undo_replace(
            _ctx(db), DOC_A, dry_run=False, reason="test",
            expect_replaced_at=undo["replaced_at"],
        ))  # fmt: skip
    assert real["documents"][0]["undo"]["result"] == "undone"
    assert real["pre_store"] == "copy.db"
