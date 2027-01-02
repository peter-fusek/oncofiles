"""Audit logging middleware — auto-logs every tool call to activity_log."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from typing import Any

from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult

from oncofiles.audit_redaction import (
    install_log_redaction,
    reset_call_secrets,
    scrub_text,
    sensitive_strings,
    set_call_secrets,
    summarize_args,
)

logger = logging.getLogger(__name__)

# Bounded set of in-flight audit tasks to prevent accumulation
_MAX_AUDIT_TASKS = 100
_AUDIT_TIMEOUT = 5.0  # seconds per audit write
_audit_tasks: set[asyncio.Task] = set()

# Tag carried by every auto row written after #663, so pre-fix rows (which all
# got the migration-029 column default) stay distinguishable from new ones.
ATTRIBUTED_TAG = '["attributed"]'

# Per-call collector of the patient ids the tool actually resolved (#663).
# The middleware installs a fresh set before `call_next`; `_resolve_patient_id`
# and `_get_patient_id` add to it. A mutable set (not a re-set ContextVar) so a
# value added inside a copied context, e.g. a task spawned by the tool, is
# still seen here.
_call_patient_ids: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "audit_call_patient_ids", default=None
)


def note_resolved_patient(patient_id: str) -> None:
    """Record that the current tool call resolved `patient_id` (no-op outside a call)."""
    bucket = _call_patient_ids.get()
    if bucket is not None and patient_id:
        bucket.add(patient_id)


def attributed_patient(resolved: set[str]) -> str:
    """The patient a tool call is logged under: the one it resolved, else none.

    Never the default or the bound patient by itself: a call that resolved no
    patient, or several different ones, is logged without a patient, as
    ``SYSTEM_NO_PATIENT`` (#791: ``''`` is a legacy column default and the
    write guard rejects it). The no-access sentinel never counts as a patient.
    """
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL, SYSTEM_NO_PATIENT

    real = {p for p in resolved if p and p not in (NO_PATIENT_ACCESS_SENTINEL, SYSTEM_NO_PATIENT)}
    return next(iter(real)) if len(real) == 1 else SYSTEM_NO_PATIENT


async def _write_audit_log(
    db,
    session_id,
    tool_name,
    input_summary,
    duration_ms,
    status,
    error_message,
    patient_id,
    auth_method="",
    caller_email_hash=None,
    client_kind="",
    key_id=None,
):
    """Write audit log entry in background — never blocks tool response."""
    from oncofiles.database._tenant import require_patient_id

    try:
        require_patient_id(patient_id, allow_system=True)
    except ValueError:
        # A bug in attribution, not a DB hiccup: never silently store the row
        # under a legacy default, and say so loudly (#791).
        logger.error("Audit log write refused for %s: missing patient_id", tool_name)
        return
    try:
        await db.db.execute(
            """
            INSERT INTO activity_log
                (session_id, agent_id, tool_name, input_summary,
                 duration_ms, status, error_message, tags, patient_id,
                 auth_method, caller_email_hash, client_kind, key_id)
            VALUES (?, 'auto', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                tool_name,
                input_summary,
                duration_ms,
                status,
                error_message,
                ATTRIBUTED_TAG,
                patient_id,
                auth_method,
                caller_email_hash,
                client_kind,
                key_id,
            ),
        )
        await db.db.commit()
    except Exception:
        logger.debug("Audit log write failed for %s", tool_name, exc_info=True)


class AuditMiddleware(Middleware):
    """Automatically logs every tool call to the activity_log table.

    Captures tool name, duration, status, and error details without
    requiring manual logging from the calling agent.
    Uses fire-and-forget to avoid blocking tool responses.

    Arguments are summarized through an allowlist (#758): only ids, slugs,
    booleans, enums and fact codes keep their value. The other values are
    also scrubbed from the stored error message and from every log record
    emitted while the call runs.
    """

    def __init__(self) -> None:
        super().__init__()
        install_log_redaction()

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, ToolResult],
    ) -> ToolResult:
        tool_name = getattr(context.message, "name", "unknown")
        start = time.perf_counter()
        status = "ok"
        error_message = None
        resolved: set[str] = set()
        bucket_token = _call_patient_ids.set(resolved)
        auth_method, caller_email_hash, client_kind = _caller_identity(context)
        key_id = _caller_key_id()
        secrets = sensitive_strings(getattr(context.message, "arguments", None), tool_name)
        secrets_token = set_call_secrets(secrets)

        try:
            result = await call_next(context)
            return result
        except Exception as e:
            status = "error"
            error_message = scrub_text(str(e), secrets)[:500]
            raise
        finally:
            _call_patient_ids.reset(bucket_token)
            reset_call_secrets(secrets_token)
            duration_ms = int((time.perf_counter() - start) * 1000)
            patient_id = attributed_patient(resolved)
            write_row, row_note = _row_verdict(
                patient_id, auth_method, caller_email_hash, key_id, status
            )

            # Fire-and-forget: audit log write runs in background
            try:
                fastmcp_ctx = context.fastmcp_context
                if write_row and fastmcp_ctx and hasattr(fastmcp_ctx, "request_context"):
                    db = fastmcp_ctx.request_context.lifespan_context.get("db")
                    if db:
                        session_id = _get_session_id(context)
                        input_summary = _summarize_input(context.message, tool_name)
                        input_summary += row_note
                        # Bounded fire-and-forget: drop oldest if at capacity
                        if len(_audit_tasks) >= _MAX_AUDIT_TASKS:
                            logger.warning(
                                "Audit task limit reached (%d), dropping oldest",
                                _MAX_AUDIT_TASKS,
                            )
                            oldest = next(iter(_audit_tasks))
                            oldest.cancel()
                            _audit_tasks.discard(oldest)

                        async def _timed_audit():
                            try:
                                await asyncio.wait_for(
                                    _write_audit_log(
                                        db,
                                        session_id,
                                        tool_name,
                                        input_summary,
                                        duration_ms,
                                        status,
                                        error_message,
                                        patient_id,
                                        auth_method,
                                        caller_email_hash,
                                        client_kind,
                                        key_id,
                                    ),
                                    timeout=_AUDIT_TIMEOUT,
                                )
                            except TimeoutError:
                                logger.debug("Audit write timed out for %s", tool_name)

                        task = asyncio.create_task(_timed_audit())
                        _audit_tasks.add(task)
                        task.add_done_callback(_audit_tasks.discard)
            except Exception:
                logger.debug("Audit log dispatch failed for %s", tool_name, exc_info=True)


def _caller_identity(context: MiddlewareContext[Any]) -> tuple[str, str | None, str]:
    """(auth_method, keyed hash of the OAuth email, client kind) for the call (#590/#604/#709).

    Read before the tool runs: verify_token set these ContextVars for this
    request. The email itself is never stored — only
    ``secrets_keys.caller_email_hash`` (HMAC with a purpose-bound key).
    """
    try:
        from oncofiles.persistent_oauth import (
            _verified_caller_email,
            caller_auth_method,
            caller_client_kind,
        )
        from oncofiles.secrets_keys import caller_email_hash

        transport = ""
        fastmcp_ctx = context.fastmcp_context
        if fastmcp_ctx and hasattr(fastmcp_ctx, "request_context"):
            lifespan = fastmcp_ctx.request_context.lifespan_context
            transport = lifespan.get("transport", "") if isinstance(lifespan, dict) else ""
        return (
            caller_auth_method(transport),
            caller_email_hash(_verified_caller_email.get()),
            caller_client_kind(transport),
        )
    except Exception:
        logger.debug("Audit caller identity failed", exc_info=True)
        return "", None, ""


# the operator's own ways in (the static token, stdio): always logged
_OPERATOR_AUTH = frozenset({"static_bearer", "stdio"})


def _row_verdict(patient_id, auth_method, caller_email_hash, key_id, status) -> tuple[bool, str]:
    """``(store the row, note for it)``: only a call without a record is ever
    left out, once its caller has used up the day's log rows
    (``write_limits.log_row``)."""
    from oncofiles import write_limits
    from oncofiles.constants import SYSTEM_NO_PATIENT

    if patient_id != SYSTEM_NO_PATIENT or auth_method in _OPERATOR_AUTH:
        return True, ""
    caller = caller_email_hash or key_id or _token_digest() or auth_method or ""
    return write_limits.log_row(caller, failed=status != "ok")


def _token_digest() -> str | None:
    """A digest of the call's own token, for callers without an account."""
    try:
        from fastmcp.server.dependencies import get_access_token

        from oncofiles.persistent_oauth import token_digest

        token = get_access_token()
        return token_digest(token.token) if token and token.token else None
    except Exception:
        return None


def _caller_key_id() -> str | None:
    """The public id of the call's builder key (#1386), never the key; else None."""
    try:
        from oncofiles.persistent_oauth import builder_key_for_caller

        key = builder_key_for_caller()
        return key.key_id if key is not None else None
    except Exception:
        return None


def _get_session_id(context: MiddlewareContext[Any]) -> str:
    """Extract a session identifier from the context."""
    # Use timestamp-based session ID (MCP doesn't provide one)
    ts = context.timestamp.strftime("%Y%m%d-%H%M")
    return f"auto-{ts}"


def _summarize_input(message: Any, tool_name: str = "") -> str:
    """Allowlisted summary of the tool input arguments (#758).

    One renderer for every tool, the session-diary tools (#755) included:
    only ids, slugs, booleans, enums and fact codes keep their value, so
    diary free text (title, content, search text, tags) never reaches
    activity_log. ``tool_name`` selects per-tool always-redacted keys
    (``audit_redaction.TOOL_REDACTED_KEYS``, e.g. ``erase_patient``'s slug).
    """
    try:
        return summarize_args(getattr(message, "arguments", None), tool_name)
    except Exception:
        return ""
