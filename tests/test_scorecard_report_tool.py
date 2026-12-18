"""Operator tool ``curated_scorecard_report`` (#773): read stored scorecard
rows of one patient by exact label, or list the newest ones. Synthetic rows
only (counts and codes, invented labels)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS
from oncofiles.tools import curated as tool
from tests.helpers import PATIENT_A_UUID, TEST_PATIENT_UUID


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


async def _slug(db, pid):
    async with db.db.execute("SELECT slug FROM patients WHERE patient_id = ?", (pid,)) as cur:
        return (await cur.fetchone())[0]


async def _row(db, pid, *, status="ok", report=None, trigger="scorecard"):
    rid = await db.insert_curated_run(patient_id=pid, dry_run=True, trigger=trigger)
    if report is not None:
        await db.finish_curated_run(rid, patient_id=pid, status=status, message="", report=report)
    elif status != "running":
        await db.db.execute(
            "UPDATE curated_runs SET status = ? WHERE id = ? AND patient_id = ?",
            (status, rid, pid),
        )
        await db.db.commit()
    return rid


@pytest.fixture
async def rows(db):
    a, b = PATIENT_A_UUID, TEST_PATIENT_UUID
    await db.db.execute(
        "INSERT OR IGNORE INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (b, "bob-vzor", "Bob Vzor"),
    )
    await db.db.commit()
    ids = {
        "ext": await _row(
            db,
            a,
            report={
                "label": "before-x",
                "scorecard": 3,
                "totals": {"lab": {"agree": 4}, "gate": {"overall": "pass"}},
            },
        ),  # fmt: skip
        "cls": await _row(
            db,
            a,
            report={
                "label": "before-x",
                "kind": "classification",
                "totals": {"review": {"share": 10.0}},
            },
        ),  # fmt: skip
        "chat": await _row(
            db,
            a,
            report={
                "label": "chat-1",
                "kind": "chat",
                "totals": {"questions": {"turns": 13}},
                "gate": {"overall": "fail"},
            },
        ),  # fmt: skip
        "cut": await _row(db, a, status="interrupted"),
        "other_trigger": await _row(db, a, trigger="reocr", report={"label": "before-x"}),
        "foreign": await _row(db, b, report={"label": "before-x", "kind": "chat"}),
    }
    return ids


async def _call(db, slug, **kw):
    return json.loads(await tool.curated_scorecard_report(_ctx(db), slug, **kw))


async def test_label_hit_returns_every_matching_row_newest_first(db, admin_scope, rows):
    out = await _call(db, await _slug(db, PATIENT_A_UUID), label="before-x")
    assert [r["id"] for r in out["rows"]] == [rows["cls"], rows["ext"]]
    cls, ext = out["rows"]
    assert set(cls) == {"id", "status", "started_at", "finished_at", "kind", "label", "report"}
    assert cls["kind"] == "classification" and ext["kind"] == "extraction"
    assert ext["status"] == "ok" and ext["finished_at"]
    assert ext["report"]["totals"]["gate"] == {"overall": "pass"}
    assert "result" not in out


async def test_label_is_matched_exactly_and_kind_filters(db, admin_scope, rows):
    slug = await _slug(db, PATIENT_A_UUID)
    out = await _call(db, slug, label="before")
    assert out["rows"] == [] and out["result"] == "not_found"
    out = await _call(db, slug, label="before-x", kind="extraction")
    assert [r["id"] for r in out["rows"]] == [rows["ext"]]


async def test_label_miss(db, admin_scope, rows):
    out = await _call(db, await _slug(db, PATIENT_A_UUID), label="never-stored")
    assert out == {"label": "never-stored", "rows": [], "result": "not_found"}


async def test_listing_includes_cut_rows_and_filters_by_kind(db, admin_scope, rows):
    slug = await _slug(db, PATIENT_A_UUID)
    out = await _call(db, slug)
    assert [r["id"] for r in out["rows"]] == [rows["cut"], rows["chat"], rows["cls"], rows["ext"]]
    cut, chat, _cls, ext = out["rows"]
    assert cut["status"] == "interrupted" and cut["kind"] is None and cut["label"] is None
    assert chat["gate"] == {"overall": "fail"} and chat["totals_keys"] == ["questions"]
    assert ext["gate"] == {"overall": "pass"} and ext["totals_keys"] == ["gate", "lab"]
    assert "report" not in ext
    assert [r["id"] for r in (await _call(db, slug, kind="chat"))["rows"]] == [rows["chat"]]
    # rows without a kind count as extraction (like get_last_scorecard)
    ext_ids = [r["id"] for r in (await _call(db, slug, kind="extraction"))["rows"]]
    assert rows["ext"] in ext_ids and rows["cls"] not in ext_ids
    assert len((await _call(db, slug, limit=2))["rows"]) == 2


async def test_foreign_patient_rows_never_returned(db, admin_scope, rows):
    listed = await db.list_scorecards(patient_id=PATIENT_A_UUID, label="before-x", limit=50)
    assert rows["foreign"] not in [r["id"] for r in listed]
    out = await _call(db, await _slug(db, TEST_PATIENT_UUID))
    assert [r["id"] for r in out["rows"]] == [rows["foreign"]]
    assert all(r["patient_id"] == PATIENT_A_UUID
               for r in await db.list_scorecards(patient_id=PATIENT_A_UUID, limit=50))  # fmt: skip


async def test_non_admin_is_refused_before_anything(db, rows):
    out = await _call(db, await _slug(db, PATIENT_A_UUID), label="before-x")
    assert "requires admin scope" in out["error"]


async def test_refusals(db, admin_scope, rows):
    slug = await _slug(db, PATIENT_A_UUID)
    assert "patient_slug" in (await _call(db, ""))["error"]
    for kw in ({"kind": "lab"}, {"limit": 0}, {"limit": 51}, {"limit": True},
               {"label": "bad label"}):  # fmt: skip
        assert "error" in await _call(db, slug, **kw), kw


def test_tool_is_operator_only():
    assert "curated_scorecard_report" in OPERATOR_TOOLS
    assert "curated_scorecard_report" not in USER_TOOLS


async def test_registered_read_only():
    from oncofiles.server import mcp

    tools = {t.name: t for t in await mcp.list_tools()}
    ann = tools["curated_scorecard_report"].annotations
    assert ann.read_only_hint is True and ann.open_world_hint is False
