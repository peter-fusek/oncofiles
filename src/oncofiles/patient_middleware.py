"""Patient resolution middleware — resolves bearer token to patient_id per request.

Uses a Python contextvars.ContextVar to propagate the resolved patient_id
to tool functions without modifying the shared lifespan context.
Also enforces per-token rate limiting to prevent API abuse (#147).
Includes request correlation IDs for cross-system debugging (OF-4).
"""

from __future__ import annotations

import contextvars
import logging
import time
import uuid
from typing import Any

from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

logger = logging.getLogger(__name__)

# Per-request patient_id — set by middleware, read by _get_patient_id()
_current_patient_id: contextvars.ContextVar[str] = contextvars.ContextVar("patient_id", default="")

# Per-request correlation ID (OF-4) — set by middleware, included in logs
_current_request_id: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="")

# Name of the MCP tool being called (#1173): the viewer gate grants a patient
# shared read-only only to tools in sharing.VIEWER_TOOLS. Empty outside a
# tool call (in-process calls, tests): never a viewer tool, so fail closed.
_current_tool_name: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_tool_name", default=""
)

# Per-token rate limiting: {token_prefix: [timestamps]} — prevents credit depletion
_tool_call_times: dict[str, list[float]] = {}
_TOOL_RATE_LIMIT = 120  # max tool calls per minute per token
_TOOL_RATE_WINDOW = 60  # 1 minute window


def get_current_patient_id() -> str:
    """Get the patient_id for the current request. Thread/task-safe."""
    return _current_patient_id.get()


def get_current_tool_name() -> str:
    """The MCP tool of the current call ('' outside a tool call)."""
    return _current_tool_name.get()


def viewer_tool_allowed() -> bool:
    """True when the current tool may act on a patient shared read-only (#1173)."""
    from oncofiles.sharing import VIEWER_TOOLS

    return _current_tool_name.get() in VIEWER_TOOLS


def builder_key_refusal(tool: str | None = None) -> str | None:
    """#1386: the refusal code for the current call under a builder key, or
    None (no key, or the tool is in the key's scope). ``tool`` defaults to the
    current tool; an empty tool name is refused (fail closed)."""
    from oncofiles import builder_keys
    from oncofiles.persistent_oauth import builder_key_for_caller

    key = builder_key_for_caller()
    if key is None:
        return None
    name = _current_tool_name.get() if tool is None else tool
    return builder_keys.tool_refusal(key, name or "")


def _caller_bucket() -> str | None:
    """``caller:<keyed hash prefix>`` of the OAuth-bound account, else None."""
    try:
        from oncofiles.persistent_oauth import _verified_caller_email
        from oncofiles.secrets_keys import caller_email_hash

        email = (_verified_caller_email.get() or "").strip()
        if not email:
            return None
        digest = caller_email_hash(email)
        return f"caller:{digest[:16]}" if digest else None
    except Exception:
        return None


def get_current_request_id() -> str:
    """Get the request correlation ID for the current request. Thread/task-safe."""
    return _current_request_id.get()


def generate_request_id() -> str:
    """Generate a short unique request ID."""
    return uuid.uuid4().hex[:12]


class PatientResolutionMiddleware(Middleware):
    """Resolve bearer token → patient_id for every MCP tool call.

    Resolution order:
    1. patient_tokens table (SHA-256 hash of bearer token)
    2. Default patient from DB (first active patient)
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, ToolResult],
    ) -> ToolResult:
        patient_id = ""  # will be resolved below
        token_key = "default"  # for rate limiting

        try:
            fastmcp_ctx = context.fastmcp_context
            if fastmcp_ctx and hasattr(fastmcp_ctx, "request_context"):
                db = fastmcp_ctx.request_context.lifespan_context.get("db")
                if db:
                    # Primary: read patient_id set by verify_token in PersistentOAuthProvider (#290)
                    from oncofiles.persistent_oauth import _verified_patient_id

                    verified = _verified_patient_id.get()
                    if verified:
                        patient_id = verified
                        token_key = f"verified:{patient_id[:8]}"
                        # #1173: an OAuth caller gets a bucket of their own
                        # (keyed hash of the bound account), so a read-only
                        # viewer bound to the same patient never shares, nor
                        # starves, the owner's 120/min. Bearer and stdio keep
                        # the patient key.
                        token_key = _caller_bucket() or token_key
                    else:
                        # Fallback: stdio transport (dev/Claude Desktop) — no token expected
                        transport = fastmcp_ctx.request_context.lifespan_context.get(
                            "transport", ""
                        )
                        if transport == "stdio":
                            patient_id = await db.resolve_default_patient()
                        else:
                            # HTTP transport without verified patient — refuse fallback
                            logger.warning(
                                "HTTP request without verified patient — "
                                "tools will return empty results"
                            )
        except Exception:
            logger.warning("Patient resolution failed, defaulting to empty", exc_info=True)

        # #1386: one bucket per builder key (never the patient's or another key's)
        key_refusal = None
        message = getattr(context, "message", None)
        called_tool = str(getattr(message, "name", "") or "")
        try:
            from oncofiles.persistent_oauth import builder_key_for_caller

            builder_key = builder_key_for_caller()
            if builder_key is not None:
                token_key = f"key:{builder_key.key_id}"
                key_refusal = builder_key_refusal(called_tool)
        except Exception:
            logger.warning("builder key gate failed, refusing the call", exc_info=True)
            key_refusal = "key_scope_insufficient"

        # Rate limit: prevent token abuse / credit depletion (#147)
        now = time.time()
        if token_key not in _tool_call_times:
            _tool_call_times[token_key] = []
        calls = _tool_call_times[token_key]
        _tool_call_times[token_key] = [t for t in calls if now - t < _TOOL_RATE_WINDOW]
        if len(_tool_call_times[token_key]) >= _TOOL_RATE_LIMIT:
            logger.warning(
                "Rate limit exceeded for token %s... (%d/%d)",
                token_key[:8],
                len(calls),
                _TOOL_RATE_LIMIT,
            )
            return ToolResult(
                content=f"Rate limit exceeded ({_TOOL_RATE_LIMIT} calls/min). Try again shortly."
            )
        _tool_call_times[token_key].append(now)

        # #1386: a builder key outside its scope, or any review tool: refused
        # before the tool runs (nothing is read or written).
        if key_refusal is not None:
            from oncofiles import builder_keys

            logger.info("builder key call refused: %s", key_refusal)
            return ToolResult(content=builder_keys.refusal_payload(key_refusal))

        # #1173: the bound patient is one the caller may only VIEW → only the
        # read-only viewer tools get it; any other tool sees no patient (the
        # sentinel), so a write tool can never act on it through the binding.
        viewer_member = None
        try:
            from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
            from oncofiles.persistent_oauth import viewer_grants_for_caller
            from oncofiles.sharing import VIEWER_TOOLS

            viewer_member = viewer_grants_for_caller().get(patient_id) if patient_id else None
            if viewer_member is not None and called_tool not in VIEWER_TOOLS:
                patient_id = NO_PATIENT_ACCESS_SENTINEL
                viewer_member = None
        except Exception:
            logger.warning("viewer gate failed, refusing the patient", exc_info=True)
            patient_id = ""
            viewer_member = None
        if viewer_member is not None:
            try:
                from oncofiles import sharing

                db = context.fastmcp_context.request_context.lifespan_context.get("db")
                if db is not None:
                    await sharing.note_used(db, viewer_member)
            except Exception:
                logger.debug("viewer last-used update skipped", exc_info=True)

        # Set contextvars for this request (patient_id + correlation ID)
        request_id = generate_request_id()
        ctx_token = _current_patient_id.set(patient_id)
        req_id_token = _current_request_id.set(request_id)
        tool_token = _current_tool_name.set(called_tool)
        tool_name = getattr(context, "tool_name", "unknown")
        logger.info(
            "[req:%s] tool=%s patient=%s",
            request_id,
            tool_name,
            patient_id,
        )
        try:
            return await call_next(context)
        finally:
            _current_patient_id.reset(ctx_token)
            _current_request_id.reset(req_id_token)
            _current_tool_name.reset(tool_token)
