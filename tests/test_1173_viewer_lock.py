"""#1173 lock: a read-only viewer never gets write access through any path.

* Dashboard: only the GET routes in ``sharing.VIEWER_DASHBOARD_ROUTES`` pass
  ``allow_viewer=True``; the helpers default to False; the viewer grant is
  looked up only inside the ACL helper, the patient list and the MCP layer.
  Every POST / PATCH route, called as an accepted viewer of the patient,
  refuses and changes nothing.
* MCP: ``sharing.VIEWER_TOOLS`` holds only read-only user tools (plus
  ``select_patient``); every other user tool, called as an accepted viewer
  with the patient bound and named, refuses and changes nothing.

Invented patients and example.test addresses only.
"""

from __future__ import annotations

import ast
import inspect
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from oncofiles import server, sharing
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OWNER = "owner-lock@example.test"
VIEWER = "viewer-lock@example.test"
VIEWER_SUB = "109876543210000002222"  # invented Google account id (#1219)
A = PRIMARY_TEST_UUID


# ── static: dashboard ────────────────────────────────────────────────────


def _routes() -> dict[str, tuple[ast.AsyncFunctionDef, list[str]]]:
    tree = ast.parse(inspect.getsource(server))
    out = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        for dec in node.decorator_list:
            if (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "custom_route"
            ):
                methods = []
                for kw in dec.keywords:
                    if kw.arg == "methods":
                        methods = [e.value for e in kw.value.elts]
                out[node.name] = (node, methods)
    return out


def _allow_viewer_calls(fn: ast.AST) -> list[ast.Call]:
    calls = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "allow_viewer":
                    calls.append(node)
    return calls


def test_only_listed_get_routes_grant_a_viewer():
    routes = _routes()
    granting = {name for name, (fn, _) in routes.items() if _allow_viewer_calls(fn)}
    assert granting == set(sharing.VIEWER_DASHBOARD_ROUTES)
    for name in granting:
        assert routes[name][1] == ["GET"], name
        for call in _allow_viewer_calls(routes[name][0]):
            kw = next(k for k in call.keywords if k.arg == "allow_viewer")
            assert isinstance(kw.value, ast.Constant) and kw.value.value is True


def test_no_other_function_passes_allow_viewer():
    """Outside the listed routes only the refusing helper forwards it."""
    tree = ast.parse(inspect.getsource(server))
    routes = set(_routes())
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in routes or node.name == "_dashboard_patient_or_refusal":
            continue
        if node.name == "_get_dashboard_patient_id":
            continue
        if _allow_viewer_calls(node):
            offenders.append(node.name)
    assert not offenders, offenders


def test_helpers_default_to_no_viewer():
    for fn in (server._get_dashboard_patient_id, server._dashboard_patient_or_refusal):
        assert inspect.signature(fn).parameters["allow_viewer"].default is False
    # the body helper and the write refusal know no viewer at all
    for fn in (
        server._dashboard_body_patient,
        server._require_body_patient_access,
        server._dashboard_write_refusal,
    ):
        assert "allow_viewer" not in inspect.signature(fn).parameters
        assert "sharing" not in inspect.getsource(fn)


def test_viewer_grant_lookup_sites_in_server():
    tree = ast.parse(inspect.getsource(server))
    sites = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in ("viewer_grants", "viewer_member")
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "sharing"
            ):
                sites.add(node.name)
    assert sites == {"_get_dashboard_patient_id", "api_list_patients"}


def test_viewer_tools_are_read_only_user_tools():
    import asyncio

    from oncofiles.tool_annotations import (
        DESTRUCTIVE_TOOLS,
        EGRESS_TOOLS,
        READ_ONLY_TOOLS,
        WRITE_TOOLS,
    )
    from oncofiles.tool_surface import USER_TOOLS

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert sharing.VIEWER_TOOLS <= USER_TOOLS
    for name in sharing.VIEWER_TOOLS - {"select_patient"}:
        ann = tools[name].annotations
        assert name in READ_ONLY_TOOLS or (ann is not None and ann.read_only_hint), name
        assert name not in EGRESS_TOOLS | DESTRUCTIVE_TOOLS | WRITE_TOOLS, name
    # never an export, the diary, the caregiver's mail / calendar, the trash
    for name in (
        "export_manifest",
        "export_document_package",
        "patient_everything",
        "export_patient_summary",
        "get_conversation",
        "search_conversations",
        "search_emails",
        "get_email",
        "search_calendar_events",
        "list_trash",
        "view_document",
    ):
        assert name not in sharing.VIEWER_TOOLS


def test_tool_patient_access_goes_through_the_gated_helpers():
    """No tool module reads the bound patient around the viewer gate."""
    import pathlib

    root = pathlib.Path(server.__file__).parent / "tools"
    offenders = []
    for path in root.glob("*.py"):
        if path.name == "_helpers.py":
            continue
        text = path.read_text()
        for needle in ("get_current_patient_id()", "_current_patient_id.get("):
            if needle in text and path.name != "patient.py":
                offenders.append((path.name, needle))
    assert not offenders, offenders


# ── behavioural: every dashboard write refuses an accepted viewer ────────


@pytest.fixture
async def vdb(db: Database, monkeypatch) -> Database:
    monkeypatch.setenv("SHARING_ENABLED", "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-lock")

    async def fake_send(*a, **kw):
        return True

    monkeypatch.setattr("oncofiles.mailer.send_mail", fake_send)
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("lock-a", "Lockie Invented", OWNER, A),
    )
    await db.db.commit()
    await db.insert_document(
        make_doc(file_id="lock-a-1", filename="20310412_A_SynthClinic_Labs_LockA.pdf"),
        patient_id=A,
    )
    res = await sharing.invite(
        db, patient=await db.get_patient(A), owner_email=OWNER, invitee_email=VIEWER
    )
    assert res["ok"]
    assert (
        await sharing.decide(
            db, VIEWER, res["member_id"], accept=True, sub_hash=sharing.sub_hash(VIEWER_SUB)
        )
    )["ok"]
    return db


# POST routes that do not act on an existing patient at all (sign-in, a new
# patient of the caller's own, public webhooks and pages). Each with its reason.
NOT_PATIENT_WRITES = {
    "dashboard_verify": "sign-in",
    "api_logout": "sign-out of the caller's own session",
    "api_bug_report": "a bug report, no patient",
    "api_create_patient": "a NEW patient of the caller's own (onboarding gate)",
    "api_preferences_lang": "the caller's own account language (#1177), no patient",
    "api_preferences_mail": "the caller's own account mail toggle (#1136), no patient",
    "api_connected_assistants_revoke": "the caller's OWN AI assistant grant (#1557), no patient",
    "api_connected_assistants_revoke_all": "the caller's OWN AI grants (#1557), no patient",
    "api_invitations_accept": "the caller's OWN invitation (exact address), no patient write",
    "api_invitations_decline": "the caller's OWN invitation (exact address), no patient write",
    "inbound_email_webhook": "public webhook, own secret",
    "inbound_brevo_webhook": "public webhook, own secret",
    "quarantine_link_action": "e-mail action link, own signed token (neutral page)",
    # #1173 slice B: the public link page matches every method so the proxy
    # never logs a 405; a non-GET only ever answers the neutral page (tested
    # in test_1173_public_links: same bytes, no view counted, nothing written)
    "public_link_page": "public capability page, every non-GET is the neutral page",
}


# Bookkeeping, not an effect of a refused call.
_SNAPSHOT_SKIP = {
    "activity_log",
    "dashboard_access_log",
    "prompt_log",
    "schema_migrations",
    "sqlite_sequence",
}


async def _snapshot(db: Database) -> dict[str, str]:
    """The full content of every data table (tiny in a test DB)."""
    out = {}
    async with db.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ) as cur:
        names = [r[0] for r in await cur.fetchall()]
    for name in sorted(names):
        if name in _SNAPSHOT_SKIP:
            continue
        try:
            async with db.db.execute(f'SELECT * FROM "{name}"') as cur:
                rows = [tuple(r) for r in await cur.fetchall()]
        except Exception:  # virtual tables without a readable body
            continue
        out[name] = json.dumps(rows, default=str, sort_keys=True)
    return out


def _viewer_request(db, body: dict, path_params: dict | None = None):
    request = MagicMock()
    request.query_params = {"patient_id": "lock-a"}
    request.path_params = path_params or {}
    request.headers = {"authorization": "Bearer session:synthetic", "host": "oncofiles.test"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body)
    request.body = AsyncMock(return_value=json.dumps(body).encode())
    request.form = AsyncMock(side_effect=AssertionError("form read before the ACL"))
    request.cookies = {}
    request.client.host = "127.0.0.1"
    return request


@contextmanager
def _as_viewer():
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=VIEWER),
        patch.object(server, "_get_dashboard_sub_hash", return_value=sharing.sub_hash(VIEWER_SUB)),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=False),
        patch.object(server, "_check_rate_limit", return_value=None),
    ):
        yield


def _write_routes() -> list[str]:
    return sorted(
        name
        for name, (_, methods) in _routes().items()
        if set(methods) & {"POST", "PATCH", "PUT", "DELETE"} and name not in NOT_PATIENT_WRITES
    )


def test_write_route_sweep_found_the_routes():
    names = set(_write_routes())
    assert {
        "api_upload",
        "api_gdrive_set_folder",
        "api_inbound_address_rotate",
        "api_inbound_quarantine_decide",
        "api_create_patient_token",
        "api_members_invite",
        "api_members_revoke",
        "api_update_patient",
        "api_drive_disconnect",
    } <= names
    assert len(names) >= 20


@pytest.mark.parametrize("route", _write_routes())
async def test_every_dashboard_write_refuses_an_accepted_viewer(vdb, route):
    fn = getattr(server, route)
    body = {
        "patient_id": "lock-a",
        "member_id": 1,
        "email": "someone@example.test",
        "document_id": 1,
        "item_id": 1,
        "action": "approve",
        "folder_id": "synthetic-folder",
        "consent": True,
        "dry_run": False,
        "enabled": True,
        "display_name": "Changed Name",
        "caregiver_email": VIEWER,
        "conversation_id": "00000000-0000-4000-8000-000000000000",
        "messages": [{"role": "user", "content": "hello"}],
    }
    before = await _snapshot(vdb)
    with _as_viewer():
        try:
            resp = await fn(_viewer_request(vdb, body, {"patient_id": A, "doc_id": "1"}))
            status = resp.status_code
        except HTTPException as exc:  # hidden route (feature off): unknown path
            status = exc.status_code
        except AssertionError:
            raise
    assert status in (403, 404), (route, status)
    assert await _snapshot(vdb) == before, route


# ── behavioural: every MCP write tool refuses an accepted viewer ─────────


class _Ctx:
    def __init__(self, db):
        self.request_context = MagicMock()
        self.request_context.lifespan_context = {"db": db, "files": None, "transport": "http"}
        self.session_id = "lock"

    def __getattr__(self, name):  # report_progress, info, …: no-ops
        async def _noop(*a, **kw):
            return None

        return _noop


def _non_viewer_user_tools() -> list[str]:
    from oncofiles.tool_surface import USER_TOOLS

    return sorted(USER_TOOLS - sharing.VIEWER_TOOLS)


def _fake_args(tool) -> dict:
    """Plausible arguments from the tool's schema; the patient is named."""
    props = (tool.parameters or {}).get("properties", {})
    required = set((tool.parameters or {}).get("required", []))
    args: dict = {}
    for name, spec in props.items():
        if name == "patient_slug":
            args[name] = "lock-a"
            continue
        if name not in required:
            continue
        kind = spec.get("type")
        if kind is None and "anyOf" in spec:
            kind = next((s.get("type") for s in spec["anyOf"] if s.get("type") != "null"), None)
        args[name] = {
            "integer": 1,
            "number": 1,
            "boolean": False,
            "array": [1],
            "object": {},
        }.get(kind, "1")
    # valid inputs where a tool validates them before resolving the patient,
    # so the refusal proven below is the ACL's, not a format error
    args.update(_VALID_INPUTS.get(tool.name, {}))
    return args


_VALID_INPUTS = {
    "add_treatment_event": {"event_date": "2031-03-04", "event_type": "chemo", "title": "x"},
    "update_document_category": {"category": "labs"},
    "update_patient_context": {"updates_json": '{"diagnosis": "changed"}'},
    "upload_document": {
        "content": "JVBERi0xLjQKJSVFT0YK",  # a tiny synthetic PDF
        "filename": "20310101_X_Synth_Labs_Upload.pdf",
        "mime_type": "application/pdf",
    },
}

# What a refusal looks like: the ACL's own texts, or an integration that is
# switched off in tests (Gmail / Calendar / Google OAuth: they resolve the
# patient through the same gated helpers once enabled).
_REFUSALS = (
    "Patient not found or access denied",
    "No patient access resolved",
    "integration is not enabled",
    "GOOGLE_OAUTH_CLIENT_ID not configured",
    # #1415: the converted modules answer a closed code instead of a sentence
    '"error": "feature_disabled"',
    '"error": "oauth_not_configured"',
    # #1560: the health-facts tools resolve only the caller's OWN records
    '"error": "write_not_allowed"',
    '"error": "record_required"',
)


@pytest.mark.parametrize("tool_name", _non_viewer_user_tools())
async def test_every_mcp_non_viewer_tool_refuses_an_accepted_viewer(vdb, tool_name):
    from oncofiles.patient_middleware import _current_patient_id, _current_tool_name
    from oncofiles.persistent_oauth import _verified_caller_email, _verified_viewer_grants

    member_id = (await vdb.list_patient_members(patient_id=A))[0]["id"]
    tool = await server.mcp.get_tool(tool_name)
    args = _fake_args(tool)
    before = await _snapshot(vdb)
    tokens = [
        (_verified_caller_email, _verified_caller_email.set(VIEWER)),
        (_verified_viewer_grants, _verified_viewer_grants.set(((A, member_id),))),
        # worst case: the binding was NOT replaced (the middleware is layer one)
        (_current_patient_id, _current_patient_id.set(A)),
        (_current_tool_name, _current_tool_name.set(tool_name)),
    ]
    try:
        try:
            result = await tool.fn(ctx=_Ctx(vdb), **args)
        except (ValueError, PermissionError, TypeError, LookupError) as exc:
            result = f"error: {exc}"
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)
    text = result if isinstance(result, str) else json.dumps(result, default=str)
    assert await _snapshot(vdb) == before, tool_name
    # nothing of the patient comes back
    assert "LockA" not in text and "Lockie" not in text, (tool_name, text[:300])
    assert any(r in text for r in _REFUSALS), (tool_name, text[:300])


CHAT_ROUTES = [
    "api_chat",
    "api_chat_suggestions",
    "api_chat_conversations",
    "api_chat_conversation",
    "api_chat_trace",
    "api_chat_conversation_delete",
    "api_chat_conversation_restore",
]


@pytest.mark.parametrize("route", CHAT_ROUTES)
async def test_chat_refuses_a_viewer_even_when_on(vdb, route, monkeypatch):
    """The chat is the caregiver's only (it stores history): with CHAT_ENABLED
    on and no allowlist, a viewer still gets the chat's not-found answer."""
    from oncofiles import config

    monkeypatch.setattr(config, "CHAT_ENABLED", True)
    monkeypatch.setattr("oncofiles.chat_dashboard.allowed_emails", lambda: ())
    before = await _snapshot(vdb)
    body = {"patient_id": "lock-a", "messages": [{"role": "user", "content": "hello"}]}
    with _as_viewer():
        try:
            resp = await getattr(server, route)(_viewer_request(vdb, body))
            status = resp.status_code
        except HTTPException as exc:
            status = exc.status_code
    assert status == 404, (route, status)
    assert await _snapshot(vdb) == before
