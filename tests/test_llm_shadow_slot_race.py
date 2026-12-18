"""The LLM shadow preview reserves its job slot before any await.

Before this fix ``curated_llm_extract_preview`` checked busy, awaited the
candidates read, and only then wrote ``_reocr_jobs[pid]``: a scorecard that
started during that await had its slot overwritten. Now the slot is reserved
synchronously right after the busy check and released on every early return;
the busy refusal names the running job's kind; the status fallback to an older
persisted dry report says when another job runs now. Synthetic data only
(2027+); the local model is mocked and no test reaches the network.
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from oncofiles import config
from oncofiles.curated import llm
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_llm_extract import DOC, _ctx, _seed, model_answer

PID = PRIMARY_TEST_UUID


@pytest.fixture
def shadow_env(monkeypatch):
    monkeypatch.setattr(config, "LLM_EXTRACT_SHADOW_DISABLED", False)
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(llm, "chat", lambda system, user, **kw: model_answer())
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    monkeypatch.setattr(tool, "_runs", {})
    monkeypatch.setattr(tool, "_readme_births", {PID: set()})


async def test_a_job_starting_during_the_candidates_read_sees_busy(db, shadow_env, monkeypatch):
    await _seed(db)
    real = db.curated_reocr_candidates
    nested: list[dict] = []

    async def candidates(*, patient_id):
        if not nested:
            # another job starter runs while the shadow preview awaits
            nested.append({"busy_kind": tool._running_job_kind(patient_id)})
            nested.append(json.loads(await tool.curated_extraction_scorecard(
                _ctx(db), document_ids=[], lab_document_ids=[DOC])))  # fmt: skip
            nested.append(
                json.loads(await tool.curated_llm_extract_preview(_ctx(db), document_ids=[DOC]))
            )
        return await real(patient_id=patient_id)

    monkeypatch.setattr(db, "curated_reocr_candidates", candidates)
    started = json.loads(await tool.curated_llm_extract_preview(_ctx(db), document_ids=[DOC]))
    assert started["state"] == "running" and started["kind"] == "llm_shadow"
    assert [d["document_id"] for d in started["documents"]] == [DOC]
    assert nested[0] == {"busy_kind": "llm_shadow"}
    assert nested[1] == {"error": "busy: a curated run, re-OCR, re-read, extraction or "
                         "preview is in progress for this patient"}  # fmt: skip
    assert nested[2] == {"error": "busy: llm_shadow"}
    job = tool._reocr_jobs[PID]
    assert job["kind"] == "llm_shadow"  # never overwritten by the scorecard
    await asyncio.wait_for(job["task"], 10)
    assert tool._reocr_jobs[PID]["state"] == "done"


async def test_nothing_to_do_releases_the_slot(db, shadow_env, monkeypatch):
    await _seed(db)
    previous = {"state": "done", "kind": "reocr", "started_at": "2027-07-01T08:00:00+00:00"}
    tool._reocr_jobs[PID] = previous
    out = json.loads(await tool.curated_llm_extract_preview(_ctx(db), document_ids=[99_999]))
    assert out == {"status": "nothing to do"}
    assert tool._reocr_jobs[PID] is previous  # the earlier job's record is back
    tool._reocr_jobs.clear()
    out = json.loads(await tool.curated_llm_extract_preview(_ctx(db), document_ids=[99_999]))
    assert out == {"status": "nothing to do"} and PID not in tool._reocr_jobs


async def test_a_failed_candidates_read_releases_the_slot(db, shadow_env, monkeypatch):
    async def broken(*, patient_id):
        assert tool._running_job_kind(patient_id) == "llm_shadow"  # reserved meanwhile
        raise RuntimeError("synthetic db failure")

    monkeypatch.setattr(db, "curated_reocr_candidates", broken)
    with pytest.raises(RuntimeError):
        await tool.curated_llm_extract_preview(_ctx(db), document_ids=[DOC])
    assert PID not in tool._reocr_jobs
    assert not tool._busy(PID)


async def test_the_busy_refusal_names_the_running_kind(db, shadow_env, caplog):
    await _seed(db)
    tool._reocr_jobs[PID] = {"state": "running", "kind": "extraction_scorecard",
                             "started_at": "2027-07-01T08:00:00+00:00"}  # fmt: skip
    with caplog.at_level(logging.INFO, logger=tool.logger.name):
        out = json.loads(await tool.curated_llm_extract_preview(_ctx(db), document_ids=[DOC]))
    assert out == {"error": "busy: extraction_scorecard"}
    lines = [r.getMessage() for r in caplog.records if "busy kind=" in r.getMessage()]
    assert lines == ["llm shadow preview refused: busy kind=extraction_scorecard"]
    assert tool._reocr_jobs[PID]["kind"] == "extraction_scorecard"  # untouched

    tool._reocr_jobs.clear()
    tool._runs[PID] = {"state": "running"}
    out = json.loads(await tool.curated_llm_extract_preview(_ctx(db), document_ids=[DOC]))
    assert out == {"error": "busy: curated_run"}


def test_the_running_kind_is_a_code():
    tool._reocr_jobs.pop(PID, None)
    try:
        tool._reocr_jobs[PID] = {"state": "running", "kind": "Not A Code!"}
        assert tool._running_job_kind(PID) == "unknown"
        tool._reocr_jobs[PID] = {"state": "done", "kind": "reocr"}
        assert tool._running_job_kind(PID) is None
    finally:
        tool._reocr_jobs.pop(PID, None)


async def test_the_status_fallback_marks_an_older_row_while_another_job_runs(db, shadow_env):
    await tool._persist_dry_report(db, PID, {
        "kind": "llm_shadow", "dry_run": True, "state": "done",
        "started_at": "2027-06-30T08:00:00+00:00", "finished_at": "2027-06-30T08:05:00+00:00",
        "report": {"documents": [{"document_id": DOC, "result": "compared"}]},
    })  # fmt: skip
    # nothing in memory: the row answers without a hint
    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, "llm_shadow"))
    assert out["source"] == "db" and "stale_hint" not in out and "running_now" not in out
    # a finished job of another kind in memory: still no hint
    tool._reocr_jobs[PID] = {"state": "done", "kind": "extraction_scorecard"}
    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, "llm_shadow"))
    assert "stale_hint" not in out
    # another kind RUNS now: the old row is marked, the running kind named
    tool._reocr_jobs[PID] = {"state": "running", "kind": "extraction_scorecard",
                             "started_at": "2027-07-01T08:00:00+00:00"}  # fmt: skip
    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, "llm_shadow"))
    assert out["source"] == "db" and out["kind"] == "llm_shadow"
    assert out["stale_hint"] == "different_job_running"
    assert out["running_now"] == {"kind": "extraction_scorecard",
                                  "started_at": "2027-07-01T08:00:00+00:00"}  # fmt: skip
