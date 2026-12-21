"""Operator backfill of assistant rows written before #1387 (#1554).

Targets ``clinical_records`` rows with ``verification = 'machine' AND
extracted_by IS NULL AND source_document_id IS NULL`` of ONE patient. Dry
run: counts only. Real run: one batch (at most 500), ``unverified`` with the
reason ``assistant_entered_before_1387`` plus one audit row each, ``remaining``;
refused while the patient's curated work runs; one activity_log row.

Synthetic data only: invented values and dates (2027+).
"""

from __future__ import annotations

import json

import pytest

from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS
from oncofiles.tools import assistant_rows as tool
from oncofiles.tools import curated as curated_tool
from tests.helpers import PRIMARY_TEST_UUID

SLUG = "q1b"  # the primary test patient's slug
OTHER_UUID = "00000000-0000-4000-8000-000000000077"
REASON = "assistant_entered_before_1387"
SAMPLED = "2027-04-03"
N_OLD = 5


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
def admin():
    tok = _verified_caller_is_admin.set(True)
    yield
    _verified_caller_is_admin.reset(tok)


async def _insert(db, pid, *, verification="machine", extracted_by=None, doc=None, meta=None):
    cur = await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, param, value_num, source, "
        "occurred_at, verification, extracted_by, source_document_id, metadata_json) "
        "VALUES (?, 'lab', 'HGB', 131.0, 'manual', ?, ?, ?, ?, ?)",
        (pid, SAMPLED, verification, extracted_by, doc,
         json.dumps(meta) if meta is not None else None),
    )  # fmt: skip
    return cur.lastrowid


@pytest.fixture
async def seeded(db):
    await db.db.execute(
        "INSERT OR IGNORE INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_UUID, "other-test", "Other Test"),
    )
    old = [await _insert(db, PRIMARY_TEST_UUID) for _ in range(N_OLD - 1)]
    old.append(await _insert(db, PRIMARY_TEST_UUID, meta={"unverified_reasons": ["x_kept"]}))
    keep = {
        "assistant": await _insert(
            db, PRIMARY_TEST_UUID, verification="unverified", extracted_by="assistant:claude"
        ),  # fmt: skip
        "rule": await _insert(db, PRIMARY_TEST_UUID, extracted_by="rule:okb"),
        "verified": await _insert(db, PRIMARY_TEST_UUID, verification="verified"),
        "other_patient": await _insert(db, OTHER_UUID),
    }
    await db.db.commit()
    return {"db": db, "old": old, "keep": keep}


async def _row(db, rid):
    async with db.db.execute(
        "SELECT verification, metadata_json, value_num FROM clinical_records WHERE id = ?",
        (rid,),
    ) as cur:
        return dict(await cur.fetchone())


async def _audits(db, rid):
    async with db.db.execute(
        "SELECT before_json, after_json, reason FROM clinical_record_audit WHERE record_id = ?",
        (rid,),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _activity(db):
    async with db.db.execute(
        "SELECT input_summary, output_summary FROM activity_log WHERE tool_name = ?",
        (tool.TOOL_NAME,),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _call(db, **kw):
    kw.setdefault("patient_slug", SLUG)
    return json.loads(await tool.assistant_rows_backfill(_Ctx(db), **kw))


def test_classified_as_an_operator_tool():
    assert tool.TOOL_NAME in OPERATOR_TOOLS and tool.TOOL_NAME not in USER_TOOLS


async def test_refused_without_admin_or_slug(seeded):
    db = seeded["db"]
    assert (await _call(db))["error"] == "forbidden"
    tok = _verified_caller_is_admin.set(True)
    try:
        assert (await _call(db, patient_slug=""))["error"] == "patient_slug_required"
    finally:
        _verified_caller_is_admin.reset(tok)


async def test_dry_run_counts_and_changes_nothing(seeded, admin):
    db = seeded["db"]
    out = await _call(db, batch_size=2)
    assert out["dry_run"] is True and out["result"] == "previewed"
    assert (out["matching"], out["would_change"], out["remaining"]) == (N_OLD, 2, N_OLD)
    for rid in seeded["old"]:
        assert (await _row(db, rid))["verification"] == "machine"
        assert await _audits(db, rid) == []
    assert await _activity(db) == []


async def test_real_run_is_chunked_and_leaves_other_rows(seeded, admin):
    db = seeded["db"]
    first = await _call(db, dry_run=False, batch_size=3)
    assert (first["changed"], first["remaining"], first["result"]) == (3, N_OLD - 3, "unverified")
    second = await _call(db, dry_run=False, batch_size=900)  # clamped to the batch maximum
    assert second["batch_size"] == tool.BATCH_MAX
    assert (second["changed"], second["remaining"]) == (N_OLD - 3, 0)
    third = await _call(db, dry_run=False)
    assert (third["changed"], third["remaining"]) == (0, 0)
    for rid in seeded["old"]:
        row = await _row(db, rid)
        assert row["verification"] == "unverified" and row["value_num"] == 131.0
        reasons = json.loads(row["metadata_json"])["unverified_reasons"]
        assert REASON in reasons
        (audit,) = await _audits(db, rid)
        assert audit["reason"] == REASON
        assert json.loads(audit["after_json"]) == {"verification": "unverified"}
    assert (
        "x_kept"
        in json.loads((await _row(db, seeded["old"][-1]))["metadata_json"])["unverified_reasons"]
    )
    k = seeded["keep"]
    assert (await _row(db, k["assistant"]))["verification"] == "unverified"
    assert (await _row(db, k["rule"]))["verification"] == "machine"
    assert (await _row(db, k["verified"]))["verification"] == "verified"
    assert (await _row(db, k["other_patient"]))["verification"] == "machine"
    for rid in k.values():
        assert await _audits(db, rid) == []
    logs = await _activity(db)
    assert len(logs) == 3
    assert json.loads(logs[0]["output_summary"]) == {
        "changed": 3,
        "remaining": N_OLD - 3,
        "result": "unverified",
    }


async def test_refused_while_curated_work_runs(seeded, admin, monkeypatch):
    db = seeded["db"]
    monkeypatch.setattr(curated_tool, "_runs", {PRIMARY_TEST_UUID: {"state": "running"}})
    out = await _call(db, dry_run=False)
    assert out["error"] == "busy" and out["busy_reason"] == "run_in_progress"
    assert (await _row(db, seeded["old"][0]))["verification"] == "machine"
    assert await _activity(db) == []


async def test_invalid_batch_size(seeded, admin):
    db = seeded["db"]
    for bad in (0, -1, "x"):
        out = await _call(db, batch_size=bad)
        assert (out["error"], out["param"]) == ("invalid_value", "batch_size")
