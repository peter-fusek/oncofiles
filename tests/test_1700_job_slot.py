"""#1700: a start that does not finish gives the patient's job slot back.

Every start function takes the slot before its checks and the pre-store copy.
A call cancelled there used to leave the record ``running``, so the patient
stayed ``busy`` until a restart. Invented ids only; no model, no Drive.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from oncofiles import config, pre_store
from oncofiles.chat import scorecard as chs
from oncofiles.curated import llm
from oncofiles.tools import _helpers, exercise_extract
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID as PID

pytestmark = pytest.mark.usefixtures("admin_scope")

SRC = Path(tool.__file__).parent.parent
DOC = {"id": 9701, "category": "transcript", "filename": "x", "reasons": [], "unverified_facts": 0}


@pytest.fixture
def ctx(monkeypatch):
    db = MagicMock()
    db.curated_reocr_candidates = AsyncMock(return_value=[DOC])
    db.get_documents_by_ids = AsyncMock(return_value={DOC["id"]: DOC})
    db.insert_curated_run = AsyncMock(side_effect=asyncio.CancelledError)

    async def resolve(slug, ctx=None, **kw):
        return PID

    async def births(db, pid):
        return {"2027-01-02"}

    def copy(db, kind):
        raise asyncio.CancelledError

    for module in (tool, exercise_extract, _helpers):
        monkeypatch.setattr(module, "_resolve_patient_id", resolve)
        monkeypatch.setattr(module, "_get_db", lambda ctx: db)
    monkeypatch.setattr(tool, "_all_birth_dates", births)
    monkeypatch.setattr(llm, "configured", lambda: True)
    monkeypatch.setattr(config, "LLM_LAB_WRITE_ENABLED", True)
    monkeypatch.setattr(pre_store, "make_copy", copy)
    tool._reocr_jobs.pop(PID, None)
    yield SimpleNamespace(db=db)
    tool._reocr_jobs.pop(PID, None)


async def _chat(ctx, monkeypatch):
    async def questions(db, pid, name):
        return SimpleNamespace(questions=[object()], skipped=[], name="default")

    monkeypatch.setattr(tool, "_chat_question_set", questions)
    assert chs.SCORECARD_VERSION
    return await tool.curated_chat_scorecard(ctx, "x")


async def _shadow(ctx, monkeypatch):
    ctx.db.curated_reocr_candidates = AsyncMock(side_effect=asyncio.CancelledError)
    return await tool.curated_llm_extract_preview(ctx, [9701], "x")


async def _reocr(ctx, monkeypatch):
    return await tool._launch(ctx.db, PID, {"kind": "reocr"}, None, dry_run=False)


STARTS = {
    "launch": _reocr,
    "llm_shadow": _shadow,
    "clinical_extract": lambda c, m: tool.curated_clinical_extract(c, [9701], "x", dry_run=False),
    "clinical_retract": lambda c, m: tool.curated_clinical_retract(
        c, [9701], "x", dry_run=False, reason="test"
    ),
    "lab_extract": lambda c, m: tool.curated_lab_extract(c, [9701], "x", dry_run=False),
    "extraction_scorecard": lambda c, m: tool.curated_extraction_scorecard(c, [9701], "x"),
    "classify_scorecard": lambda c, m: tool.curated_classify_scorecard(c, [9701], "x"),
    "chat_scorecard": _chat,
    "exercise_extract": lambda c, m: exercise_extract.curated_exercise_extract(
        c, [9701], "x", dry_run=False
    ),
}


@pytest.mark.parametrize("previous", [None, {"state": "done", "kind": "reread"}])
@pytest.mark.parametrize("name", sorted(STARTS))
async def test_a_cancelled_start_gives_the_slot_back(ctx, monkeypatch, name, previous):
    if previous is not None:
        tool._reocr_jobs[PID] = previous
    with pytest.raises(asyncio.CancelledError):
        out = await STARTS[name](ctx, monkeypatch)
        pytest.fail(f"the start was not reached: {out}")
    assert tool._reocr_jobs.get(PID) is previous
    assert not tool._busy(PID)


async def test_a_refused_start_gives_the_slot_back(ctx, monkeypatch):
    async def none(db, pid):
        return set()

    monkeypatch.setattr(tool, "_all_birth_dates", none)
    out = json.loads(await tool.curated_lab_extract(ctx, [9701], "x", dry_run=False))
    assert out == {"error": "no_birth_date"} and PID not in tool._reocr_jobs


async def test_a_started_job_keeps_the_slot():
    job = {"state": "running", "kind": "reocr"}
    try:
        with tool._job_slot(PID, job):
            job["task"] = asyncio.create_task(asyncio.sleep(0))
        assert tool._reocr_jobs[PID] is job
        await job["task"]
    finally:
        tool._reocr_jobs.pop(PID, None)


def test_the_slot_of_another_job_is_left_alone():
    job, other = {"state": "running", "kind": "reocr"}, {"state": "running", "kind": "reread"}
    try:
        with tool._job_slot(PID, job):
            tool._reocr_jobs[PID] = other
        assert tool._reocr_jobs[PID] is other
    finally:
        tool._reocr_jobs.pop(PID, None)


def test_only_the_helper_takes_the_slot():
    """A new start function goes through ``_job_slot``. The two others take
    the slot with nothing that can fail before their job's own ``finally``."""
    found = set()
    for path in SRC.rglob("*.py"):
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                targets = node.targets if isinstance(node, ast.Assign) else []
                for t in targets:
                    if isinstance(t, ast.Subscript) and ast.unparse(t.value).endswith(
                        "_reocr_jobs"
                    ):
                        found.add(fn.name)
    assert found == {"_job_slot", "_auto_job", "video_audio_for"}
