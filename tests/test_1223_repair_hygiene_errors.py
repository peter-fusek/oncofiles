"""#1223: repair_gdrive_folder_hygiene uses the Drive client of the patient it
was asked about, answers an explicit error code when a Drive listing fails and
writes nothing after a failed listing. Logs and answers carry codes and
exception classes, never exception text.

Synthetic ids only.
"""

from __future__ import annotations

import json
import logging
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from oncofiles import server
from oncofiles.database import Database
from oncofiles.models import OAuthToken
from oncofiles.tools.hygiene import repair_gdrive_folder_hygiene
from tests.helpers import PRIMARY_TEST_UUID

ROOT = "rootFolderSynthetic1223"
SECRET_BIT = "ya29.synthetic-secret-fragment-1223"
FOLDER_MIME = "application/vnd.google-apps.folder"


def _http_error(status: int, reason: str = "") -> HttpError:
    resp = httplib2.Response({"status": str(status)})
    body = json.dumps(
        {"error": {"code": status, "message": f"{reason} {SECRET_BIT}", "errors": []}}
    ).encode()
    return HttpError(resp, body)


def _ctx(db: Database, lifespan_gdrive=None) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {
        "db": db,
        "files": MagicMock(),
        "gdrive": lifespan_gdrive,
        "oauth_folder_id": "",
    }
    return ctx


async def _seed(db: Database) -> None:
    await db.upsert_oauth_token(
        OAuthToken(
            patient_id=PRIMARY_TEST_UUID,
            provider="google",
            access_token="a",
            refresh_token="r",
            gdrive_folder_id=ROOT,
            granted_scopes="[]",
        )
    )


def _gdrive(
    folders: dict[str, dict] | None = None,
    children: dict[str, list[dict]] | None = None,
    fail_walk: dict[str, Exception] | None = None,
    fail_children: dict[str, Exception] | None = None,
):
    """Fake Drive client.

    folders: {folder_id: {"name", "parents"}} answered by the folder walk;
    children: {folder_id: [files]} answered by the children listing;
    fail_walk / fail_children: parent id -> exception for that listing.
    """
    folders = folders or {}
    children = children or {}
    fail_walk = fail_walk or {}
    fail_children = fail_children or {}
    gdrive = MagicMock()

    def _list(*, q: str, fields: str, pageSize: int, pageToken=None):  # noqa: N803
        parent_id = q.split("'", 2)[1]
        req = MagicMock()
        if FOLDER_MIME in q:
            if parent_id in fail_walk:
                req.execute.side_effect = fail_walk[parent_id]
                return req
            files = [
                {"id": fid, "name": info["name"], "parents": info["parents"]}
                for fid, info in folders.items()
                if parent_id in info["parents"]
            ]
        else:
            if parent_id in fail_children:
                req.execute.side_effect = fail_children[parent_id]
                return req
            files = children.get(parent_id, [])
        req.execute.return_value = {"files": files, "nextPageToken": None}
        return req

    gdrive._service.files.return_value.list = MagicMock(side_effect=_list)
    gdrive.move_file = MagicMock()
    gdrive.trash_file = MagicMock()
    return gdrive


# Two nested YYYY-MM pairs: labs/2027-03/2027-03 and imaging/2027-04/2027-04.
NESTED = {
    "f-labs": {"name": "labs", "parents": [ROOT]},
    "f-ym-a": {"name": "2027-03", "parents": ["f-labs"]},
    "f-ym-a2": {"name": "2027-03", "parents": ["f-ym-a"]},
    "f-img": {"name": "imaging", "parents": [ROOT]},
    "f-ym-b": {"name": "2027-04", "parents": ["f-img"]},
    "f-ym-b2": {"name": "2027-04", "parents": ["f-ym-b"]},
}
NESTED_CHILDREN = {
    "f-ym-a2": [
        {"id": "file-a1", "name": "synthetic_labs_note_one.pdf", "mimeType": "application/pdf"}
    ],
    "f-ym-b2": [
        {"id": "file-b1", "name": "synthetic_imaging_note_two.pdf", "mimeType": "application/pdf"}
    ],
}


async def _run(db: Database, gdrive, **kwargs) -> dict:
    with patch("oncofiles.tools.gdrive._gdrive_for_patient", AsyncMock(return_value=gdrive)):
        return json.loads(await repair_gdrive_folder_hygiene(_ctx(db), **kwargs))


ERROR_CASES = [
    (
        RefreshError(f"invalid_grant: Token has been expired or revoked. {SECRET_BIT}"),
        "auth_failed",
    ),
    (_http_error(401, "Invalid Credentials"), "auth_failed"),
    (_http_error(403, "insufficientFilePermissions"), "permission_denied"),
    (_http_error(404, "File not found"), "folder_not_found"),
    (socket.gaierror(8, f"nodename nor servname provided {SECRET_BIT}"), "network_unavailable"),
    (RuntimeError(f"something odd {SECRET_BIT}"), "drive_error"),
]


# ── the named patient's client ───────────────────────────────────────────────


async def test_uses_the_named_patients_client_not_the_lifespan_one(db: Database):
    await _seed(db)
    own = _gdrive(NESTED, NESTED_CHILDREN)
    lifespan = _gdrive()
    lifespan._service.files.side_effect = AssertionError("lifespan client used")
    helper = AsyncMock(return_value=own)
    with patch("oncofiles.tools.gdrive._gdrive_for_patient", helper):
        out = json.loads(
            await repair_gdrive_folder_hygiene(_ctx(db, lifespan_gdrive=lifespan), dry_run=False)
        )
    helper.assert_awaited_once()
    assert helper.await_args.args[1] == PRIMARY_TEST_UUID
    assert "error" not in out
    assert own.trash_file.call_count == 2
    lifespan.move_file.assert_not_called()
    lifespan.trash_file.assert_not_called()


async def test_client_is_built_for_the_resolved_patient(db: Database):
    """No helper patch: the real _gdrive_for_patient asks the patient client
    factory for exactly the resolved pid."""
    await _seed(db)
    own = _gdrive()
    factory = AsyncMock(return_value=(own, None, None, ROOT))
    with patch("oncofiles.server._create_patient_clients", factory):
        out = json.loads(
            await repair_gdrive_folder_hygiene(_ctx(db, lifespan_gdrive=_gdrive()), dry_run=True)
        )
    assert factory.await_args.args[1] == PRIMARY_TEST_UUID
    assert "error" not in out


# ── no client → explicit code ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        (None, "drive_not_connected"),
        ("refresh_failed", "auth_failed"),
        ("network_unavailable", "network_unavailable"),
    ],
)
async def test_no_client_returns_code(db: Database, reason, code):
    await _seed(db)
    with patch.dict(server._client_unavailable, {}, clear=True):
        if reason:
            server._client_unavailable[PRIMARY_TEST_UUID] = reason
        out = await _run(db, None, dry_run=False)
    assert out["error"] == code
    assert out["writes_performed"] == 0
    assert out["message"]


# ── folder walk failures: explicit code, no write at all ─────────────────────


@pytest.mark.parametrize(("exc", "code"), ERROR_CASES)
async def test_root_walk_failure_returns_code_and_writes_nothing(db: Database, caplog, exc, code):
    await _seed(db)
    gdrive = _gdrive(NESTED, NESTED_CHILDREN, fail_walk={ROOT: exc})
    with caplog.at_level(logging.WARNING, logger="oncofiles.tools.hygiene"):
        out = await _run(db, gdrive, dry_run=False)
    assert out["error"] == code
    assert out["error_type"] == type(exc).__name__
    assert out["failed_at_root"] is True
    assert out["writes_performed"] == 0
    assert "nested_fixed" not in out  # never a "nothing to repair" report
    gdrive.move_file.assert_not_called()
    gdrive.trash_file.assert_not_called()
    assert code in caplog.text
    assert type(exc).__name__ in caplog.text
    assert PRIMARY_TEST_UUID[:8] not in caplog.text  # codes only (CodeQL)
    assert PRIMARY_TEST_UUID not in caplog.text
    assert SECRET_BIT not in caplog.text
    assert SECRET_BIT not in json.dumps(out)


async def test_walk_failure_below_root_writes_nothing(db: Database):
    """A subtree that cannot be listed aborts before ANY write, also for the
    nested pair that was fully listed."""
    await _seed(db)
    gdrive = _gdrive(NESTED, NESTED_CHILDREN, fail_walk={"f-img": _http_error(403, "forbidden")})
    out = await _run(db, gdrive, dry_run=False)
    assert out["error"] == "permission_denied"
    assert out["failed_at_root"] is False
    assert out["folders_listed_before_error"] > 0
    assert out["writes_performed"] == 0
    gdrive.move_file.assert_not_called()
    gdrive.trash_file.assert_not_called()


async def test_walk_failure_in_dry_run_is_an_error_not_an_empty_plan(db: Database):
    await _seed(db)
    gdrive = _gdrive(fail_walk={ROOT: _http_error(401)})
    out = await _run(db, gdrive, dry_run=True)
    assert out["error"] == "auth_failed"
    assert out["dry_run"] is True
    assert out["folders_scanned"] is None


# ── children listing failures: stop, report what was done ────────────────────


@pytest.mark.parametrize(("exc", "code"), ERROR_CASES)
async def test_children_failure_before_any_write(db: Database, caplog, exc, code):
    await _seed(db)
    # The first nested pair (dict order) cannot be listed.
    gdrive = _gdrive(NESTED, NESTED_CHILDREN, fail_children={"f-ym-a2": exc})
    with caplog.at_level(logging.WARNING, logger="oncofiles.tools.hygiene"):
        out = await _run(db, gdrive, dry_run=False)
    assert out["error"] == code
    assert out["aborted"] is True
    assert out["error_type"] == type(exc).__name__
    assert out["failed_listing_folder_id"] == "f-ym-a2"
    assert out["writes_performed"] == 0
    assert out["nested_fixed"] == []
    gdrive.move_file.assert_not_called()
    gdrive.trash_file.assert_not_called()
    assert SECRET_BIT not in caplog.text
    assert SECRET_BIT not in json.dumps(out)


async def test_children_failure_after_writes_stops_and_reports_them(db: Database):
    await _seed(db)
    # The first pair is repaired, the second pair's listing fails.
    gdrive = _gdrive(
        NESTED, NESTED_CHILDREN, fail_children={"f-ym-b2": _http_error(403, "forbidden")}
    )
    out = await _run(db, gdrive, dry_run=False, fix_duplicates=True, fix_orphans=True)
    assert out["error"] == "permission_denied"
    assert out["aborted"] is True
    assert out["writes_performed"] == 2
    assert out["files_moved"] == 1
    assert out["folders_trashed"] == 1
    assert [e["inner_folder_id"] for e in out["nested_fixed"]] == ["f-ym-a2"]
    gdrive.move_file.assert_called_once_with("file-a1", "f-ym-a")
    gdrive.trash_file.assert_called_once_with("f-ym-a2")
    # Nothing of the later fix classes ran.
    assert out["duplicates_fixed"] == []
    assert out["orphans_fixed"] == []


async def test_duplicate_listing_failure_writes_nothing_for_the_group(db: Database):
    await _seed(db)
    folders = {
        "f-labs": {"name": "labs", "parents": [ROOT]},
        "f-dup1": {"name": "2027-05", "parents": ["f-labs"]},
        "f-dup2": {"name": "2027-05", "parents": ["f-labs"]},
    }
    children = {
        "f-dup1": [
            {"id": "x1", "name": "synthetic_duplicate_note.pdf", "mimeType": "application/pdf"}
        ]
    }
    gdrive = _gdrive(folders, children, fail_children={"f-dup2": RuntimeError(SECRET_BIT)})
    out = await _run(db, gdrive, dry_run=False, fix_nested=False, fix_duplicates=True)
    assert out["error"] == "drive_error"
    assert out["writes_performed"] == 0
    gdrive.move_file.assert_not_called()
    gdrive.trash_file.assert_not_called()
    assert SECRET_BIT not in json.dumps(out)


# ── write failures: code + class, never text ─────────────────────────────────


async def test_write_failure_reports_code_not_text(db: Database):
    await _seed(db)
    gdrive = _gdrive(NESTED, NESTED_CHILDREN)
    gdrive.move_file.side_effect = _http_error(403, "insufficientFilePermissions")
    out = await _run(db, gdrive, dry_run=False)
    assert "error" not in out
    assert out["errors"]
    for e in out["errors"]:
        assert e["error"] == "permission_denied"
        assert e["error_type"] == "HttpError"
    gdrive.trash_file.assert_not_called()  # an inner folder with an unmoved child stays
    assert SECRET_BIT not in json.dumps(out)


# ── success paths unchanged ──────────────────────────────────────────────────


async def test_dry_run_plans_without_writing(db: Database):
    await _seed(db)
    gdrive = _gdrive(NESTED, NESTED_CHILDREN)
    out = await _run(db, gdrive, dry_run=True)
    assert "error" not in out
    assert out["dry_run"] is True
    assert out["folders_scanned"] == 6
    assert sorted(e["inner_folder_id"] for e in out["nested_fixed"]) == ["f-ym-a2", "f-ym-b2"]
    assert all(e["children_to_move"] == 1 for e in out["nested_fixed"])
    assert out["writes_performed"] == 0
    gdrive.move_file.assert_not_called()
    gdrive.trash_file.assert_not_called()


async def test_live_run_repairs_every_pair(db: Database):
    await _seed(db)
    gdrive = _gdrive(NESTED, NESTED_CHILDREN)
    out = await _run(db, gdrive, dry_run=False)
    assert "error" not in out
    assert out["errors"] == []
    assert out["writes_performed"] == 4
    assert all(e["trashed_inner"] for e in out["nested_fixed"])
    assert {c.args for c in gdrive.move_file.call_args_list} == {
        ("file-a1", "f-ym-a"),
        ("file-b1", "f-ym-b"),
    }


async def test_empty_tree_is_a_clean_empty_report(db: Database):
    await _seed(db)
    out = await _run(db, _gdrive(), dry_run=False)
    assert "error" not in out
    assert out["folders_scanned"] == 0
    assert out["nested_fixed"] == []
    assert out["writes_performed"] == 0
