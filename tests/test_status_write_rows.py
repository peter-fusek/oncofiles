"""A clinical / lab WRITE job row is readable by id through the status tool.

Ops finding 2026-12-16: after a restart the batches of a real clinical
re-extraction could not be read back (``--run-row-id`` knew only dry-report and
re-OCR rows), so per-batch counts were lost.
"""

from __future__ import annotations

import json

from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_extract import _ctx

PID = PRIMARY_TEST_UUID


async def _write_row(db, trigger: str, kind: str) -> int:
    row_id = await db.insert_curated_run(patient_id=PID, dry_run=False, trigger=trigger)
    await db.finish_curated_run(
        row_id,
        patient_id=PID,
        status="ok",
        message="",
        report={"kind": kind, "documents": [{"document_id": 7, "result": "stored"}]},
    )
    return row_id


async def test_write_rows_read_by_id_as_their_job_kind(db, monkeypatch):
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    clinical = await _write_row(db, "clinical", "clinical_extract")
    lab = await _write_row(db, "lab", "lab_extract")

    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, "clinical_extract", clinical))
    assert (out["state"], out["kind"], out["source"]) == ("ok", "clinical_extract", "db")
    assert out["job"]["id"] == clinical
    assert out["job"]["report"]["documents"][0]["document_id"] == 7

    any_kind = json.loads(await tool.curated_reocr_status(_ctx(db), None, None, lab))
    assert any_kind["kind"] == "lab_extract" and any_kind["job"]["id"] == lab

    wrong = json.loads(await tool.curated_reocr_status(_ctx(db), None, "lab_extract", clinical))
    assert wrong["result"] == "not_found" and "job" not in wrong


async def test_a_curated_run_row_stays_unreadable_by_id(db, monkeypatch):
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    row_id = await db.insert_curated_run(patient_id=PID, dry_run=False, trigger="manual")
    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, None, row_id))
    assert out["result"] == "not_found"
