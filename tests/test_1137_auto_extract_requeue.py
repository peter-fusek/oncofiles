"""Operator requeue of the automatic post-filing extraction (#1137 follow-up).

``auto_extract_requeue`` sends chosen curated documents back to the automatic
stage (e.g. after a vocabulary PR made a label mappable), or, as an explicit
per-call decision, backfills documents indexed before ``AUTO_EXTRACT_SINCE``.
Rows only change state; nothing is ever deleted.

Synthetic data only (the fixtures of ``test_1137_auto_extract``: invented
labels, values and dates in 2031); the local model is mocked.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1137_auto_extract import (
    BOB_UUID,
    DOC_BOB,
    DOC_LAB,
    DOC_OLD,
    DOC_REPORT,
    _all,
    _doc,
    _states,
)
from tests.test_1137_auto_extract import env as _env_fixture  # noqa: F401 (fixture "env")
from tests.test_1137_auto_extract import seeded as _seeded_fixture  # noqa: F401 ("seeded")

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
SLUG = "q1b"  # the primary test patient's slug
OLD_INDEXED = "2031-01-07T10:00:00Z"  # before SINCE (invented)
DOC_OLD_REPORT = DOC_LAB + 20
DOC_OLD_LAB2 = DOC_LAB + 21


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
async def seeded(_seeded_fixture):  # noqa: F811 (imported fixture)
    return _seeded_fixture


@pytest.fixture
def env(_env_fixture):  # noqa: F811 (imported fixture)
    return _env_fixture


@pytest.fixture
def admin():
    tok = _verified_caller_is_admin.set(True)
    yield
    _verified_caller_is_admin.reset(tok)


async def _call(db, **kw):
    kw.setdefault("patient_slug", SLUG)
    return json.loads(await tool.auto_extract_requeue(_Ctx(db), **kw))


async def test_dry_run_counts_and_changes_nothing(seeded, env, admin):
    await tool.auto_extract_pass(seeded)
    before = await _all(seeded, "auto_extract_state")
    out = await _call(seeded, document_ids=[DOC_LAB, DOC_REPORT])
    assert out["dry_run"] is True and out["result"] == "previewed"
    assert out["per_stage"]["lab"] == {"requeue": 2, "insert": 0,
                                       "document_ids": [DOC_LAB, DOC_REPORT]}  # fmt: skip
    assert out["per_stage"]["clinical"]["document_ids"] == [DOC_REPORT]
    assert out["counts"]["stage_rows"] == 3
    assert await _all(seeded, "auto_extract_state") == before
    assert await _all(seeded, "activity_log", "tool_name = 'auto_extract_requeue'") == []


async def test_real_run_requeues_and_the_next_pass_runs_it_again(seeded, env, admin):
    await tool.auto_extract_pass(seeded)
    assert (await _states(seeded))[(DOC_LAB, "lab")]["state"] == "done"
    refused = await _call(seeded, document_ids=[DOC_LAB], stages=["lab"], dry_run=False)
    assert (refused["error"], refused["param"]) == ("missing_field", "reason")
    too_long = await _call(seeded, document_ids=[DOC_LAB], dry_run=False, reason="x" * 201)
    assert too_long["error"] == "too_long"
    secret = "vocabulary PR made the label mappable"
    out = await _call(seeded, document_ids=[DOC_LAB], stages=["lab"], dry_run=False,
                      reason=secret)  # fmt: skip
    assert out["result"] == "requeued" and out["counts"]["requeued"] == 1
    row = (await _states(seeded))[(DOC_LAB, "lab")]
    assert (row["state"], row["result_code"], row["attempts"]) == ("failed", "requeued", 0)
    assert row["requeued_at"] and row["extractor_version"]  # the version is kept
    assert (await _states(seeded))[(DOC_REPORT, "lab")]["state"] == "done"  # untouched
    (audit,) = await _all(seeded, "activity_log", "tool_name = 'auto_extract_requeue'")
    assert json.loads(audit["input_summary"])["stages"] == ["lab"]
    assert json.loads(audit["output_summary"])["counts"]["requeued"] == 1
    dumped = json.dumps([audit, await _all(seeded, "auto_extract_state")], default=str)
    assert secret not in dumped and str(DOC_LAB) not in audit["output_summary"]
    # the loop picks it up through the existing state machine
    env["calls"].clear()
    await tool.auto_extract_pass(seeded)
    assert env["calls"] == ["lab"]
    row = (await _states(seeded))[(DOC_LAB, "lab")]
    assert (row["state"], row["attempts"]) == ("done", 1)


async def test_a_foreign_document_is_not_found_and_nothing_changes(seeded, env, admin):
    out = await _call(seeded, document_ids=[DOC_LAB, DOC_BOB], dry_run=False, reason="r")
    assert out["error"] == "not_found" and out["document_ids"] == [DOC_BOB]
    assert await _all(seeded, "auto_extract_state") == []
    unknown = await _call(seeded, document_ids=[999_999_001])
    assert unknown["error"] == "not_found"


async def test_without_ids_the_backfill_must_be_asked_for(seeded, env, admin):
    out = await _call(seeded)
    assert (out["error"], out["param"]) == ("missing_field", "document_ids")
    assert await _all(seeded, "auto_extract_state") == []


async def test_the_backfill_needs_since(seeded, env, admin, monkeypatch):
    monkeypatch.delenv("AUTO_EXTRACT_SINCE")
    out = await _call(seeded, include_before_since=True)
    assert out["error"].startswith("since_missing")


async def test_backfill_inserts_only_requested_stages_of_old_documents(seeded, env, admin):
    await _doc(seeded, DOC_OLD_REPORT, PRIMARY_TEST_UUID, "report", indexed=OLD_INDEXED)
    await tool.auto_extract_pass(seeded)  # old documents are never touched by a pass
    assert not {d for d, _ in await _states(seeded)} & {DOC_OLD, DOC_OLD_REPORT}
    dry = await _call(seeded, include_before_since=True, stages=["lab"])
    assert dry["mode"] == "backfill_before_since"
    assert dry["per_stage"]["lab"] == {"requeue": 0, "insert": 2,
                                       "document_ids": [DOC_OLD, DOC_OLD_REPORT]}  # fmt: skip
    out = await _call(seeded, include_before_since=True, stages=["lab"], dry_run=False,
                      reason="backfill")  # fmt: skip
    assert out["counts"]["inserted"] == 2 and out["remaining"] == 0
    states = await _states(seeded)
    assert states[(DOC_OLD, "lab")]["result_code"] == "requeued"
    assert (DOC_OLD_REPORT, "clinical") not in states
    env["calls"].clear()
    await tool.auto_extract_pass(seeded)
    states = await _states(seeded)
    assert states[(DOC_OLD, "lab")]["state"] == "done"
    assert states[(DOC_OLD_REPORT, "lab")]["state"] == "done"
    # the clinical stage of an old report was not requested: it never runs
    assert (DOC_OLD_REPORT, "clinical") not in states
    assert "clinical" not in env["calls"]
    # a second backfill finds nothing new (every old document has a row now)
    again = await _call(seeded, include_before_since=True)
    assert again["counts"]["stage_rows"] == 0


async def test_backfill_is_capped_with_remaining(seeded, env, admin, monkeypatch):
    await _doc(seeded, DOC_OLD_LAB2, PRIMARY_TEST_UUID, "labs", indexed=OLD_INDEXED)
    monkeypatch.setattr(tool, "REQUEUE_BACKFILL_MAX", 1)
    out = await _call(seeded, include_before_since=True, dry_run=False, reason="r")
    assert out["counts"]["inserted"] == 1 and out["remaining"] == 1
    out = await _call(seeded, include_before_since=True, dry_run=False, reason="r")
    assert out["counts"]["inserted"] == 1 and out["remaining"] == 0


async def test_explicit_ids_are_capped(seeded, env, admin):
    out = await _call(seeded, document_ids=list(range(1, 52)))
    assert (out["error"], out["max"]) == ("too_many", 50)


async def test_stage_not_applicable_and_bad_stage(seeded, env, admin):
    out = await _call(seeded, document_ids=[DOC_LAB], stages=["clinical"])
    assert out["not_applicable"] == [DOC_LAB] and out["counts"]["stage_rows"] == 0
    bad = await _call(seeded, document_ids=[DOC_LAB], stages=["vision"])
    assert (bad["error"], bad["param"]) == ("invalid_value", "stages")


async def test_busy_patient_refuses_the_real_run(seeded, env, admin):
    async with tool.patient_lock(PRIMARY_TEST_UUID):
        out = await _call(seeded, document_ids=[DOC_LAB], dry_run=False, reason="r")
    assert out["error"] == "busy" and out["busy_reason"] == "patient_lock_held"
    assert await _all(seeded, "auto_extract_state") == []


async def test_isolation_another_patient_by_slug(seeded, env, admin):
    out = await _call(seeded, patient_slug="bob-test", document_ids=[DOC_BOB], dry_run=False,
                      reason="r")  # fmt: skip
    assert out["counts"]["inserted"] == 1
    rows = await _all(seeded, "auto_extract_state")
    assert [(r["patient_id"], r["document_id"]) for r in rows] == [(BOB_UUID, DOC_BOB)]


async def test_admin_only_and_slug_required(seeded, env):
    tok = _verified_caller_is_admin.set(False)
    try:
        out = await _call(seeded, document_ids=[DOC_LAB])
    finally:
        _verified_caller_is_admin.reset(tok)
    assert out["error"] == "forbidden"
    tok = _verified_caller_is_admin.set(True)
    try:
        out = await _call(seeded, patient_slug="", document_ids=[DOC_LAB])
    finally:
        _verified_caller_is_admin.reset(tok)
    assert out == {"error": "patient_slug_required"}


def test_operator_surface_only():
    assert "auto_extract_requeue" in OPERATOR_TOOLS
    assert "auto_extract_requeue" not in USER_TOOLS


def test_the_state_helpers_never_delete():
    text = (SRC / "database" / "_auto_extract.py").read_text(encoding="utf-8")
    assert not re.search(r"DELETE\s+FROM", text, re.IGNORECASE)
