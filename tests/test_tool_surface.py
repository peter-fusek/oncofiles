"""#887: user tools on /mcp, operator tools only on /ops/mcp, ops CLI.

* every registered tool is classified exactly once (new tools must choose);
* every deprecated tool is operator-only;
* over real HTTP (uvicorn on 127.0.0.1, the production app built by
  ``mcp.http_app``): ``/mcp`` lists no operator tool and refuses to call one;
  ``/ops/mcp`` without / with a wrong / with a non-operator bearer → 401;
  with the operator bearer → the full list;
* the CLI (``python -m oncofiles.ops``) calls a harmless read tool, reports
  401 on a wrong token, and talks to the SAME process: a job started through
  it occupies the in-memory job registry, so a second start is refused busy.

Synthetic token and data only.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import socket
import sys
from contextlib import asynccontextmanager

import httpx
import pytest

from oncofiles.tool_surface import OPERATOR_TOOLS, OPS_MCP_PATH, USER_TOOLS
from tests.conftest import PRIMARY_TEST_UUID

OPERATOR_TOKEN = "synthetic-operator-token-887"


@pytest.fixture(scope="module")
def registered():
    from oncofiles.server import mcp

    return {t.name: t for t in asyncio.run(mcp.list_tools())}


# ── classification lock ──────────────────────────────────────────────────────


def test_sets_are_disjoint():
    assert not USER_TOOLS & OPERATOR_TOOLS


def test_every_tool_is_classified(registered):
    """A new tool must be put in USER_TOOLS or OPERATOR_TOOLS
    (oncofiles/tool_surface.py). Unclassified tools are hidden on /mcp."""
    missing = sorted(set(registered) - USER_TOOLS - OPERATOR_TOOLS)
    assert missing == [], f"classify these tools in tool_surface.py: {missing}"


def test_no_stale_names(registered):
    stale = sorted((USER_TOOLS | OPERATOR_TOOLS) - set(registered))
    assert stale == [], f"no longer registered, remove from tool_surface.py: {stale}"


def test_deprecated_tools_are_operator_only(registered):
    deprecated = {
        n for n, t in registered.items() if (t.description or "").lstrip().startswith("[DEPRECATED")
    }
    assert deprecated, "expected deprecated tools to exist"
    assert sorted(deprecated - OPERATOR_TOOLS) == []


def test_interpretation_tools_are_operator_only():
    """#928 (design #711 §4.4): tools that compute clinical interpretation in
    code or read legacy tables curated patients lack are not user tools."""
    moved = {
        "add_clinical_analysis",
        "analyze_labs",
        "compare_labs",
        "fetch_clinical_trials",
        "get_lab_safety_check",
        "get_precycle_checklist",
    }
    assert moved <= OPERATOR_TOOLS
    assert not moved & USER_TOOLS


def test_in_process_listing_is_the_full_surface(registered):
    """No HTTP request (stdio, in-process): nothing is hidden."""
    assert set(registered) == USER_TOOLS | OPERATOR_TOOLS


def test_instructions_do_not_point_users_at_operator_tools():
    from oncofiles.server import _MCP_INSTRUCTIONS

    assert "system_health" not in _MCP_INSTRUCTIONS
    assert "suggest `curated_index`" not in _MCP_INSTRUCTIONS


# ── live server on 127.0.0.1 ─────────────────────────────────────────────────


@pytest.fixture
async def live_server(db, monkeypatch):
    """The production app (``mcp.http_app``) served by uvicorn on loopback,
    with a synthetic operator bearer and a minimal lifespan around the test DB."""
    import uvicorn
    from fastmcp.server.auth.auth import ClientRegistrationOptions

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
    app = server.mcp.http_app(transport="streamable-http", stateless_http=True)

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
    assert srv.started, "test server did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@asynccontextmanager
async def _client(url: str, token: str):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    transport = StreamableHttpTransport(url, headers={"Authorization": f"Bearer {token}"})
    async with Client(transport, timeout=30) as client:
        yield client


async def test_public_mcp_lists_no_operator_tool(live_server):
    async with _client(f"{live_server}/mcp", OPERATOR_TOKEN) as c:
        names = {t.name for t in await c.list_tools()}
    assert names == set(USER_TOOLS)
    assert names & OPERATOR_TOOLS == set()


async def test_public_mcp_refuses_operator_tool_call(live_server):
    async with _client(f"{live_server}/mcp", OPERATOR_TOKEN) as c:
        result = await c.call_tool("query_db", {"sql": "SELECT 1"}, raise_on_error=False)
        assert result.is_error
        text = " ".join(getattr(x, "text", "") for x in result.content).lower()
        assert "unknown tool" in text or "not found" in text
        # a user tool still works on the same endpoint
        ok = await c.call_tool("whoami", {}, raise_on_error=False)
        assert not ok.is_error


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": "Bearer onco_synthetic_patient_token"},
        {"Authorization": f"Basic {OPERATOR_TOKEN}"},
    ],
    ids=["missing", "wrong", "patient-token", "not-bearer"],
)
async def test_ops_endpoint_requires_operator_bearer(live_server, headers):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    async with httpx.AsyncClient() as http:
        r = await http.post(
            f"{live_server}{OPS_MCP_PATH}",
            json=body,
            headers={**headers, "Accept": "application/json, text/event-stream"},
        )
    assert r.status_code == 401
    assert OPERATOR_TOKEN not in r.text


async def test_ops_endpoint_lists_everything_with_operator_bearer(live_server):
    async with _client(f"{live_server}{OPS_MCP_PATH}", OPERATOR_TOKEN) as c:
        names = {t.name for t in await c.list_tools()}
    assert names == set(USER_TOOLS | OPERATOR_TOOLS)


# ── loopback only ────────────────────────────────────────────────────────────


@pytest.fixture
def prod_app(monkeypatch):
    """The production app (no lifespan needed: the gate answers first)."""
    from fastmcp.server.auth.auth import ClientRegistrationOptions

    from oncofiles import server
    from oncofiles.persistent_oauth import PersistentOAuthProvider

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    provider = PersistentOAuthProvider(
        bearer_token=OPERATOR_TOKEN,
        base_url="http://127.0.0.1",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    monkeypatch.setattr(server.mcp, "auth", provider)
    return server.mcp.http_app(transport="streamable-http", stateless_http=True)


_LIST_BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
_ACCEPT = {"Accept": "application/json, text/event-stream"}


async def _post_as(app, client_ip, path, headers):
    transport = httpx.ASGITransport(app=app, client=(client_ip, 40123))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        return await http.post(path, json=_LIST_BODY, headers={**_ACCEPT, **headers})


@pytest.mark.parametrize("client_ip", ["172.17.0.1", "10.0.0.5", "203.0.113.7", "::ffff:127.0.0.1"])
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"X-Forwarded-For": "127.0.0.1"},
        {"Forwarded": "for=127.0.0.1"},
        {"X-Real-IP": "127.0.0.1"},
        dict.fromkeys(("X-Forwarded-For", "X-Real-IP", "Forwarded"), "localhost"),
    ],
    ids=["plain", "xff", "forwarded", "x-real-ip", "all-three-localhost"],
)
async def test_ops_endpoint_is_404_for_non_loopback_even_with_valid_token(
    prod_app, client_ip, extra
):
    """Valid operator token from a non-loopback peer → the same 404 as an
    unknown path; forwarding headers never make a peer loopback."""
    auth = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
    r = await _post_as(prod_app, client_ip, OPS_MCP_PATH, {**auth, **extra})
    unknown = await _post_as(prod_app, client_ip, "/no-such-path-887", auth)
    assert r.status_code == 404
    assert (r.status_code, r.text, r.headers.get("content-type")) == (
        unknown.status_code,
        unknown.text,
        unknown.headers.get("content-type"),
    )
    assert "www-authenticate" not in r.headers


async def test_ops_endpoint_without_client_is_404(prod_app):
    from oncofiles.tool_surface import OpsGate

    gate = next(r.endpoint for r in prod_app.routes if getattr(r, "path", None) == OPS_MCP_PATH)
    assert isinstance(gate, OpsGate)
    from starlette.exceptions import HTTPException

    scope = {"type": "http", "method": "POST", "path": OPS_MCP_PATH, "headers": []}
    with pytest.raises(HTTPException) as exc:
        await gate(scope, None, None)
    assert exc.value.status_code == 404


@pytest.mark.parametrize("client_ip", ["127.0.0.1", "::1"])
async def test_ops_endpoint_loopback_bad_token_is_401(prod_app, client_ip):
    r = await _post_as(prod_app, client_ip, OPS_MCP_PATH, {"Authorization": "Bearer wrong"})
    assert r.status_code == 401


# Pentest 2026-11-27: the router itself used to reveal /ops/mcp (405 +
# ``Allow: POST, DELETE`` for GET/HEAD/PUT/OPTIONS, 307 for ``/ops/mcp/``).
_ALL_METHODS = ["GET", "HEAD", "PUT", "OPTIONS", "PATCH", "POST", "DELETE", "PROPFIND"]


async def _request_as(app, client_ip, method, path, headers):
    transport = httpx.ASGITransport(app=app, client=(client_ip, 40123))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        content = None if method in ("GET", "HEAD", "OPTIONS") else json.dumps(_LIST_BODY)
        return await http.request(method, path, content=content, headers={**_ACCEPT, **headers})


def _observable(r):
    return r.status_code, sorted(r.headers.multi_items()), r.content


@pytest.mark.parametrize("client_ip", ["172.17.0.1", "203.0.113.7", "::ffff:127.0.0.1"])
@pytest.mark.parametrize("method", _ALL_METHODS)
@pytest.mark.parametrize(
    "path", [OPS_MCP_PATH, OPS_MCP_PATH + "/", OPS_MCP_PATH + "//", OPS_MCP_PATH + "/x"]
)
async def test_ops_endpoint_every_method_and_slash_form_is_the_unknown_404(
    prod_app, client_ip, method, path
):
    """From a non-loopback peer, with the valid operator token and forwarding
    headers claiming loopback: status, headers and body equal an unknown path's."""
    headers = {
        "Authorization": f"Bearer {OPERATOR_TOKEN}",
        "X-Forwarded-For": "127.0.0.1",
        "X-Real-IP": "127.0.0.1",
    }
    r = await _request_as(prod_app, client_ip, method, path, headers)
    unknown = await _request_as(prod_app, client_ip, method, "/ops/no-such-path-887", headers)
    root_unknown = await _request_as(prod_app, client_ip, method, "/no-such-path-887", headers)
    assert r.status_code == 404
    assert _observable(r) == _observable(unknown) == _observable(root_unknown)
    assert "allow" not in r.headers and "location" not in r.headers


@pytest.mark.parametrize("client_ip", ["127.0.0.1", "::1"])
@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "OPTIONS", "PATCH"])
async def test_ops_endpoint_loopback_other_methods_are_the_unknown_404(prod_app, client_ip, method):
    """On loopback only POST/DELETE reach the gate; nothing else names the route."""
    headers = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
    r = await _request_as(prod_app, client_ip, method, OPS_MCP_PATH, headers)
    unknown = await _request_as(prod_app, client_ip, method, "/no-such-path-887", headers)
    assert r.status_code == 404 and _observable(r) == _observable(unknown)


@pytest.mark.parametrize("client_ip", ["127.0.0.1", "::1"])
async def test_ops_endpoint_loopback_delete_bad_token_is_401(prod_app, client_ip):
    r = await _request_as(prod_app, client_ip, "DELETE", OPS_MCP_PATH, {"Authorization": "x"})
    assert r.status_code == 401


# ── CLI ──────────────────────────────────────────────────────────────────────


async def _cli(argv, url, monkeypatch, token=OPERATOR_TOKEN):
    from oncofiles import ops

    monkeypatch.setenv("MCP_BEARER_TOKEN", token)
    monkeypatch.setenv("ONCOFILES_OPS_URL", f"{url}{OPS_MCP_PATH}")
    out, err = io.StringIO(), io.StringIO()
    code = await ops.run(argv, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


async def test_cli_runs_a_read_tool(live_server, monkeypatch):
    code, out, err = await _cli(
        ["curated_reocr_status", "--patient", "q1b"], live_server, monkeypatch
    )
    assert code == 0, err
    assert json.loads(out)["state"] == "none"
    assert OPERATOR_TOKEN not in out + err


async def test_cli_status_of_a_lost_job_is_none_in_the_json(live_server, monkeypatch):
    """#1067: no in-memory job of the asked kind → ``state: none`` on stdout."""
    code, out, err = await _cli(
        ["--status", "classify_scorecard", "--patient", "q1b"], live_server, monkeypatch
    )
    assert code == 0, err
    body = json.loads(out)
    assert body["state"] == "none" and body["kind"] == "classify_scorecard"


async def test_cli_list_marks_operator_tools(live_server, monkeypatch):
    code, out, _ = await _cli(["list"], live_server, monkeypatch)
    assert code == 0
    rows = dict(line.split("\t") for line in out.strip().splitlines())
    assert rows["curated_reocr"] == "operator"
    assert rows["curated_scorecard_report"] == "operator"
    assert rows["search_documents"] == "user"


async def test_cli_wrong_token_is_401(live_server, monkeypatch):
    code, out, err = await _cli(["list"], live_server, monkeypatch, token="wrong-token")
    assert code == 2
    assert "401" in err
    assert "wrong-token" not in out + err


async def test_cli_without_token_refuses(monkeypatch):
    from oncofiles import ops

    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    err = io.StringIO()
    assert await ops.run(["list"], out=io.StringIO(), err=err) == 2
    assert "MCP_BEARER_TOKEN" in err.getvalue()


async def test_cli_shares_the_server_job_registry(live_server, monkeypatch):
    """A job started through /ops lives in the server's in-memory registry:
    a second start for the same patient is refused as busy."""
    from oncofiles.tools import curated

    release = asyncio.Event()

    async def fake_targets(db, pid, document_ids, **kwargs):
        return [
            {
                "document_id": 1,
                "filename": "20270105_Synthetic_Lab_Labs_Panel.pdf",
                "category": "labs",
                "reasons": ["synthetic"],
                "unverified_facts": 0,
            }
        ]

    async def fake_job(db, pid, docs, **kwargs):
        await release.wait()

    monkeypatch.setattr(curated, "_reocr_targets", fake_targets)
    monkeypatch.setattr(curated, "_reocr_job", fake_job)
    try:
        code, out, err = await _cli(
            ["curated_reocr", "--patient", "q1b", "--json", '{"dry_run": true}'],
            live_server,
            monkeypatch,
        )
        assert code == 0, err
        assert json.loads(out)["state"] == "running"
        assert curated._reocr_jobs[PRIMARY_TEST_UUID]["state"] == "running"

        code, out, err = await _cli(
            ["curated_reocr", "--patient", "q1b", "--json", '{"dry_run": true}'],
            live_server,
            monkeypatch,
        )
        # #1415: a refusal is the isError envelope (exit 1, JSON on stderr)
        assert code == 1, out
        assert json.loads(err)["error"]["reason"] == "busy"
        # infra wrappers read the last output line: the envelope is ONE line
        assert len(err.strip().splitlines()) == 1, err

        status_argv = ["--status", "reocr", "--patient", "q1b"]
        code, out, _ = await _cli(status_argv, live_server, monkeypatch)
        assert code == 0 and json.loads(out)["state"] == "running"
    finally:
        release.set()
        job = curated._reocr_jobs.pop(PRIMARY_TEST_UUID, None) or {}
        task = job.get("task")
        if task is not None:
            await asyncio.wait_for(task, 5)


async def test_server_shutdown_never_leaves_the_sse_flag_set(live_server):
    """#1210: a test server's shutdown must not cancel later SSE answers.

    sse-starlette's ``AppStatus.should_exit`` is process-global; when it stuck
    at True every later MCP POST answer returned empty and the next client
    (the ops CLI subprocess) timed out with ``McpError``. conftest turns the
    graceful drain off for the session (which also keeps the patched
    ``Server.handle_exit`` from setting it); this pins the poller that reads
    the SIGTERM owner's ``should_exit``, the trigger seen in CI. Never call
    ``handle_exit`` here: uvicorn re-raises a captured signal at exit.
    """
    import signal

    from sse_starlette.sse import AppStatus

    assert AppStatus.enable_automatic_graceful_drain is False
    async with _client(f"{live_server}{OPS_MCP_PATH}", OPERATOR_TOKEN) as c:
        assert await c.list_tools()  # starts sse-starlette's shutdown poller
    srv = getattr(signal.getsignal(signal.SIGTERM), "__self__", None)
    assert srv is not None and hasattr(srv, "should_exit"), "uvicorn owns SIGTERM"
    srv.should_exit = True  # what the fixture's teardown does
    await asyncio.sleep(1.2)  # the poller looks every half second
    assert AppStatus.should_exit is False


def test_cli_error_line_names_the_mcp_error_code_and_message():
    """#1210: 'request failed: McpError' alone said nothing about the cause."""
    from mcp.shared.exceptions import MCPError

    from oncofiles.ops import _mcp_error_detail

    exc = MCPError(code=408, message="Timed out while waiting\nfor response.")
    assert _mcp_error_detail(exc) == " [code 408] Timed out while waiting for response."
    long = MCPError(code=-32603, message="x" * 500)
    assert len(_mcp_error_detail(long)) <= len(" [code -32603] ") + 200
    assert _mcp_error_detail(RuntimeError("boom")) == ""


async def test_cli_module_runs_as_subprocess(live_server):
    """``python -m oncofiles.ops`` end to end, as infra runs it in the container."""
    env = {
        **os.environ,
        "MCP_BEARER_TOKEN": OPERATOR_TOKEN,
        "ONCOFILES_OPS_URL": f"{live_server}{OPS_MCP_PATH}",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "oncofiles.ops",
        "list",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    # A cold interpreter importing the whole package on a busy CI runner has
    # taken over 60 s (main CI, 2026-12-06): wait longer, and never leave the
    # child behind when it does time out.
    try:
        out, err = await asyncio.wait_for(proc.communicate(), 180)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    assert proc.returncode == 0, err.decode()[-500:]
    assert "curated_reocr\toperator" in out.decode()
    assert OPERATOR_TOKEN.encode() not in out + err
