"""#1067: the job status answers only for the requested job kind.

A job lost with its container (a rolling deploy) left no in-memory state, and
``curated_reocr_status`` / ``python -m oncofiles.ops --status <kind>`` then
showed the newest re-OCR ``curated_runs`` row of an older day as if it were the
requested job. With ``kind`` the status now says ``state: none`` (plus
``result: kind_mismatch`` and the other job's kind, ids and times), and a DB
row is returned only when its trigger IS the requested kind. Synthetic data
only; no report text is ever part of a mismatch answer.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from oncofiles.tools import curated as tool
from tests.helpers import PATIENT_A_UUID

PID = PATIENT_A_UUID


@pytest.fixture(autouse=True)
def _no_jobs(monkeypatch):
    monkeypatch.setattr(tool, "_reocr_jobs", {})

    async def no_targets(db, pid, document_ids, **kwargs):
        return []

    monkeypatch.setattr(tool, "_reocr_targets", no_targets)


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


async def _old_reocr_row(db, trigger="reocr"):
    row_id = await db.insert_curated_run(patient_id=PID, dry_run=True, trigger=trigger)
    await db.finish_curated_run(
        row_id, patient_id=PID, status="ok", message="done",
        report={"run_id": "synthetic-run-2027", "documents": [{"document_id": 7}]},
    )  # fmt: skip
    return row_id


async def _status(db, kind=None):
    return json.loads(await tool.curated_reocr_status(_ctx(db), None, kind))


async def test_lost_dry_job_after_a_restart_is_none(db):
    """A classify_scorecard job lost with its container, no DB row of any kind."""
    out = await _status(db, "classify_scorecard")
    assert out == {"state": "none", "kind": "classify_scorecard"}


async def test_db_row_of_another_kind_is_a_kind_mismatch(db):
    row_id = await _old_reocr_row(db)
    out = await _status(db, "classify_scorecard")
    assert out["state"] == "none"
    assert out["kind"] == "classify_scorecard"
    assert out["result"] == "kind_mismatch"
    found = out["found"]
    assert found["source"] == "db" and found["kind"] == "reocr"
    assert found["run_row_id"] == row_id and found["run_id"] == "synthetic-run-2027"
    assert found["state"] == "ok" and found["started_at"] and found["finished_at"]
    # the other job is never presented as the requested one
    assert "job" not in out and "report" not in json.dumps(out)


async def test_reread_is_not_answered_by_a_reocr_row(db):
    await _old_reocr_row(db, "reocr")
    out = await _status(db, "reread")
    assert out["result"] == "kind_mismatch" and out["found"]["kind"] == "reocr"


async def test_matching_db_row_is_still_returned(db):
    row_id = await _old_reocr_row(db)
    out = await _status(db, "reocr")
    assert out["state"] == "ok" and out["kind"] == "reocr"
    assert out["job"]["id"] == row_id and out["candidates"] == 0


async def test_no_kind_keeps_the_old_fallback(db):
    row_id = await _old_reocr_row(db)
    out = await _status(db)
    assert out["state"] == "ok" and out["job"]["id"] == row_id and "kind" not in out


async def test_in_memory_job_of_another_kind_is_a_mismatch(db):
    tool._reocr_jobs[PID] = {
        "state": "running", "kind": "reocr", "dry_run": True,
        "started_at": "2027-05-01T10:00:00Z", "task": None,
    }  # fmt: skip
    out = await _status(db, "classify_scorecard")
    assert out["result"] == "kind_mismatch"
    assert out["found"] == {
        "source": "memory", "kind": "reocr", "state": "running",
        "started_at": "2027-05-01T10:00:00Z", "finished_at": None,
    }  # fmt: skip


async def test_in_memory_job_of_the_kind_is_returned(db):
    tool._reocr_jobs[PID] = {"state": "running", "kind": "classify_scorecard", "task": None}
    out = await _status(db, "classify_scorecard")
    assert out == {"state": "running", "kind": "classify_scorecard"}
    out = await _status(db)  # no kind: unchanged
    assert out == {"state": "running", "kind": "classify_scorecard"}


async def test_invalid_kind_is_refused(db):
    out = await _status(db, "Reocr; DROP")
    assert out == {"error": "invalid_value", "param": "kind"}


# ── CLI ──────────────────────────────────────────────────────────────────────


class _FakeClient:
    calls: list = []
    answer: str = ""

    def __init__(self, transport, timeout=None):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call_tool(self, name, arguments, raise_on_error=False):
        _FakeClient.calls.append((name, dict(arguments)))
        return SimpleNamespace(content=[SimpleNamespace(text=_FakeClient.answer)], is_error=False)


async def test_cli_passes_the_kind_and_prints_the_mismatch_as_json(monkeypatch):
    import fastmcp

    from oncofiles import ops

    answer = {"state": "none", "kind": "classify_scorecard", "result": "kind_mismatch",
              "found": {"source": "db", "kind": "reocr", "run_row_id": 3}}  # fmt: skip
    _FakeClient.calls, _FakeClient.answer = [], json.dumps(answer)
    monkeypatch.setattr(fastmcp, "Client", _FakeClient)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-operator-token")
    monkeypatch.setenv("ONCOFILES_OPS_URL", "http://127.0.0.1:9/ops/mcp")
    out, err = io.StringIO(), io.StringIO()
    code = await ops.run(["--status", "classify_scorecard", "--patient", "alma"], out=out, err=err)
    assert code == 0
    assert _FakeClient.calls == [
        ("curated_reocr_status", {"patient_slug": "alma", "kind": "classify_scorecard"})
    ]
    printed = json.loads(out.getvalue())
    assert printed["state"] == "none" and printed["result"] == "kind_mismatch"
    assert "'reocr'" in err.getvalue()


async def test_cli_run_status_sends_no_kind(monkeypatch):
    import fastmcp

    from oncofiles import ops

    _FakeClient.calls, _FakeClient.answer = [], json.dumps({"state": "idle"})
    monkeypatch.setattr(fastmcp, "Client", _FakeClient)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-operator-token")
    monkeypatch.setenv("ONCOFILES_OPS_URL", "http://127.0.0.1:9/ops/mcp")
    code = await ops.run(["--status", "run", "--patient", "alma"],
                         out=io.StringIO(), err=io.StringIO())  # fmt: skip
    assert code == 0
    assert _FakeClient.calls == [("curated_folder_status", {"patient_slug": "alma"})]
