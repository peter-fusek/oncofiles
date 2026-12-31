"""#1391: the MCP error envelope with a correlation id.

* the closed code list: texts for every code, docs/errors.md generated and in step;
* every literal ``{"error": "<code>"}`` a tool module returns is a known reason;
* raised errors and returned codes become ``isError`` + the envelope (text ==
  structuredContent), hostile exception texts never leak;
* an unknown and a foreign patient slug give the same envelope;
* ``x-request-id`` on /mcp (incl. the 401, whose OAuth body is unchanged)
  equals the envelope's correlation_id; other paths get no header;
* the /mcp rate-limit 429 answers in the envelope with the same id.

Synthetic data only.
"""

from __future__ import annotations

import ast
import asyncio
import json
import pathlib
import re
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from oncofiles import mcp_errors
from oncofiles.mcp_errors import (
    REASONS,
    SPECS,
    ErrorCode,
    ErrorContract,
    McpError,
    RequestIdMiddleware,
    classify,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "oncofiles"
CID = re.compile(r"req_[0-9a-f]{20}")
OPERATOR_TOKEN = "synthetic-operator-token-1391"


# ── the closed list ──────────────────────────────────────────────────────────


def test_every_code_has_texts_and_codes_are_upper_snake():
    assert set(SPECS) == set(ErrorCode)
    for code in ErrorCode:
        assert re.fullmatch(r"[A-Z][A-Z0-9_]+", code.value)
        spec = SPECS[code]
        assert spec.message and spec.hint and spec.when


def test_reasons_are_closed_lowercase_codes():
    for reason, code in REASONS.items():
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,48}", reason)
        assert code in SPECS


def test_patient_not_accessible_keeps_the_legacy_prefix():
    assert SPECS[ErrorCode.PATIENT_NOT_ACCESSIBLE].message.startswith(
        "Patient not found or access denied"
    )


def test_docs_errors_md_is_generated_and_current():
    """Regenerate with: uv run python -m oncofiles.mcp_errors --markdown > docs/errors.md"""
    on_disk = (ROOT / "docs" / "errors.md").read_text()
    assert on_disk == mcp_errors.render_markdown()


def _literal_error_codes(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text())
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=False):
                if (
                    isinstance(k, ast.Constant)
                    and k.value == "error"
                    and isinstance(v, ast.Constant)
                    and isinstance(v.value, str)
                    and re.fullmatch(r"[a-z][a-z0-9_]*", v.value)
                ):
                    found.add(v.value)
    return found


def test_every_literal_code_of_a_tool_module_is_a_known_reason():
    """A tool that returns {"error": "<code>"} must use a code of REASONS
    (mcp_errors.py), so the /mcp answer is the envelope with that reason."""
    modules = sorted((SRC / "tools").glob("*.py")) + [SRC / "onboarding_gate.py"]
    unknown = {}
    for path in modules:
        missing = _literal_error_codes(path) - set(REASONS)
        if missing:
            unknown[path.name] = sorted(missing)
    assert unknown == {}


# #1415: tool modules whose {"error": ...} values are still free sentences,
# f-strings or str(exc). Converted modules return only a REASONS code. This
# allowlist may only shrink.
UNCONVERTED_MODULES: set[str] = set()
# A non-literal value allowed in a converted module: (module, expression).
# Each maps through a table or helper whose values are checked below.
_COMPUTED_CODES = {
    ("gdrive.py", "_FOLDER_REFUSALS.get(kind, 'internal')"),
    ("_helpers.py", "category"),  # _safe_error: every call passes a code
    ("conversations.py", "code"),  # _error: every call passes a code
    # health_facts._error: every call passes a REASONS code
    # (tests/test_health_facts_tools.py::test_every_error_call_passes_a_reason_code)
    ("health_facts.py", "code"),
    ("hygiene.py", "code"),  # _audit_error: an AUDIT_* code
    ("hygiene.py", "_audit_drive_error_code(exc)"),
    ("hygiene.py", "abort.code"),  # _RepairListingError carries an AUDIT_* code
    ("hygiene.py", "AUDIT_PERMISSION_DENIED"),
    # upload_document: a dashboard_upload.check_file refusal code
    # (test_upload_check_file_codes_are_reasons)
    ("documents.py", "checked"),
}


def test_upload_check_file_codes_are_reasons():
    import ast as _ast

    from oncofiles import dashboard_upload

    tree = _ast.parse((SRC / "dashboard_upload.py").read_text())
    fn = next(n for n in tree.body if isinstance(n, _ast.FunctionDef) and n.name == "check_file")
    codes = {
        n.value.value
        for n in _ast.walk(fn)
        if isinstance(n, _ast.Return)
        and isinstance(n.value, _ast.Constant)
        and isinstance(n.value.value, str)
    }
    codes.add(dashboard_upload.GENOTYPE_REFUSED)
    assert codes and codes <= set(REASONS), codes - set(REASONS)


# A call of a helper whose result is always a REASONS code (checked below):
# module -> helper function names.
_CODE_HELPERS = {"curated.py": {"_reason_code"}}


def _free_text_errors(path: pathlib.Path) -> list[str]:
    """Every "error" value (dict literal or ``x["error"] = ...``) that is not a
    literal code of REASONS."""
    tree = ast.parse(path.read_text())
    values: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            values += [
                v
                for k, v in zip(node.keys, node.values, strict=False)
                if isinstance(k, ast.Constant) and k.value == "error"
            ]
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "error"
                ):
                    values.append(node.value)
    bad = []
    for v in values:
        if isinstance(v, ast.Constant) and v.value in REASONS:
            continue
        if (path.name, ast.unparse(v)) in _COMPUTED_CODES:
            continue
        if isinstance(v, ast.Call) and getattr(v.func, "id", None) in _CODE_HELPERS.get(
            path.name, ()
        ):
            continue
        bad.append(f"{path.name}:{v.lineno}: {ast.unparse(v)[:80]}")
    return bad


def test_converted_modules_return_only_reason_codes():
    modules = sorted((SRC / "tools").glob("*.py"))
    names = {p.name for p in modules}
    assert names >= UNCONVERTED_MODULES, "stale entry: the allowlist may only shrink"
    bad = [
        line for p in modules if p.name not in UNCONVERTED_MODULES for line in _free_text_errors(p)
    ]
    assert bad == []


def test_unconverted_modules_still_have_free_text():
    """An entry whose module is clean must leave the allowlist."""
    clean = sorted(
        name for name in UNCONVERTED_MODULES if not _free_text_errors(SRC / "tools" / name)
    )
    assert clean == []


def test_curated_reason_code_helper_returns_only_reason_codes():
    """#1415 part 3: ``tools.curated._reason_code`` (and so ``_error_fields``)
    never returns anything but a REASONS code, whatever it is given."""
    from oncofiles.tools import curated

    for value in (None, "", "busy", "TimeoutError", "a free sentence", 3, "Busy", "no_text"):
        assert curated._reason_code(value) in REASONS
        assert curated._reason_code(value, "not a code") in REASONS
        assert curated._error_fields(value)["error"] in REASONS
    assert curated._error_fields("TimeoutError") == {
        "error": "internal",
        "error_type": "TimeoutError",
    }
    assert curated._error_fields("a free sentence") == {"error": "internal"}
    path = SRC / "tools" / "curated.py"
    defaults = [a for a in _literal_args(path, "_reason_code", 1) if a is not None]
    assert all(a in REASONS for a in defaults)
    # the codes its callers pass through keep their name (infra greps them)
    # (since #1700 a refused start answers them as literals, the slot helper frees the slot)
    assert {"no_birth_date", "pre_store_failed"} <= set(REASONS)
    text = path.read_text()
    assert '{"error": "no_birth_date"}' in text and '"error": "pre_store_failed"' in text


def test_curated_passed_through_refusal_codes_are_reason_codes():
    """The exception codes ``_reason_code`` maps byte for byte (restore,
    confirm-review, the LiteLLM model check) are all REASONS codes."""
    for module, exc in (
        ("curated/reocr.py", "RestoreRefusedError"),
        ("curated/confirm_review.py", "ConfirmRefusedError"),
    ):
        codes = _literal_args(SRC / module, exc, 0)
        assert codes and all(c in REASONS for c in codes), (module, codes)
    assert {"model_not_allowed", "model_state_unknown"} <= set(REASONS)


def test_folder_refusal_table_holds_reason_codes():
    from oncofiles.tools import gdrive

    assert set(gdrive._FOLDER_REFUSALS.values()) | {"internal"} <= set(REASONS)


def _literal_args(path: pathlib.Path, func: str, index: int) -> list[object]:
    """The argument at ``index`` of every call of ``func`` in ``path``
    (``None`` when it is not given, the unparsed source when not a literal)."""
    out: list[object] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name != func:
                continue
            if len(node.args) <= index:
                out.append(None)
            elif isinstance(node.args[index], ast.Constant):
                out.append(node.args[index].value)
            else:
                out.append(ast.unparse(node.args[index]))
    return out


def test_safe_error_callers_pass_reason_codes():
    from oncofiles.tools._helpers import _safe_error

    default = json.loads(json.dumps(_safe_error(RuntimeError("x"))))["error"]
    assert default in REASONS
    calls = [a for p in sorted(SRC.rglob("*.py")) for a in _literal_args(p, "_safe_error", 1)]
    assert calls, "expected callers"
    assert [a for a in calls if a is not None and a not in REASONS] == []


def test_diary_error_helper_callers_pass_reason_codes():
    calls = _literal_args(SRC / "tools" / "conversations.py", "_error", 0)
    assert calls, "expected callers"
    assert [a for a in calls if a not in REASONS] == []


def test_hygiene_audit_codes_are_reason_codes():
    from oncofiles.tools import hygiene

    codes = {v for k, v in vars(hygiene).items() if k.startswith("AUDIT_") and isinstance(v, str)}
    assert codes and codes <= set(REASONS)
    assert set(hygiene._AUDIT_ERROR_TEXT) == codes


def test_query_db_rejection_rules_are_closed():
    from oncofiles.tools import db_query

    text = (SRC / "tools" / "db_query.py").read_text()
    returned = set(re.findall(r'_rejected\("([a-z_]+)"\)', text))
    returned |= set(re.findall(r'^\s+return "([a-z_]+)"$', text, re.MULTILINE))
    returned.discard("patient_slug_required")
    assert returned and returned <= db_query.QUERY_RULES


def test_every_outreach_rule_code_is_a_known_reason():
    text = (SRC / "outreach.py").read_text() + (SRC / "tools" / "outreach.py").read_text()
    codes = set(re.findall(r'OutreachError\(\s*"([a-z_]+)"', text))
    assert codes, "expected outreach rule codes"
    assert codes - set(REASONS) == set()


# ── classify: nothing of the exception leaks ─────────────────────────────────

HOSTILE = (
    "SELECT * FROM patients WHERE patient_id = '00000000-0000-4000-8000-0000000000aa' "
    "/app/data/oncofiles.db synthetic.person@example.test onco_secret_token_value"
)


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError(HOSTILE),
        ValueError(HOSTILE),
        KeyError(HOSTILE),
        TypeError(HOSTILE),
        OSError(HOSTILE),
    ],
    ids=["runtime", "value", "key", "type", "os"],
)
async def test_hostile_exception_text_never_reaches_the_envelope(exc):
    result = await _call_contract(_raising(exc))
    text = result.content[0].text
    for fragment in ("SELECT", "00000000-0000-4000", "/app/data", "example.test", "onco_secret"):
        assert fragment not in text
        assert fragment not in json.dumps(result.structured_content)


def test_classify_maps_known_exceptions():
    import sqlite3

    from fastmcp.exceptions import NotFoundError

    assert classify(NotFoundError("Unknown tool: 'x'")).code is ErrorCode.TOOL_NOT_AVAILABLE
    assert classify(sqlite3.OperationalError("db locked")).code is ErrorCode.TEMPORARILY_UNAVAILABLE
    assert classify(ValueError("No patient selected. Use ...")).code is ErrorCode.PATIENT_REQUIRED
    assert classify(ValueError("'x' requires admin scope.")).code is ErrorCode.NOT_PERMITTED
    wrapped = RuntimeError("Error calling tool 'x'")
    wrapped.__cause__ = ValueError("Patient not found or access denied: 'y'.")
    assert classify(wrapped).code is ErrorCode.PATIENT_NOT_ACCESSIBLE
    assert classify(RuntimeError("boom")).code is ErrorCode.INTERNAL_ERROR


# ── the tool middleware ──────────────────────────────────────────────────────


def _ctx(name: str = "search_documents"):
    return SimpleNamespace(message=SimpleNamespace(name=name, arguments={}), fastmcp_context=None)


def _raising(exc: BaseException):
    async def call_next(_context):
        raise exc

    return call_next


def _returning(text: str):
    async def call_next(_context):
        return ToolResult(content=[TextContent(type="text", text=text)])

    return call_next


async def _call_contract(call_next, name: str = "search_documents"):
    return await ErrorContract().on_call_tool(_ctx(name), call_next)


def _assert_envelope(result, code: ErrorCode) -> dict:
    assert result.is_error
    body = result.structured_content
    assert json.loads(result.content[0].text) == body
    assert result.content[0].text == mcp_errors.dumps(body)
    err = body["error"]
    assert err["code"] == code.value
    assert err["message"] == SPECS[code].message
    assert err["hint"] == SPECS[code].hint
    assert err["retryable"] is SPECS[code].retryable
    assert err["docs_url"].endswith("#" + code.value.lower())
    assert CID.fullmatch(err["correlation_id"])
    return body


async def test_returned_code_moves_into_the_envelope_with_reason_and_extras():
    result = await _call_contract(_returning('{"error": "conflict", "current_version": 3}'))
    body = _assert_envelope(result, ErrorCode.VERSION_CONFLICT)
    assert body["error"]["reason"] == "conflict"
    assert body["current_version"] == 3


async def test_returned_not_found_and_busy():
    body = _assert_envelope(
        await _call_contract(_returning('{"error": "not_found", "lead_id": "7"}')),
        ErrorCode.NOT_FOUND,
    )
    assert body["error"]["reason"] == "not_found" and body["lead_id"] == "7"
    _assert_envelope(await _call_contract(_returning('{"error": "busy"}')), ErrorCode.BUSY)


@pytest.mark.parametrize(
    "text",
    [
        '{"results": [], "count": 0}',
        '{"error": "Free text refusal, not a code"}',
        '{"error": "some_code_nobody_listed"}',
        '[{"error": "not_found"}]',
        "plain text answer",
    ],
)
async def test_other_results_are_unchanged(text):
    result = await _call_contract(_returning(text))
    assert not result.is_error
    assert result.content[0].text == text


async def test_mcp_error_raised_by_a_tool_keeps_its_reason():
    result = await _call_contract(_raising(McpError(ErrorCode.BUSY, reason="busy")))
    assert _assert_envelope(result, ErrorCode.BUSY)["error"]["reason"] == "busy"


async def test_an_outer_correlation_id_is_reused():
    token = mcp_errors.CORRELATION_ID.set("req_" + "a" * 20)
    try:
        result = await _call_contract(_raising(RuntimeError("x")))
    finally:
        mcp_errors.CORRELATION_ID.reset(token)
    assert result.structured_content["error"]["correlation_id"] == "req_" + "a" * 20


async def test_error_log_line_carries_codes_and_the_id_only(caplog):
    caplog.set_level("INFO", logger="oncofiles.mcp_errors")
    result = await _call_contract(_raising(RuntimeError(HOSTILE)))
    cid = result.structured_content["error"]["correlation_id"]
    lines = [r.getMessage() for r in caplog.records if r.name == "oncofiles.mcp_errors"]
    assert lines and cid in lines[-1] and "code=INTERNAL_ERROR" in lines[-1]
    assert "SELECT" not in lines[-1] and "example.test" not in lines[-1]


# ── unknown vs foreign patient ───────────────────────────────────────────────


async def test_unknown_and_foreign_patient_give_the_same_envelope(db):
    from oncofiles.persistent_oauth import (
        _verified_caller_email,
        _verified_caller_is_admin,
        _verified_patient_id,
    )
    from oncofiles.tools._helpers import _resolve_patient_id
    from tests.conftest import PRIMARY_TEST_UUID

    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        ("00000000-0000-4000-8000-0000000013a1", "other-1391", "Other Test", "o@example.test"),
    )
    await db.db.commit()

    class _Ctx:
        request_context = SimpleNamespace(lifespan_context={"db": db})

    tokens = [
        _verified_caller_is_admin.set(False),
        _verified_caller_email.set("caller@example.test"),
        _verified_patient_id.set(PRIMARY_TEST_UUID),
    ]
    try:
        bodies = []
        for slug in ("no-such-patient-1391", "other-1391"):

            async def call_next(_context, slug=slug):
                await _resolve_patient_id(slug, _Ctx())
                raise AssertionError("expected a refusal")

            token = mcp_errors.CORRELATION_ID.set("req_" + "b" * 20)
            try:
                result = await _call_contract(call_next)
            finally:
                mcp_errors.CORRELATION_ID.reset(token)
            assert result.is_error
            bodies.append(result.content[0].text)
    finally:
        for var, tok in zip(
            (_verified_caller_is_admin, _verified_caller_email, _verified_patient_id),
            tokens,
            strict=True,
        ):
            var.reset(tok)
    assert bodies[0] == bodies[1]
    assert json.loads(bodies[0])["error"]["code"] == "PATIENT_NOT_ACCESSIBLE"
    assert "other-1391" not in bodies[0] and "no-such-patient" not in bodies[0]


# ── chat adapter ─────────────────────────────────────────────────────────────


async def test_chat_adapter_reads_the_envelope(monkeypatch):
    from oncofiles.chat import tools as chat_tools

    async def tool(_ctx, **_kw):
        return mcp_errors.dumps(mcp_errors.envelope(ErrorCode.NOT_FOUND, "req_" + "c" * 20))

    async def raising(_ctx, **_kw):
        raise McpError(ErrorCode.NOT_FOUND, reason="not_found")

    for fn in (tool, raising):
        monkeypatch.setattr(chat_tools, "_functions", lambda fn=fn: {"patient_overview": fn})
        result = await chat_tools._run_tool(None, "patient_overview", {})
        assert not result.ok and result.error == "not_found"


# ── HTTP: header, 401, other paths, 429 ──────────────────────────────────────


@pytest.fixture
async def live_server(db, monkeypatch):
    """The production MCP app with RequestIdMiddleware, served by uvicorn on
    loopback (the tool call runs through the real streamable-http stack)."""
    import uvicorn
    from fastmcp.server.auth.auth import ClientRegistrationOptions
    from starlette.middleware import Middleware

    from oncofiles import server
    from oncofiles.persistent_oauth import PersistentOAuthProvider

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    provider = PersistentOAuthProvider(
        bearer_token=OPERATOR_TOKEN,
        base_url="http://127.0.0.1",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    provider.set_db(db)

    @asynccontextmanager
    async def test_lifespan(_server):
        yield {"db": db, "files": None, "gdrive": None, "gmail": None, "calendar": None}

    monkeypatch.setattr(server.mcp, "auth", provider)
    monkeypatch.setattr(server.mcp, "_lifespan", test_lifespan)
    app = server.mcp.http_app(
        transport="streamable-http",
        stateless_http=True,
        middleware=[Middleware(RequestIdMiddleware)],
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning"))
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(500):
        if srv.started:
            break
        await asyncio.sleep(0.01)
    assert srv.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


_ACCEPT = {"Accept": "application/json, text/event-stream"}


def _rpc_result(response: httpx.Response) -> dict:
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = data[-1]
    return json.loads(text)["result"]


async def test_header_equals_the_envelope_correlation_id(live_server):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "query_db", "arguments": {"sql": "SELECT 1"}},
    }
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{live_server}/mcp",
            json=body,
            headers={**_ACCEPT, "Authorization": f"Bearer {OPERATOR_TOKEN}"},
        )
    assert r.status_code == 200
    header = r.headers.get("x-request-id")
    assert header and CID.fullmatch(header)
    result = _rpc_result(r)
    assert result["isError"] is True
    err = result["structuredContent"]["error"]
    assert err["code"] == "TOOL_NOT_AVAILABLE"
    assert err["correlation_id"] == header
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


async def test_401_keeps_the_oauth_body_and_gains_the_header(live_server):
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    async with httpx.AsyncClient() as http:
        for auth in ({}, {"Authorization": "Bearer wrong-token-1391"}):
            r = await http.post(f"{live_server}/mcp", json=body, headers={**_ACCEPT, **auth})
            assert r.status_code == 401
            assert "www-authenticate" in r.headers
            assert CID.fullmatch(r.headers["x-request-id"])
            assert "correlation_id" not in r.text
            if auth:
                assert r.json().get("error") == "invalid_token"


async def test_other_paths_get_no_header(live_server):
    async with httpx.AsyncClient() as http:
        for path in ("/health", "/ops/mcp", "/mcp/", "/s/" + "x" * 43):
            r = await http.get(f"{live_server}{path}", follow_redirects=False)
            assert "x-request-id" not in r.headers, path


async def test_rate_limit_429_on_mcp_is_the_envelope_with_the_same_id(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_MCP_PER_MIN", "1")
    monkeypatch.setenv("RATE_LIMIT_MCP_BURST", "1")
    from oncofiles.ratelimit import RateLimitConfig, RateLimitMiddleware

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    app = RequestIdMiddleware(RateLimitMiddleware(inner, config=RateLimitConfig.from_env()))
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        statuses = []
        for _ in range(40):
            r = await http.post("/mcp", json={}, headers=_ACCEPT)
            statuses.append(r.status_code)
            if r.status_code == 429:
                break
    assert r.status_code == 429, statuses
    assert r.headers["retry-after"]
    header = r.headers["x-request-id"]
    assert r.headers.get_list("x-request-id") == [header]
    err = r.json()["error"]
    assert err["code"] == "RATE_LIMITED" and err["retryable"] is True
    assert err["correlation_id"] == header
    assert err["rate_limit"]["retry_after"] == int(r.headers["retry-after"])


# ── #1415: converted free-text returns ───────────────────────────────────────


async def test_token_exchange_failure_answers_a_code_never_the_exception_text(db, monkeypatch):
    """gdrive_auth_callback used to return f"Token exchange failed: {e}"."""
    from unittest.mock import MagicMock

    from oncofiles import oauth, onboarding_gate
    from oncofiles.tools import gdrive

    secret = "synthetic-secret-in-exception-1415"

    def boom(_code):
        raise RuntimeError(secret)

    async def admitted(_db, _pid):
        return None

    monkeypatch.setattr(gdrive, "GOOGLE_OAUTH_CLIENT_ID", "synthetic-client-id")
    monkeypatch.setattr(oauth, "exchange_code", boom)
    monkeypatch.setattr(onboarding_gate, "mcp_google_connect_refusal", admitted)
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    text = await gdrive.gdrive_auth_callback(ctx, code="synthetic-code")
    assert json.loads(text) == {"error": "token_exchange_failed"}
    assert secret not in text
    body = _assert_envelope(
        await _call_contract(_returning(text), "gdrive_auth_callback"),
        ErrorCode.INVALID_PARAMETER,
    )
    assert body["error"]["reason"] == "token_exchange_failed"
    assert secret not in json.dumps(body)


async def test_converted_not_found_reaches_mcp_as_the_envelope(db):
    from unittest.mock import MagicMock

    from oncofiles.tools import treatment

    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    text = await treatment.get_treatment_event(ctx, event_id=987654)
    assert json.loads(text) == {"error": "not_found"}
    body = _assert_envelope(
        await _call_contract(_returning(text), "get_treatment_event"), ErrorCode.NOT_FOUND
    )
    assert "987654" not in json.dumps(body)
