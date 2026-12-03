"""The caregiver confirms a file held in the curated INBOX "as is" (2026-12-02).

A file held only for vision soft reasons (an unsure orientation, which is
often a duplex scan's blank reverse; a turned region, often a stamp; a
chart) needed the maintainer to add the #900 override by hand. The dashboard
now offers "Confirm as is" for such an inbox row: the server looks the file
up in THIS patient's in-memory inbox snapshot (never a client-given sidecar
id), writes the override line into its sidecar through ``drive_ops``, and
the next run files it with every hard check. Codes only reach the browser.

Synthetic data only: invented names and dates in 2027+.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oncofiles import dashboard_inbox, server
from oncofiles.curated import runner
from oncofiles.curated.confirm_review import (
    CONFIRMABLE_CODES,
    INBOX_CONFIRMABLE_CODES,
    ConfirmRefusedError,
    plan,
)
from oncofiles.models import ActivityLogQuery
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_919_confirm_review import (  # noqa: F401 (fixtures)
    A_EMAIL,
    A_UUID,
    _caller,
    _request,
    acl_db,
)
from tests.test_curated_runner import INBOX, FakeDrive

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
SCAN = "sken_vzor_0001.pdf"
TODAY = date(2027, 6, 1)
SRC_MODIFIED = f"{TODAY.isoformat()}T13:37:11Z"
SIDE_MODIFIED = f"{TODAY.isoformat()}T13:41:29Z"
UNSURE = "orientation unsure on page 2, 4: read both ways"
STAMP = "rotated region on page 1: not read"
NO_DATE = "no valid clinical date found in the text"


def _sidecar(reasons: list[str]) -> str:
    return (
        "---\n"
        f'source_file: "{SCAN}"\n'
        'doc_date: "2027-05-30"\n'
        "review_needed: true\n"
        f"review_reasons: {json.dumps(reasons)}\n"
        'ocr_engine: "qwen-local"\n'
        "---\n\n<!-- page 1 -->\nAmbulantna sprava, synteticka.\n"
    )


def _drive(reasons):
    d = FakeDrive()
    src = d.add(SCAN, d.folder[INBOX], b"%PDF fake scan", modified=SRC_MODIFIED)
    side = d.add(SCAN + ".md", d.folder[INBOX], _sidecar(reasons).encode(),
                 modified=SIDE_MODIFIED)  # fmt: skip
    return d, src, side


@pytest.fixture(autouse=True)
def _no_snapshots():
    tool._inbox_snapshots.clear()
    yield
    tool._inbox_snapshots.clear()


@contextmanager
def _env(reasons):
    d, src, side = _drive(reasons)
    pr = runner.probe(d, d.root)
    tool.record_inbox_snapshot(PRIMARY_TEST_UUID, pr)
    gdrive = MagicMock()
    gdrive.dedicated_copy.return_value = MagicMock()
    with (
        patch("oncofiles.server._create_patient_clients",
              AsyncMock(return_value=(gdrive, None, None, d.root))),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    ):  # fmt: skip
        yield d, src, side


# ── probe: the held file carries its sidecar id and reason codes ──────


def test_probe_records_sidecar_and_codes_of_a_held_file():
    d, src, side = _drive([UNSURE, STAMP])
    pr = runner.probe(d, d.root)
    [entry] = [e for e in pr.inbox if e.id == src]
    assert entry.review is True
    assert entry.sidecar_id == side
    assert entry.review_codes == ("orientation_unsure", "rotated_region")


# ── the dashboard row: codes and a flag, never the sidecar id ─────────


def test_row_is_confirmable_only_for_vision_soft_codes():
    base = {"id": "drv", "name": SCAN, "review": True, "sidecar_id": "side-1"}
    ok = dashboard_inbox.row({**base, "review_codes": ["orientation_unsure", "rotated_region"]})
    assert ok["can_confirm"] is True
    assert ok["review_reasons"] == ["orientation_unsure", "rotated_region"]
    assert "side-1" not in json.dumps(ok)  # the sidecar id stays on the server
    assert not dashboard_inbox.row({**base, "review_codes": ["no_date"]})["can_confirm"]
    assert not dashboard_inbox.row({**base, "review_codes": []})["can_confirm"]
    assert not dashboard_inbox.row({**base, "review_codes": ["chart_page"],
                                    "sidecar_id": None})["can_confirm"]  # fmt: skip
    waiting = dashboard_inbox.row({**base, "review": False, "review_codes": ["chart_page"]})
    assert waiting["can_confirm"] is False and waiting["review_reasons"] == []


def test_inbox_codes_are_a_strict_subset_without_date_or_confidence():
    assert INBOX_CONFIRMABLE_CODES < CONFIRMABLE_CODES
    assert {"no_date", "low_confidence"}.isdisjoint(INBOX_CONFIRMABLE_CODES)
    with pytest.raises(ConfirmRefusedError):
        plan(_sidecar([NO_DATE]), TODAY, INBOX_CONFIRMABLE_CODES)


# ── the service end to end on the fake Drive ──────────────────────────


async def test_confirm_writes_only_the_inbox_sidecar(db):
    with _env([UNSURE, STAMP]) as (d, src, side):
        original = d.items[src]["content"]
        d.writes.clear()
        status, body = await tool.confirm_inbox_review_for(
            db, PRIMARY_TEST_UUID, src, caller_hash="hash-xyz"
        )
        assert status == 200 and body["result"] == "confirmed"
        assert body["codes"] == ["orientation_unsure", "rotated_region"]
        assert d.writes == [("update", SCAN + ".md")]
        assert d.items[src]["content"] == original
        text = d.items[side]["content"].decode()
        assert runner.review_override(text) is not None
        # the next probe no longer holds it: the run will file it
        pr = runner.probe(d, d.root)
        assert src in pr.pending
        # the row turned to "waiting" at once
        assert tool.inbox_snapshot(PRIMARY_TEST_UUID)[0]["review"] is False
        rows = await db.search_activity_log(
            ActivityLogQuery(patient_id=PRIMARY_TEST_UUID, limit=20)
        )
        [row] = [r for r in rows if r.tool_name == "curated_confirm_inbox_review"]
        assert json.loads(row.input_summary) == {"caller_email_hash": "hash-xyz"}
        assert SCAN not in row.input_summary + row.output_summary
        assert src not in row.input_summary + row.output_summary


async def test_hard_code_is_refused_before_drive(db):
    with _env([NO_DATE]) as (d, src, _side):
        d.writes.clear()
        status, body = await tool.confirm_inbox_review_for(db, PRIMARY_TEST_UUID, src)
        assert status == 409 and body["error"] == "hard_check"
        assert d.writes == []


async def test_unknown_or_foreign_file_is_not_found(db):
    with _env([UNSURE]) as (d, src, _side):
        status, _ = await tool.confirm_inbox_review_for(db, PRIMARY_TEST_UUID, "no-such-file-id")
        assert status == 404
        other = "00000000-0000-4000-8000-0000000009b1"
        status, _ = await tool.confirm_inbox_review_for(db, other, src)
        assert status == 404  # another patient's snapshot never holds this file
        assert d.writes == []


async def test_busy_patient_is_refused(db):
    with _env([UNSURE]) as (d, src, _side):
        tool._runs[PRIMARY_TEST_UUID] = {"state": "running"}
        try:
            status, body = await tool.confirm_inbox_review_for(db, PRIMARY_TEST_UUID, src)
        finally:
            tool._runs.pop(PRIMARY_TEST_UUID, None)
        assert status == 409 and body["error"] == "busy"
        assert d.writes == []


# ── the route: the same guards as /api/curated/confirm-review ─────────


@pytest.fixture
def inbox_spy():
    spy = AsyncMock(return_value=(200, {"result": "confirmed", "codes": []}))
    with patch.object(tool, "confirm_inbox_review_for", spy):
        yield spy


async def test_route_foreign_patient_is_not_found(acl_db, inbox_spy):  # noqa: F811
    with _caller(A_EMAIL):
        resp = await server.api_curated_confirm_inbox_review(
            _request(acl_db, {"patient_id": "cr919-b", "file_id": "abcdefghij12"}))  # fmt: skip
    assert resp.status_code == 404
    inbox_spy.assert_not_called()


async def test_route_caregiver_reaches_the_action(acl_db, inbox_spy):  # noqa: F811
    with _caller(A_EMAIL):
        resp = await server.api_curated_confirm_inbox_review(
            _request(acl_db, {"patient_id": "cr919-a", "file_id": "abcdefghij12"}))  # fmt: skip
    assert resp.status_code == 200
    assert inbox_spy.call_args.args[1:] == (A_UUID, "abcdefghij12")


@pytest.mark.parametrize("bad", [None, 7, "short", "../etc/passwd", "a" * 300, ["x"]])
async def test_route_bad_file_id_is_400(acl_db, inbox_spy, bad):  # noqa: F811
    with _caller(A_EMAIL):
        resp = await server.api_curated_confirm_inbox_review(
            _request(acl_db, {"patient_id": "cr919-a", "file_id": bad}))  # fmt: skip
    assert resp.status_code == 400
    inbox_spy.assert_not_called()


async def test_route_cross_origin_is_refused(acl_db, inbox_spy):  # noqa: F811
    with _caller(A_EMAIL):
        resp = await server.api_curated_confirm_inbox_review(
            _request(acl_db, {"patient_id": "cr919-a", "file_id": "abcdefghij12"},
                     origin="https://evil.example.test"))  # fmt: skip
    assert resp.status_code == 403
    inbox_spy.assert_not_called()


def test_dashboard_wiring():
    js = (SRC / "dashboard.js").read_text()
    assert "confirmInboxAsIs: 1" in js  # blocked in /demo
    assert "/api/curated/confirm-inbox-review" in js
    assert "doc.can_confirm" in js  # the server decides; the browser only shows it
