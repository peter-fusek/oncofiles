"""The play cell: an anonymous, read-only demo MCP (#1386 stage 1).

A separate process of the same image, started with ``ONCOFILES_CELL=play``
(``oncofiles-play``, or ``oncofiles-mcp``, whose ``server.main`` hands over
here before anything starts). It serves ONE invented patient from a SQLite
file built by ``python -m oncofiles.demo_seed --db <path>`` and holds nothing
else:

* **Boot guard** (``cells.boot_guard``): refuses to start while any production
  secret or setting is in the environment, checked before and again after the
  imports (``oncofiles.config`` reads ``.env``), and without ``PLAY_DB_PATH``.
* **Read-only DB**: ``Database.connect_read_only`` (``mode=ro&immutable=1`` +
  ``query_only``). At start the file must hold exactly one patient and no row
  in any credential / grant table (``cells.PLAY_EMPTY_TABLES``), else no start.
* **Fixed scope**: every tool call runs inside ``chat.scope.chat_scope(pid)``
  (the chat's one-patient scope, no admin bypass): no slug or the demo slug
  resolves to the demo patient, any other slug gets the ordinary
  "Patient not found or access denied" error.
* **Anonymous**: no auth provider, so ``initialize``, ``tools/list`` and
  ``tools/call`` need no credential. Production keeps its 401 on anonymous
  ``initialize`` (``mcp_anon``); only this process answers it.
* **Same tool list as production's user surface** (operator tools hidden, the
  same titles, hints and schemas), so an artifact built on the demo moves to
  real data by changing only URL and auth. Only ``cells.PLAY_READ_TOOLS``
  answer; every other user tool answers ``demo_read_only`` before any DB call.
* **Nothing in the background**: no audit middleware (its INSERT cannot run on
  a read-only DB), no patient middleware, no scheduler, no curated loop, no
  lifespan loops, no Drive / Gmail / Calendar / Files API / model / mail
  client. The lifespan context holds only the DB.
* **HTTP**: only ``/mcp`` and ``/health``; any other path is a plain 404
  before the rate limiter. Own anonymous ``mcp`` buckets
  (``play_rate_config``), ``/health`` minimal and contract-compatible.

Infra (a second container, host, network, no egress) is a proposal in
``docs/ops/play_cell.md``; the macmini session owns it.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from oncofiles import cells

logger = logging.getLogger(__name__)

PLAY_PATIENT_KEY = "play_patient_id"
PLAY_ROUTES: frozenset[str] = frozenset({"/mcp", "/health"})
DEMO_READ_ONLY = "demo_read_only"

PLAY_INSTRUCTIONS = """\
Oncofiles demo: a read-only copy of ONE invented patient (all names, values and \
dates are made up, dated 2027 or later). It answers the same read tools as the \
real Oncofiles connector (patient_overview, fact_series, timeline, \
dashboard_feed, search_documents, document_detail, …), so a tool built here \
works on real data by changing only the server URL and signing in.

Every value carries its source (document, page, evidence, stable fact id, \
verification). Write tools are listed but answer `demo_read_only`. There is no \
sign-in, nothing is stored and nothing is interpreted: Oncofiles returns facts \
with their source, never medical advice.\
"""

# The same tool modules production registers (server.py), so the listed user
# surface is identical; only the answers differ.
_TOOL_MODULES = (
    "documents",
    "analysis",
    "conversations",
    "agent_state",
    "treatment",
    "research",
    "activity",
    "gdrive",
    "curated",
    "enhance_tools",
    "clinical",
    "clinical_records",
    "clinical_facts",
    "fact_review",
    "fhir",
    "lab_trends",
    "export",
    "naming",
    "patient",
    "hygiene",
    "db_query",
    "prompt_log",
    "integrations",
    "outreach",
    "care_workspace",
    "exercises",
    "exercise_extract",
    "visit_brief",
    "genetics",
    "exercise_videos",
    "artifacts",
    "assistant_rows",
    "health_facts",
)


def demo_read_only_result(tool: str):
    """The answer of every listed tool the demo does not run.

    TODO(#1391): move into the ``mcp_errors`` envelope (code DEMO_READ_ONLY)
    once it is on main."""
    from fastmcp.tools import ToolResult
    from mcp.types import TextContent

    body = {
        "error": DEMO_READ_ONLY,
        "message": (
            "This is the read-only Oncofiles demo: this tool works only with a "
            "signed-in connector on real data."
        ),
        "tool": tool,
    }
    return ToolResult(content=[TextContent(type="text", text=json.dumps(body))], is_error=True)


def _play_middleware_cls():
    from fastmcp.server.middleware.middleware import Middleware

    class PlayCallMiddleware(Middleware):
        """Runs an allowed read tool in the demo patient's fixed scope; every
        other listed tool answers ``demo_read_only`` before any DB call; any
        unlisted name is an unknown tool."""

        async def on_call_tool(self, context, call_next):
            from fastmcp.exceptions import NotFoundError

            from oncofiles.chat.scope import chat_scope
            from oncofiles.patient_middleware import _current_tool_name
            from oncofiles.tool_surface import USER_TOOLS

            name = str(getattr(context.message, "name", "") or "")
            if name not in USER_TOOLS:
                raise NotFoundError(f"Unknown tool: {name!r}")
            if name not in cells.PLAY_READ_TOOLS:
                logger.info("play: tool=%s result=%s", name, DEMO_READ_ONLY)
                return demo_read_only_result(name)
            lifespan = context.fastmcp_context.request_context.lifespan_context
            pid = lifespan[PLAY_PATIENT_KEY]
            tool_token = _current_tool_name.set(name)
            try:
                with chat_scope(pid):
                    result = await call_next(context)
            finally:
                _current_tool_name.reset(tool_token)
            logger.info("play: tool=%s result=%s", name, "error" if result.is_error else "ok")
            return result

    return PlayCallMiddleware


def _play_transform_cls():
    from fastmcp.server.transforms import Transform

    from oncofiles.tool_surface import USER_TOOLS, with_meta

    class PlaySurfaceTransform(Transform):
        """The production user surface on every request (HTTP or not): operator
        and unclassified tools are never listed nor resolved."""

        async def list_tools(self, tools):
            return [with_meta(t) for t in tools if t.name in USER_TOOLS]

        async def get_tool(self, name, call_next, *, version=None):
            if name not in USER_TOOLS:
                return None
            tool = await call_next(name, version=version)
            return None if tool is None else with_meta(tool)

    return PlaySurfaceTransform


async def verify_play_db(db) -> str:
    """The one demo patient's id; refuses a DB with any other shape."""
    async with db.db.execute("SELECT patient_id, is_active FROM patients") as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    if len(rows) != 1 or not rows[0][1]:
        raise cells.CellConfigError(
            f"the play DB must hold exactly one active patient, found {len(rows)} "
            "(code: play_db_patients)"
        )
    async with db.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        tables = {r[0] for r in await cur.fetchall()}
    for table in cells.PLAY_EMPTY_TABLES:
        if table not in tables:
            continue
        async with db.db.execute(f"SELECT COUNT(*) FROM {table}") as cur:  # noqa: S608
            count = (await cur.fetchone())[0]
        if count:
            raise cells.CellConfigError(
                f"the play DB holds rows in {table} (code: play_db_credentials)"
            )
    return str(rows[0][0])


@asynccontextmanager
async def play_lifespan(_server) -> AsyncIterator[dict[str, Any]]:
    """Open the play DB read-only and pin its one patient. Starts nothing."""
    from oncofiles import patient_context
    from oncofiles.database import Database

    path = cells.boot_guard()
    db = Database(path)
    await db.connect_read_only()
    try:
        pid = await verify_play_db(db)
        await patient_context.load_from_db(db.db, pid)
        logger.info("play: cell ready (one patient, read-only DB)")
        yield {"db": db, "transport": "play", PLAY_PATIENT_KEY: pid}
    finally:
        await db.close()


def build_play_mcp():
    """A FastMCP instance for the play cell (never the production ``mcp``)."""
    import importlib

    from fastmcp import FastMCP
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from oncofiles.tool_annotations import ToolAnnotationTransform

    class _PlayMCP(FastMCP):
        def tool(self, name_or_fn=None, **kwargs):
            # the same registration rule as production (#1256): no output schema
            kwargs.setdefault("output_schema", None)
            return super().tool(name_or_fn, **kwargs)

    play = _PlayMCP("Oncofiles demo", instructions=PLAY_INSTRUCTIONS, lifespan=play_lifespan)
    for module_name in _TOOL_MODULES:
        importlib.import_module(f"oncofiles.tools.{module_name}").register(play)
    play.add_transform(ToolAnnotationTransform())
    play.add_transform(_play_transform_cls()())
    play.add_middleware(_play_middleware_cls()())

    @play.custom_route("/health", methods=["GET"])
    async def health(_request: Request) -> JSONResponse:
        """Liveness only, no DB: the production contract's keys
        (``status``, ``version``, ``commit``, ``curated_run_active``) + ``cell``."""
        from oncofiles.config import VERSION

        result: dict[str, Any] = {"status": "ok", "version": VERSION, "cell": cells.PLAY}
        commit = (os.environ.get("ONCOFILES_GIT_SHA") or "")[:7]
        if commit:
            result["commit"] = commit
        result["curated_run_active"] = False
        return JSONResponse(result)

    return play


def build_play_app():
    """The play cell's ASGI app: ``/mcp`` + ``/health`` only."""
    from starlette.routing import Route

    play = build_play_mcp()
    app = play.http_app(transport="streamable-http", stateless_http=True)
    app.router.routes = [
        r for r in app.router.routes if isinstance(r, Route) and r.path in PLAY_ROUTES
    ]
    return app


# ── HTTP layers ──────────────────────────────────────────────────────────────

# JSON only: no page, no external host (pinned in tests/test_csp_external_hosts.py)
PLAY_CSP = "default-src 'none'; frame-ancestors 'none'"
PLAY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"content-security-policy", PLAY_CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-robots-tag", b"noindex, nofollow"),
    (b"cache-control", b"no-store"),
)


class PlayPathGate:
    """Outermost: any path but ``/mcp`` and ``/health`` is a plain 404, before
    the rate limiter (so no other route class or its code is ever reached),
    and every answer carries the demo's fixed headers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http" or scope.get("path") not in PLAY_ROUTES:
            if scope["type"] == "http":
                body = b'{"error":"not_found"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 404,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            *PLAY_HEADERS,
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                headers.extend((k, v) for k, v in PLAY_HEADERS if k not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


# Anonymous buckets of the demo's own ``mcp`` class: every caller is keyed by
# IP only (``ip_only``: no Authorization header or cookie is ever looked at)
# and never trusted. Runtime env PLAY_RATE_LIMIT_* overrides the defaults.
PLAY_MCP_PER_MIN = 30
PLAY_MCP_BURST = 15
PLAY_MCP_GLOBAL_PER_MIN = 300
PLAY_MCP_GLOBAL_BURST = 100
PLAY_MCP_MAX_BODY_BYTES = 64 * 1024
PLAY_MCP_CONCURRENCY = 2


def play_rate_config():
    from dataclasses import replace

    from oncofiles.ratelimit import MCP, ClassLimits, Limit, RateLimitConfig, _env_num

    base = RateLimitConfig.from_env(static_bearer="")
    glob = Limit(
        _env_num("PLAY_RATE_LIMIT_GLOBAL_PER_MIN", PLAY_MCP_GLOBAL_PER_MIN),
        _env_num("PLAY_RATE_LIMIT_GLOBAL_BURST", PLAY_MCP_GLOBAL_BURST),
    )
    classes = dict(base.classes)
    classes[MCP] = ClassLimits(
        principal=Limit(
            _env_num("PLAY_RATE_LIMIT_PER_MIN", PLAY_MCP_PER_MIN),
            _env_num("PLAY_RATE_LIMIT_BURST", PLAY_MCP_BURST),
        ),
        global_=glob,
        anon_global=glob,
        max_body_bytes=PLAY_MCP_MAX_BODY_BYTES,
    )
    return replace(
        base,
        enabled=True,
        classes=classes,
        static_bearer="",
        ip_only=True,
        mcp_concurrency=PLAY_MCP_CONCURRENCY,
    )


def build_play_stack():
    """What ``main`` serves: path gate + headers, then the demo's own rate
    limiter, then the play app."""
    from oncofiles.ratelimit import RateLimitMiddleware

    return PlayPathGate(RateLimitMiddleware(build_play_app(), config=play_rate_config()))


def _setup_logging() -> None:
    from oncofiles.app_log import attach_access_log_filter, attach_redaction

    fmt = '{"time":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}'
    logging.basicConfig(level=logging.INFO, format=fmt, stream=sys.stderr, force=True)
    for handler in logging.getLogger().handlers:
        attach_redaction(handler)
    attach_access_log_filter()


def main() -> None:
    """Start the play cell. Refuses (exit code 2, names only) on a bad env."""
    try:
        cells.boot_guard()  # before any oncofiles import reads env or .env
    except cells.CellConfigError as exc:
        print(f"oncofiles play: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    import uvicorn

    stack = build_play_stack()
    try:
        cells.boot_guard()  # again: config's load_dotenv may have added names
    except cells.CellConfigError as exc:
        print(f"oncofiles play: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    _setup_logging()
    host = os.environ.get("MCP_HOST", "0.0.0.0")  # noqa: S104 (container port)
    port = int(os.environ.get("MCP_PORT", os.environ.get("PORT", "8000")))
    uvicorn.run(
        stack,
        host=host,
        port=port,
        timeout_keep_alive=30,
        limit_concurrency=50,
        server_header=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
