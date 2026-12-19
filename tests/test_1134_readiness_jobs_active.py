"""#1134: operator /readiness.jobs_active lists the running background jobs.

Kinds, start times, a writes flag and a docs count only (never a patient id,
slug, document id or filename); in memory; the public /readiness and /health
are unchanged. Synthetic values only.
"""

from __future__ import annotations

import inspect
import json
import time

import pytest

from oncofiles.tools import curated
from tests.test_one_scheduler_per_process import OPERATOR_TOKEN, _request

PID_A = "00000000-0000-4000-8000-0000000000aa"
PID_B = "00000000-0000-4000-8000-0000000000bb"
PID_C = "00000000-0000-4000-8000-0000000000cc"
SECRET_NAME = "20270101_Synthetic_Clinic_Labs_SampleName.pdf"


@pytest.fixture(autouse=True)
def _registries(monkeypatch):
    monkeypatch.setattr(curated, "_runs", {})
    monkeypatch.setattr(curated, "_reocr_jobs", {})
    monkeypatch.setattr(curated, "_restoring", {})


def test_empty():
    assert curated.jobs_active() == {"count": 0, "write_capable_count": 0, "jobs": []}


def test_entries_keys_and_counts():
    curated._reocr_jobs[PID_A] = {
        "state": "running", "kind": "clinical_preview", "dry_run": True,
        "started_at": "2027-03-01T10:00:00+00:00", "task": object(),
        "documents": [{"document_id": 11, "filename": SECRET_NAME}, {"document_id": 12}],
    }  # fmt: skip
    curated._reocr_jobs[PID_B] = {
        "state": "running", "kind": "reocr", "dry_run": False,
        "started_at": "2027-03-01T09:00:00+00:00",
        "documents": [{"document_id": 21, "filename": SECRET_NAME}],
    }  # fmt: skip
    curated._reocr_jobs[PID_C] = {"state": "done", "kind": "lab_extract"}  # finished: left out
    curated._restoring[PID_C] = {
        "kind": "restore", "state": "running", "document_id": 31,
        "backup_id": "synthetic-backup", "started_at": "2027-03-01T11:00:00+00:00",
    }  # fmt: skip
    curated._runs[PID_A] = {"state": "running", "started": time.time(), "trigger": "auto"}
    out = curated.jobs_active()
    assert set(out) == {"count", "write_capable_count", "jobs"}
    assert out["count"] == 4
    assert out["write_capable_count"] == 3
    for job in out["jobs"]:
        assert tuple(job) == curated.JOB_ACTIVE_KEYS
    by_kind = {j["kind"]: j for j in out["jobs"]}
    assert by_kind["clinical_preview"] == {
        "kind": "clinical_preview", "started_at": "2027-03-01T10:00:00+00:00",
        "writes": False, "docs": 2,
    }  # fmt: skip
    assert by_kind["reocr"]["writes"] is True and by_kind["reocr"]["docs"] == 1
    assert by_kind["restore"]["docs"] == 1 and by_kind["restore"]["writes"] is True
    run = by_kind["curated_run"]
    assert run["writes"] is True and run["docs"] is None and run["started_at"]
    # sorted by start time
    starts = [j["started_at"] for j in out["jobs"] if j["kind"] != "curated_run"]
    assert starts == sorted(starts)
    raw = json.dumps(out)
    leaks = (PID_A, PID_B, PID_C, SECRET_NAME, "synthetic-backup", "auto")
    for leak in (*leaks, "document_id", "filename"):
        assert leak not in raw, leak


def test_every_dry_kind_is_not_write_capable():
    for i, kind in enumerate(sorted(curated._NO_WRITE_KINDS)):
        curated._reocr_jobs[f"pid-{i}"] = {"state": "running", "kind": kind}
    out = curated.jobs_active()
    assert out["count"] == len(curated._NO_WRITE_KINDS)
    assert out["write_capable_count"] == 0
    assert all(j["docs"] is None and j["started_at"] is None for j in out["jobs"])


def test_write_capable_matches_run_active():
    curated._reocr_jobs[PID_A] = {"state": "running", "kind": "chat_scorecard"}
    assert not curated.run_active() and curated.jobs_active()["write_capable_count"] == 0
    curated._restoring[PID_B] = {"state": "running", "kind": "fact_review_journal"}
    assert curated.run_active() and curated.jobs_active()["write_capable_count"] == 1


def test_reading_has_no_side_effects():
    job = {"state": "running", "kind": "reread", "documents": [{"document_id": 1}]}
    curated._reocr_jobs[PID_A] = job
    before = json.dumps(job, sort_keys=True)
    curated.jobs_active()
    assert json.dumps(job, sort_keys=True) == before
    assert list(curated._reocr_jobs) == [PID_A]


def test_no_db_or_drive_in_source():
    src = inspect.getsource(curated.jobs_active) + inspect.getsource(curated._job_docs)
    for word in ("await", "db.", "gdrive", "Drive("):
        assert word not in src, word


async def test_operator_readiness_has_jobs_active(monkeypatch):
    import oncofiles.server as server

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    curated._reocr_jobs[PID_A] = {
        "state": "running", "kind": "extraction_scorecard",
        "started_at": "2027-03-01T10:00:00+00:00", "documents": [{"document_id": 5}],
    }  # fmt: skip
    request, _db = _request(operator=True)
    body = json.loads((await server.readiness(request)).body)
    assert body["jobs_active"]["count"] == 1
    assert body["jobs_active"]["write_capable_count"] == 0
    assert body["jobs_active"]["jobs"][0]["kind"] == "extraction_scorecard"
    assert PID_A not in json.dumps(body["jobs_active"])


async def test_public_readiness_and_health_unchanged(monkeypatch):
    import oncofiles.server as server

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    # /health's memory ceiling must not see the real pytest RSS (#1213)
    monkeypatch.setattr(server, "get_rss_mb", lambda: 100.0)
    curated._reocr_jobs[PID_A] = {"state": "running", "kind": "lab_preview"}
    request, _db = _request(operator=False)
    body = json.loads((await server.readiness(request)).body)
    assert set(body) == {"status", "version", "db"}
    health = json.loads((await server.health(request)).body)
    assert "jobs_active" not in health
    assert health["curated_run_active"] is False  # a dry job never blocks CI


@pytest.mark.parametrize("kind", ["promote", "restore"])
def test_a_dry_promote_or_restore_never_holds_a_deploy(kind):
    """2026-12-18: a dry promote / restore only reads Drive; it must not keep
    /health curated_run_active true (a deploy may cut it). A real one still does."""
    curated._restoring[PID_A] = {"kind": kind, "state": "running", "dry_run": True,
                                 "started_at": "2027-03-01T11:00:00+00:00"}  # fmt: skip
    assert curated.run_active() is False
    out = curated.jobs_active()
    assert out["count"] == 1 and out["write_capable_count"] == 0
    assert out["jobs"][0]["writes"] is False
    curated._restoring[PID_A]["dry_run"] = False
    assert curated.run_active() is True
    assert curated.jobs_active()["write_capable_count"] == 1


def test_a_restoring_entry_without_dry_run_still_counts():
    curated._restoring[PID_A] = {"kind": "fact_review_journal", "state": "running"}
    assert curated.run_active() is True
