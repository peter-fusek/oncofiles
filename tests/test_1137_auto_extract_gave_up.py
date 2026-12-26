# ruff: noqa: F811 - the fixtures `seeded` / `env` are imported from the #1137 tests
"""Automatic post-filing extraction (#1137): when it gives up, and model outages.

- A model outage (unreachable, timeout, lane busy, HTTP 5xx) is not an attempt:
  the stage row keeps its attempts, gets ``model_unavailable`` and the backoff,
  and the pass stops. A real answer error still counts.
- Documents whose stage gave up are counted on the readiness summary.
- ``/api/doc-detail`` says ``values_state``; the dashboard shows one line for
  ``gave_up`` (the document stays "Ready").

Synthetic data only (invented values, dates 2031+); the local model is mocked.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import auto_extract_loop as ax
from oncofiles import demo_dashboard, server
from oncofiles.curated import llm
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1137_auto_extract import (  # noqa: F401 - fixtures
    BOB_UUID,
    DOC_BOB,
    DOC_LAB,
    DOC_REPORT,
    _states,
    env,
    seeded,
)

SRC = Path(server.__file__).parent
FMT = "%Y-%m-%dT%H:%M:%SZ"
SK_LINE = (
    "Hodnoty z tohto dokumentu sa nepodarilo prečítať automaticky. "
    "Dokument je uložený a dá sa otvoriť."
)
EN_LINE = (
    "Values from this document could not be read automatically. "
    "The document is stored and can be opened."
)


def _raising(env, exc):
    def chat(system, user, info=None, **kw):
        env["calls"].append("down")
        raise exc

    return chat


# ── which failures are an outage ─────────────────────────────────────────


@pytest.mark.parametrize(
    "exc, outage",
    [
        (llm.LocalLLMTransportError("local LLM unreachable: ConnectError"), True),
        (llm.LocalLLMTransportError("local LLM unreachable: ReadTimeout"), True),
        (llm.LocalLLMLaneBusyError("local LLM lane busy: no slot (Timeout)"), True),
        (llm.LocalLLMTransportError("local LLM HTTP 503"), True),
        (llm.LocalLLMTransportError("local LLM HTTP 429"), True),
        (llm.LocalLLMTransportError("local LLM returned an unexpected payload"), True),
        (llm.LocalLLMTransportError("local LLM HTTP 404"), False),
        (llm.LocalLLMAnswerError("local LLM answer truncated: finish_reason=length"), False),
        (xcall.AnswerError("json_decode", "not JSON"), False),
        (llm.LocalLLMError("model down"), False),
        (ValueError("bad"), False),
    ],
)
def test_model_unavailable_is_decided_by_the_exception(exc, outage):
    assert xcall.model_unavailable(exc) is outage


# ── an outage is not an attempt ───────────────────────────────────────────


@pytest.mark.parametrize(
    "exc",
    [
        llm.LocalLLMTransportError("local LLM unreachable: ConnectError"),
        llm.LocalLLMLaneBusyError("local LLM lane busy: no slot (Timeout)"),
        llm.LocalLLMTransportError("local LLM HTTP 502"),
    ],
)
async def test_an_outage_keeps_the_attempts_and_schedules_a_retry(seeded, env, monkeypatch, exc):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    monkeypatch.setattr(llm, "chat", _raising(env, exc))
    counts = await tool.auto_extract_pass(seeded)
    row = (await _states(seeded))[(DOC_BOB, "lab")]
    assert row["state"] == "failed" and row["result_code"] == "model_unavailable"
    assert row["attempts"] == 0
    assert row["next_attempt_at"] > datetime.now(UTC).strftime(FMT)  # backoff, no spin
    assert counts["model_unavailable"] == 1 and counts["stopped_model_unavailable"] == 1
    assert counts["lab_failed"] == 0
    summary = ax.summarize(counts)
    assert summary["model_unavailable"] == 1 and summary["failed"] == 0
    env["calls"].clear()
    await tool.auto_extract_pass(seeded)  # not due yet: no model call
    assert env["calls"] == []


async def test_a_long_outage_never_reaches_the_limit(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    monkeypatch.setattr(llm, "chat", _raising(env, llm.LocalLLMTransportError("HTTP 503")))
    for _ in range(ax.MAX_ATTEMPTS + 2):
        await tool.auto_extract_pass(seeded)
        await seeded.db.execute(  # make it due again, as if the backoff passed
            "UPDATE auto_extract_state SET next_attempt_at = ?",
            ((datetime.now(UTC) - timedelta(minutes=1)).strftime(FMT),),
        )
        await seeded.db.commit()
    row = (await _states(seeded))[(DOC_BOB, "lab")]
    assert row["attempts"] == 0 and row["result_code"] == "model_unavailable"
    states = await seeded.auto_extract_states(patient_id=BOB_UUID, document_id=DOC_BOB)
    assert ax.values_state(states) == "pending"


async def test_the_pass_stops_at_the_first_outage(seeded, env, monkeypatch):
    """Only the first job (one patient, the lab stage) is touched; the clinical
    stage and the other patient wait for the next pass."""
    monkeypatch.setattr(llm, "chat", _raising(env, llm.LocalLLMTransportError("HTTP 500")))
    counts = await tool.auto_extract_pass(seeded)
    rows = await _states(seeded)
    assert rows and {stage for (_, stage) in rows} == {"lab"}
    docs = {doc for (doc, _) in rows}
    assert docs <= {DOC_BOB} or DOC_BOB not in docs  # one patient only
    assert all(r["attempts"] == 0 for r in rows.values() if r["state"] == "failed")
    assert counts["stopped_model_unavailable"] == 1


async def test_a_real_answer_error_still_counts(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")

    def nonsense(system, user, info=None, **kw):
        if info is not None:
            info["finish_reason"] = "stop"
        return "this is not JSON"

    monkeypatch.setattr(llm, "chat", nonsense)
    counts = await tool.auto_extract_pass(seeded)
    row = (await _states(seeded))[(DOC_BOB, "lab")]
    assert row["state"] == "failed" and row["result_code"] == "page_not_assessed"
    assert row["attempts"] == 1
    assert counts["lab_failed"] == 1 and counts["model_unavailable"] == 0


async def test_a_client_http_error_still_counts(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    monkeypatch.setattr(llm, "chat", _raising(env, llm.LocalLLMTransportError("HTTP 404")))
    await tool.auto_extract_pass(seeded)
    row = (await _states(seeded))[(DOC_BOB, "lab")]
    assert row["result_code"] == "page_not_assessed" and row["attempts"] == 1


def test_outage_needs_every_failed_call_to_be_one():
    both = {"page_diagnostics": {
        "1": {"error_kind": "timeout", "model_unavailable": True},
        "2": {"error_kind": "json_decode"},
    }}  # fmt: skip
    assert tool._auto_outage(both) is False
    only = {"page_diagnostics": {"1": {"error_kind": "timeout", "model_unavailable": True},
                                 "2": {"split": False}}}  # fmt: skip
    assert tool._auto_outage(only) is True
    assert tool._auto_outage({"page_diagnostics": {}}) is False
    assert tool._auto_outage({}) is False


# ── gave up: counted for the operator ─────────────────────────────────────


async def _give_up(db, pid, doc, stage="lab"):
    await db.db.execute(
        "INSERT INTO auto_extract_state (patient_id, document_id, stage, state, result_code, "
        "attempts) VALUES (?, ?, ?, 'failed', 'page_not_assessed', ?)",
        (pid, doc, stage, ax.MAX_ATTEMPTS),
    )
    await db.db.commit()


async def test_documents_that_gave_up_are_on_the_readiness_summary(seeded, env, monkeypatch):
    await _give_up(seeded, BOB_UUID, DOC_BOB)
    await _give_up(seeded, PRIMARY_TEST_UUID, DOC_REPORT, "clinical")
    # a row still under the limit and a deleted document never count
    await seeded.db.execute(
        "INSERT INTO auto_extract_state (patient_id, document_id, stage, state, result_code, "
        "attempts) VALUES (?, ?, 'lab', 'failed', 'page_not_assessed', 2)",
        (PRIMARY_TEST_UUID, DOC_LAB),
    )
    await seeded.db.commit()
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "nobody-listed")  # no candidates at all
    await ax.AUTO.run_once(lambda: ax.auto_extract_iteration(seeded))
    summary = ax.AUTO.status()["last_summary"]
    assert summary["gave_up"] == 2
    assert summary["gave_up_lab"] == 1 and summary["gave_up_clinical"] == 1
    await seeded.db.execute(
        "UPDATE documents SET deleted_at = ? WHERE id = ?",
        (datetime.now(UTC).strftime(FMT), DOC_BOB),
    )
    await seeded.db.commit()
    assert await seeded.auto_extract_gave_up_counts(max_attempts=ax.MAX_ATTEMPTS) == {
        "lab": 0,
        "clinical": 1,
    }


# ── values_state ──────────────────────────────────────────────────────────


def test_values_state_from_the_stage_rows():
    f = ax.MAX_ATTEMPTS
    assert ax.values_state({}) == "none"
    assert ax.values_state(None) == "none"
    assert ax.values_state({"lab": {"state": "done", "attempts": 1}}) == "done"
    assert ax.values_state({"lab": {"state": "skipped", "attempts": 1}}) == "skipped"
    assert ax.values_state({"lab": {"state": "done"}, "clinical": {"state": "skipped"}}) == "done"
    assert ax.values_state({"lab": {"state": "failed", "attempts": 1}}) == "pending"
    assert ax.values_state({"lab": {"state": "failed", "attempts": 0}}) == "pending"
    assert (
        ax.values_state({"lab": {"state": "done"}, "clinical": {"state": "failed", "attempts": f}})
        == "gave_up"
    )
    assert set(ax.VALUES_STATES) == {"none", "pending", "done", "skipped", "gave_up"}


CARER = "carer-gaveup@example.test"


def _request(db, doc_id) -> MagicMock:
    request = MagicMock()
    request.query_params = {"patient_id": PRIMARY_TEST_UUID}
    request.path_params = {"doc_id": str(doc_id)}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value={})
    return request


@contextmanager
def _carer():
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=CARER),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=False),
    ):
        yield


@pytest.mark.parametrize(
    "rows, expected",
    [
        ([], "none"),
        ([("lab", "done", 1)], "done"),
        ([("lab", "skipped", 1)], "skipped"),
        ([("lab", "failed", 2)], "pending"),
        ([("lab", "done", 1), ("clinical", "failed", ax.MAX_ATTEMPTS)], "gave_up"),
    ],
)
async def test_doc_detail_says_the_values_state(seeded, monkeypatch, rows, expected):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1137")
    await seeded.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (CARER, PRIMARY_TEST_UUID)
    )
    for stage, state, attempts in rows:
        await seeded.db.execute(
            "INSERT INTO auto_extract_state (patient_id, document_id, stage, state, "
            "result_code, attempts) VALUES (?, ?, ?, ?, 'x', ?)",
            (PRIMARY_TEST_UUID, DOC_REPORT, stage, state, attempts),
        )
    await seeded.db.commit()
    with _carer():
        resp = await server.api_doc_detail(_request(seeded, DOC_REPORT))
    assert resp.status_code == 200
    assert json.loads(resp.body)["values_state"] == expected


def test_the_demo_detail_carries_a_values_state():
    data = demo_dashboard.build([], "0.0.0-test")
    assert data["details"]
    assert all(d["values_state"] == "done" for d in data["details"].values())


# ── the dashboard line ────────────────────────────────────────────────────


def _note_block() -> str:
    js = (SRC / "dashboard.js").read_text()
    start = js.index("function buildValuesNote")
    return js[start : js.index("function buildExerciseBackLinks", start)]


def test_the_detail_panel_adds_the_note_after_the_steps():
    js = (SRC / "dashboard.js").read_text()
    block = _note_block()
    assert "innerHTML" not in block and "onclick" not in block
    assert SK_LINE in block and EN_LINE in block
    # #1645 U-068: the status line (or the open steps) comes first
    steps = js.index("panel.appendChild(ready ? buildReadyLine() : buildStepList(doc, data));")
    assert js.index("buildValuesNote(data)", steps) < js.index("buildConfirmReview(doc)", steps)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_note_renders_only_for_gave_up():
    script = (
        "var dashLang = 'sk';"
        "function setI18n(el, sk, en) { el.sk = sk; el.en = en;"
        "  el.textContent = dashLang === 'sk' ? sk : en; return el; }"
        "var document = { createElement: function (tag) { return { tag: tag }; } };"
        + _note_block()
        + "var out = [];"
        "['gave_up', 'done', 'pending', 'skipped', 'none', undefined].forEach(function (s) {"
        "  var p = buildValuesNote({values_state: s});"
        "  out.push(p ? [p.tag, p.className, p.sk, p.en, p.textContent] : null); });"
        "out.push(buildValuesNote(null));"
        "console.log(JSON.stringify(out));"
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out[0] == ["p", "doc-values-note", SK_LINE, EN_LINE, SK_LINE]
    assert out[1:] == [None] * 6
