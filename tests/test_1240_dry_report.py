"""#1240: a finished DRY extraction job's report survives a deploy.

A dry clinical / lab / shadow job wrote its report only into the in-memory
job registry, which a deploy drops. Now it leaves one ``curated_runs`` row
(trigger ``dry_report``) with codes, counts and document ids only; the status
falls back to it and an older row stays readable by id. Never a run, never a
preview gate, never a scorecard baseline. Synthetic data only (2027+); the
local model is mocked and no test reaches the network.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import patch

from oncofiles.curated import dry_report, llm
from oncofiles.database import _curated, _lifecycle_mail
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_extract import (  # noqa: F401 (fixtures)
    DOC_A,
    DOC_B,
    _ctx,
    local_model,
    model_chat,
    seeded,
)

PID = PRIMARY_TEST_UUID

# the lock: exactly these keys may be persisted (#1240); widen only on purpose
PERSISTED_TOP_KEYS = {
    "kind", "state", "error", "started_at", "finished_at", "dry_run", "extractor", "verifier",
    "writer", "dob_known", "write_enabled", "automatic", "replace", "settings", "timing",
    "warnings", "totals", "documents",
}  # fmt: skip
NEVER_PERSISTED = {
    "page_diagnostics", "unmapped_labels", "unmapped_labels_omitted", "code_proposal_list",
    "code_proposal_list_omitted", "date_shapes_unverified", "evidence", "label", "text",
}  # fmt: skip


def test_the_whitelist_is_locked():
    assert set(dry_report._TOP_KEYS) | {"kind", "state", "error", "started_at",
                                        "finished_at"} == PERSISTED_TOP_KEYS  # fmt: skip
    assert not dry_report.DOC_KEYS & NEVER_PERSISTED
    assert dry_report.KINDS <= tool._NO_WRITE_KINDS  # a deploy may still cut a running one
    assert dry_report.TRIGGER == "dry_report"


def test_the_trigger_is_never_a_run():
    assert "'dry_report'" in _curated._NOT_RUNS
    assert "'dry_report'" in _lifecycle_mail._NOT_RUNS


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def test_persisted_drops_text_and_unknown_keys():
    job = {
        "kind": "llm_shadow", "state": "done", "dry_run": True,
        "started_at": "2027-05-01T01:00:00+00:00", "finished_at": "2027-05-01T01:09:00+00:00",
        "task": object(), "caller_email_hash": "abc",
        "report": {
            "dry_run": True, "extractor": "llm-extract-v99", "message": "free text here",
            "totals": {"agree": 3, "unverified_reasons": {"date_missing": 2},
                       "note": "Plumbizin forte 41,93"},
            "documents": [{
                "document_id": 9001, "category": "labs", "result": "compared", "agree": 3,
                "llm_only_codes": ["QALT", "Zorbitanox forte"],
                "page_diagnostics": [{"answer": {"masked": "aaaa 99,99"}}],
                "unmapped_labels": [{"label": "Plumbizin", "count": 2}],
                "date_shapes_unverified": {"99.9.9999": 1},
                "error": "a page was not assessed: nothing stored",
            }],
        },
    }  # fmt: skip
    out = dry_report.persisted("llm_shadow", job)
    assert set(out) <= PERSISTED_TOP_KEYS
    assert "message" not in out and "task" not in out and "caller_email_hash" not in out
    assert out["totals"] == {"agree": 3, "unverified_reasons": {"date_missing": 2}}
    doc = out["documents"][0]
    assert doc == {"document_id": 9001, "category": "labs", "result": "compared", "agree": 3,
                   "llm_only_codes": ["QALT"]}  # fmt: skip
    assert not any(" " in s for s in _strings(out))


async def _tables_except_runs(db):
    out = {}
    for table in ("clinical_records", "conditions", "procedures", "encounters", "provenance"):
        async with db.db.execute(f"SELECT * FROM {table} ORDER BY 1") as cur:  # noqa: S608
            out[table] = [tuple(dict(r).values()) for r in await cur.fetchall()]
    return out


async def _dry_rows(db):
    async with db.db.execute(
        "SELECT id, trigger, dry_run, status, report_json FROM curated_runs ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _preview(db, ids):
    with patch.object(llm, "chat", model_chat):
        started = json.loads(await tool.curated_clinical_extract_preview(_ctx(db), ids))
        assert started["kind"] == "clinical_preview"
        await asyncio.wait_for(tool._reocr_jobs[PID]["task"], 10)
    return tool._reocr_jobs[PID]


async def test_a_finished_dry_clinical_job_writes_one_row(seeded, local_model, monkeypatch):  # noqa: F811
    db = seeded
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    before = await _tables_except_runs(db)
    job = await _preview(db, [DOC_A, DOC_B])
    assert job["state"] == "done"
    assert await _tables_except_runs(db) == before  # still a dry run: no fact written
    rows = await _dry_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert (row["trigger"], row["dry_run"], row["status"]) == ("dry_report", 1, "ok")
    assert job["run_row_id"] == row["id"]
    report = json.loads(row["report_json"])
    assert set(report) <= PERSISTED_TOP_KEYS
    assert report["kind"] == "clinical_preview" and report["dry_run"] is True
    assert [d["document_id"] for d in report["documents"]] == [DOC_A, DOC_B]
    for d in report["documents"]:
        assert set(d) <= dry_report.DOC_KEYS
    assert report["totals"]["counts"] == job["report"]["totals"]["counts"]
    # codes and counts only: no string with a space, no page diagnostics
    assert not any(" " in s for s in _strings(report))
    assert "page_diagnostics" not in row["report_json"]
    # never a run, never the preview gate, never a scorecard baseline
    assert await db.list_curated_runs(patient_id=PID) == []
    assert await db.list_curated_run_activity(patient_id=PID) == []
    assert await db.get_last_scorecard(patient_id=PID) is None
    assert await db.get_last_scorecard(patient_id=PID, kind="classification") is None

    # a simulated restart: the registry is empty, the status reads the row
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, "clinical_preview"))
    assert out["state"] == "ok" and out["kind"] == "clinical_preview" and out["source"] == "db"
    assert out["job"]["id"] == row["id"] and out["job"]["trigger"] == "dry_report"
    assert [d["document_id"] for d in out["job"]["report"]["documents"]] == [DOC_A, DOC_B]
    # another dry kind has no row: unchanged answer
    other = json.loads(await tool.curated_reocr_status(_ctx(db), None, "lab_preview"))
    assert other == {"state": "none", "kind": "lab_preview"}

    # a second batch: the newest answers, the older one by its id
    await _preview(db, [DOC_A])
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    newest = json.loads(await tool.curated_reocr_status(_ctx(db), None, "clinical_preview"))
    assert [d["document_id"] for d in newest["job"]["report"]["documents"]] == [DOC_A]
    older = json.loads(await tool.curated_reocr_status(_ctx(db), None, "clinical_preview",
                                                       row["id"]))  # fmt: skip
    assert older["job"]["id"] == row["id"] and older["source"] == "db"
    wrong_kind = json.loads(await tool.curated_reocr_status(_ctx(db), None, "lab_preview",
                                                            row["id"]))  # fmt: skip
    assert wrong_kind["result"] == "not_found" and "job" not in wrong_kind
    missing = json.loads(await tool.curated_reocr_status(_ctx(db), None, None, 999_999))
    assert missing["result"] == "not_found"
    bad = json.loads(await tool.curated_reocr_status(_ctx(db), None, None, 0))
    assert bad == {"error": "invalid_value", "param": "run_row_id"}


async def test_a_curated_run_row_is_never_read_by_id(db, monkeypatch):
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    row_id = await db.insert_curated_run(patient_id=PID, dry_run=True, trigger="manual")
    await db.finish_curated_run(row_id, patient_id=PID, status="ok", message="",
                                report={"documents": [{"name": "d.pdf"}]})  # fmt: skip
    out = json.loads(await tool.curated_reocr_status(_ctx(db), None, None, row_id))
    assert out["result"] == "not_found" and "job" not in out


async def test_a_running_or_cancelled_job_writes_nothing(db):
    for state in ("running", None):
        job = {"kind": "clinical_preview", "dry_run": True, "state": state, "report": {}}
        await tool._persist_dry_report(db, PID, job)
    # a write job's kind is never persisted as a dry report
    await tool._persist_dry_report(db, PID, {"kind": "clinical_extract", "dry_run": False,
                                             "state": "done", "report": {}})  # fmt: skip
    assert await _dry_rows(db) == []


async def test_a_stopped_job_is_partial_and_a_failed_one_failed(db):
    await tool._persist_dry_report(db, PID, {
        "kind": "lab_preview", "dry_run": True, "state": "done",
        "report": {"documents": [{"document_id": 1, "result": "skipped", "error": "stopping"}]},
    })  # fmt: skip
    await tool._persist_dry_report(db, PID, {"kind": "llm_shadow", "dry_run": True,
                                             "state": "failed", "error": "TimeoutError",
                                             "report": {"documents": []}})  # fmt: skip
    rows = await _dry_rows(db)
    assert [r["status"] for r in rows] == ["partial", "failed"]
    assert json.loads(rows[1]["report_json"])["error"] == "TimeoutError"


# ── CLI ──────────────────────────────────────────────────────────────────────


class _FakeClient:
    calls: list = []

    def __init__(self, transport, timeout=None):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call_tool(self, name, arguments, raise_on_error=False):
        _FakeClient.calls.append((name, dict(arguments)))
        return SimpleNamespace(content=[SimpleNamespace(text='{"state": "ok"}')], is_error=False)


async def test_cli_passes_the_run_row_id(monkeypatch):
    import fastmcp

    from oncofiles import ops

    _FakeClient.calls = []
    monkeypatch.setattr(fastmcp, "Client", _FakeClient)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-operator-token")
    monkeypatch.setenv("ONCOFILES_OPS_URL", "http://127.0.0.1:9/ops/mcp")
    code = await ops.run(
        ["--status", "clinical_preview", "--patient", "alma", "--run-row-id", "42"],
        out=io.StringIO(), err=io.StringIO(),
    )  # fmt: skip
    assert code == 0
    assert _FakeClient.calls == [("curated_reocr_status",
                                  {"patient_slug": "alma", "kind": "clinical_preview",
                                   "run_row_id": 42})]  # fmt: skip
    err = io.StringIO()
    assert await ops.run(["curated_reocr_status", "--run-row-id", "42"],
                         out=io.StringIO(), err=err) == 2  # fmt: skip
    assert "--status" in err.getvalue()
