"""#1311: the job status accepts every job kind, the automatic ones included.

``python -m oncofiles.ops --status auto_lab`` answered ``kind_mismatch``: the
job registry keeps ONE record per patient and the automatic stage (#1137) runs
the clinical job right after the lab job, so the ``auto_lab`` record was gone
before anyone asked. Now a finished record a newer job replaced is kept per
kind, the restore / confirm slots and ``curated_run`` answer too, and
``STATUS_KINDS`` is the one list of kinds (locked against every kind the
module writes into a job record). Synthetic data only.
"""

from __future__ import annotations

import ast
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from oncofiles import auto_extract_loop
from oncofiles.tools import curated as tool
from tests.helpers import PATIENT_A_UUID

PID = PATIENT_A_UUID
SOURCE = Path(tool.__file__)


@pytest.fixture(autouse=True)
def _no_targets(monkeypatch):
    async def no_targets(db, pid, document_ids, **kwargs):
        return []

    monkeypatch.setattr(tool, "_reocr_targets", no_targets)


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


async def _status(db, kind):
    return json.loads(await tool.curated_reocr_status(_ctx(db), None, kind))


# ── the one list of kinds ────────────────────────────────────────────────


def _record_kinds() -> tuple[set[str], list[str]]:
    """Kinds of every job record literal in the module (a dict with "state"
    and "kind"): literal / module-constant values, and f-string patterns."""
    literal, patterns = set(), []
    for node in ast.walk(ast.parse(SOURCE.read_text())):
        if not isinstance(node, ast.Dict):
            continue
        keys = {k.value: v for k, v in zip(node.keys, node.values, strict=True)
                if isinstance(k, ast.Constant)}  # fmt: skip
        if "state" not in keys or "kind" not in keys:
            continue
        value = keys["kind"]
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            literal.add(value.value)
        elif isinstance(value, ast.Name) and isinstance(getattr(tool, value.id, None), str):
            literal.add(getattr(tool, value.id))
        elif isinstance(value, ast.IfExp):
            for branch in (value.body, value.orelse):
                if isinstance(branch, ast.Constant):
                    literal.add(branch.value)
        elif isinstance(value, ast.JoinedStr):
            patterns.append(
                "".join(
                    re.escape(p.value) if isinstance(p, ast.Constant) else "[a-z]+"
                    for p in value.values
                )
            )
    return literal, patterns


def test_every_kind_the_module_writes_is_a_status_kind():
    literal, patterns = _record_kinds()
    assert {"reocr", "auto_lab"} - literal == {"auto_lab"}  # the scan sees records
    literal.discard("unknown")  # the label of a record without a kind, never a job kind
    assert literal <= tool.STATUS_KINDS, sorted(literal - tool.STATUS_KINDS)
    assert len(patterns) >= 2  # the retract and the automatic kinds
    for pattern in patterns:
        matched = {k for k in tool.STATUS_KINDS if re.fullmatch(pattern, k)}
        assert matched, pattern


def test_built_kinds_follow_their_sources():
    assert tuple(tool.AUTO_STAGES) == tuple(auto_extract_loop.STAGES)
    text = SOURCE.read_text()
    families = set(re.findall(r'_retract\(\s*ctx, document_ids, patient_slug, dry_run, reason, '
                              r'family="([a-z]+)"', text))  # fmt: skip
    assert families == set(tool.RETRACT_FAMILIES)
    assert {f"auto_{s}" for s in auto_extract_loop.STAGES} <= tool.REOCR_JOB_KINDS


def test_the_kind_sets_are_consistent():
    assert tool._NO_WRITE_KINDS <= tool.REOCR_JOB_KINDS
    assert {tool.COMPARE_KIND, tool.VIDEO_AUDIO_KIND} <= tool.REOCR_JOB_KINDS
    assert not tool.REOCR_JOB_KINDS & tool.RESTORING_KINDS
    assert tool.CURATED_RUN_KIND not in tool.REOCR_JOB_KINDS | tool.RESTORING_KINDS
    for kind in tool.STATUS_KINDS:
        assert tool._STATUS_KIND_RE.match(kind), kind


def test_the_ops_page_lists_every_kind():
    page = (Path(__file__).parent.parent / "docs" / "ops" / "status_kinds.md").read_text()
    listed = set(re.findall(r"^\| `([a-z_]+)` \|", page, re.M))
    assert listed == tool.STATUS_KINDS


# ── the status tool ──────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", sorted(tool.STATUS_KINDS))
async def test_every_status_kind_is_accepted(db, kind):
    out = await _status(db, kind)
    assert "error" not in out and out["kind"] == kind


async def test_an_unknown_kind_is_refused_with_the_list(db):
    out = await _status(db, "no_such_job")
    assert out["error"] == "invalid_value" and "auto_lab" in out["kinds"]


async def test_auto_lab_answers_after_the_clinical_job_replaced_it(db):
    tool._reocr_jobs[PID] = {"state": "running", "kind": "auto_lab", "task": None,
                             "started_at": "2027-05-01T02:00:00Z"}  # fmt: skip
    tool._reocr_jobs[PID]["state"] = "done"
    tool._reocr_jobs[PID]["report"] = {"totals": {"stored": 3}}
    tool._reocr_jobs[PID] = {"state": "running", "kind": "auto_clinical", "task": None,
                             "started_at": "2027-05-01T02:05:00Z"}  # fmt: skip

    lab = await _status(db, "auto_lab")
    assert lab["state"] == "done" and lab["kind"] == "auto_lab"
    assert lab["report"] == {"totals": {"stored": 3}} and "task" not in lab
    assert lab["superseded_by"] == {
        "kind": "auto_clinical", "state": "running", "started_at": "2027-05-01T02:05:00Z",
    }  # fmt: skip
    clinical = await _status(db, "auto_clinical")
    assert clinical == {"state": "running", "kind": "auto_clinical",
                        "started_at": "2027-05-01T02:05:00Z"}  # fmt: skip


async def test_a_rolled_back_start_is_not_kept(db):
    tool._reocr_jobs[PID] = {"state": "running", "kind": "lab_extract"}  # never started
    tool._reocr_jobs[PID] = {"state": "done", "kind": "auto_lab"}  # rollback-like replace
    out = await _status(db, "lab_extract")
    assert out.get("result") == "kind_mismatch" and out["state"] == "none"


async def test_restore_slots_answer_from_their_registry(db):
    assert (await _status(db, "restore")) == {"state": "none", "kind": "restore"}
    tool._restoring[PID] = {"kind": "restore", "state": "done", "task": None}
    assert (await _status(db, "restore")) == {"kind": "restore", "state": "done"}
    tool._restoring[PID] = {"kind": "confirm_review", "state": "done"}
    out = await _status(db, "restore")
    assert out["state"] == "done" and out["superseded_by"]["kind"] == "confirm_review"
    out = await _status(db, "promote")
    assert out["result"] == "kind_mismatch" and out["found"]["kind"] == "confirm_review"


async def test_curated_run_answers_in_codes(db):
    out = await _status(db, "curated_run")
    assert out == {"state": "none", "kind": "curated_run", "report_tool": "curated_folder_status"}
    tool._runs[PID] = {"state": "running", "started": 1_800_000_000.0, "dry_run": True,
                       "trigger": "auto", "report": {"documents": ["x"]}}  # fmt: skip
    out = await _status(db, "curated_run")
    assert out["state"] == "running" and out["trigger"] == "auto" and "report" not in out


def test_forget_patient_drops_the_kept_jobs():
    tool._reocr_jobs[PID] = {"state": "done", "kind": "auto_lab"}
    tool._reocr_jobs[PID] = {"state": "done", "kind": "auto_clinical"}
    assert tool._job_history[PID]["auto_lab"]["kind"] == "auto_lab"
    tool.forget_patient(PID)
    assert PID not in tool._job_history and PID not in tool._reocr_jobs


# ── the CLI ──────────────────────────────────────────────────────────────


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
        text = json.dumps({"state": "done", "kind": arguments.get("kind")})
        return SimpleNamespace(content=[SimpleNamespace(text=text)], is_error=False)


async def test_cli_passes_every_job_kind(monkeypatch):
    import fastmcp

    from oncofiles import ops

    monkeypatch.setattr(fastmcp, "Client", _FakeClient)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "synthetic-operator-token")
    monkeypatch.setenv("ONCOFILES_OPS_URL", "http://127.0.0.1:9/ops/mcp")
    for kind in sorted(tool.STATUS_KINDS):
        _FakeClient.calls = []
        err = io.StringIO()
        code = await ops.run(["--status", kind, "--patient", "alma"], out=io.StringIO(), err=err)
        assert code == 0 and err.getvalue() == "", kind
        if kind == tool.CURATED_RUN_KIND:
            assert _FakeClient.calls == [("curated_folder_status", {"patient_slug": "alma"})]
        else:
            assert _FakeClient.calls == [
                ("curated_reocr_status", {"patient_slug": "alma", "kind": kind})
            ]
