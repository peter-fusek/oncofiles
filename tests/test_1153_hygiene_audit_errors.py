"""#1153: audit_gdrive_folder_hygiene answers an explicit error code when the
Drive listing fails (dead refresh token, 401/403, no client, network), never
``folders_scanned: 0`` as if the folder were empty and clean.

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
from oncofiles.tools import hygiene
from oncofiles.tools.hygiene import audit_gdrive_folder_hygiene
from tests.helpers import PRIMARY_TEST_UUID

ROOT = "rootFolderSynthetic0001"
SECRET_BIT = "ya29.synthetic-secret-fragment"


def _http_error(status: int, reason: str = "") -> HttpError:
    resp = httplib2.Response({"status": str(status)})
    body = json.dumps(
        {"error": {"code": status, "message": f"{reason} {SECRET_BIT}", "errors": []}}
    ).encode()
    return HttpError(resp, body)


def _ctx(db: Database) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db, "files": MagicMock(), "gdrive": None}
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


def _gdrive(tree: dict[str, list[dict]] | None = None, fail: dict[str, Exception] | None = None):
    """Fake Drive client: ``tree`` maps parent -> child folders, ``fail`` maps
    parent -> exception raised when that parent is listed."""
    tree = tree or {}
    fail = fail or {}
    gdrive = MagicMock()

    def _list(*, q: str, fields: str, pageSize: int, pageToken=None):  # noqa: N803
        parent_id = q.split("'", 2)[1]
        req = MagicMock()
        if parent_id in fail:
            req.execute.side_effect = fail[parent_id]
        else:
            req.execute.return_value = {
                "files": [dict(f, parents=[parent_id]) for f in tree.get(parent_id, [])],
                "nextPageToken": None,
            }
        return req

    gdrive._service.files.return_value.list = MagicMock(side_effect=_list)
    return gdrive


async def _run(db: Database, gdrive) -> dict:
    with patch("oncofiles.tools.gdrive._gdrive_for_patient", AsyncMock(return_value=gdrive)):
        return json.loads(await audit_gdrive_folder_hygiene(_ctx(db)))


# ── success paths unchanged ──────────────────────────────────────────────────


async def test_empty_folder_scan_still_reports_zero(db: Database):
    await _seed(db)
    out = await _run(db, _gdrive())
    assert "error" not in out
    assert out["folders_scanned"] == 0
    assert out["root_folder_id"] == ROOT
    assert out["nested_year_month"] == []
    assert out["duplicate_siblings"] == []
    assert out["ym_outside_category"] == []


async def test_tree_scan_still_finds_nested_year_month(db: Database):
    await _seed(db)
    tree = {
        ROOT: [{"id": "f-labs", "name": "labs"}],
        "f-labs": [{"id": "f-ym", "name": "2027-03"}],
        "f-ym": [{"id": "f-ym2", "name": "2027-03"}],
    }
    out = await _run(db, _gdrive(tree))
    assert "error" not in out
    assert out["folders_scanned"] == 3
    assert [n["folder_id"] for n in out["nested_year_month"]] == ["f-ym2"]


# ── listing failures → explicit codes ────────────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (
            RefreshError(f"invalid_grant: Token has been expired or revoked. {SECRET_BIT}"),
            "auth_failed",
        ),
        (_http_error(401, "Invalid Credentials"), "auth_failed"),
        (_http_error(403, "insufficientFilePermissions"), "permission_denied"),
        (_http_error(403, "The caller does not have permission"), "permission_denied"),
        (
            _http_error(403, "accessNotConfigured: Drive API has not been used in project"),
            "auth_failed",
        ),
        (_http_error(404, "File not found"), "folder_not_found"),
        (socket.gaierror(8, "nodename nor servname provided"), "network_unavailable"),
        (httplib2.ServerNotFoundError("Unable to find the server"), "network_unavailable"),
        (RuntimeError("something odd"), "drive_error"),
    ],
)
async def test_root_listing_failure_returns_code(db: Database, caplog, exc, code):
    await _seed(db)
    with caplog.at_level(logging.WARNING, logger="oncofiles.tools.hygiene"):
        out = await _run(db, _gdrive(fail={ROOT: exc}))
    assert out["error"] == code
    assert out["folders_scanned"] is None
    assert out["failed_at_root"] is True
    assert out["folders_listed_before_error"] == 0
    assert out["message"]
    # Log: code + exception class only, never the message.
    text = caplog.text
    assert code in text
    assert type(exc).__name__ in text
    assert SECRET_BIT not in text
    assert "nodename" not in text
    assert SECRET_BIT not in json.dumps(out)


async def test_failure_below_root_is_not_a_partial_clean_scan(db: Database):
    await _seed(db)
    tree = {ROOT: [{"id": "f-labs", "name": "labs"}, {"id": "f-img", "name": "imaging"}]}
    out = await _run(db, _gdrive(tree, fail={"f-labs": _http_error(403, "forbidden")}))
    assert out["error"] == "permission_denied"
    assert out["failed_at_root"] is False
    assert out["folders_listed_before_error"] == 2
    assert "nested_year_month" not in out


def test_insufficient_file_permissions_is_never_a_credential_failure():
    exc = _http_error(403, "insufficientFilePermissions")
    assert server._hard_auth_reason(exc) is None
    assert hygiene._audit_drive_error_code(exc) == "permission_denied"


def test_refresh_error_wrapped_in_cause_is_auth_failed():
    try:
        try:
            raise RefreshError("invalid_grant")
        except RefreshError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert hygiene._audit_drive_error_code(outer) == "auth_failed"


# ── no client → code from the last client build ──────────────────────────────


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
        out = await _run(db, None)
    assert out["error"] == code
    assert out["folders_scanned"] is None


async def test_no_folder_configured_unchanged(db: Database):
    out = json.loads(await audit_gdrive_folder_hygiene(_ctx(db)))
    assert "No GDrive folder configured" in out["error"]
