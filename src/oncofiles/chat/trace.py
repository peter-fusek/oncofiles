"""The steps of one chat turn, collected for the encrypted owner-only trace (#1049).

The chat core opens a :class:`TurnTrace` per turn (only while
``CHAT_TRACE_MODE=owner``, see :mod:`oncofiles.chat_trace`) and records into it
through :func:`record`, which is a no-op outside a traced turn. The trace holds
what the code-only log line cannot show (why a turn failed): the route, each
tool call with the model's normalised arguments WITH values, result sizes and
truncation marks, each model call (budget, finish reason, tokens, seconds,
lane wait, the prompt size and the raw reply capped at ``REPLY_MAX_CHARS``),
the grounding check with its offending tokens, the cited ids and the end
state. Never a full prompt and never a full tool result.

Nothing here logs or stores: :mod:`oncofiles.chat_trace` bounds the dict to
``MAX_TRACE_BYTES`` and seals it per patient. The collected values never reach
a logger (the AST lock over ``chat/`` holds).
"""

from __future__ import annotations

import json
import time
import uuid
from contextvars import ContextVar
from typing import Any

TRACE_VERSION = 1
REPLY_MAX_CHARS = 2_000  # raw model reply kept per call
ARG_VALUE_MAX_CHARS = 200  # one tool argument value
ARG_KEYS_MAX = 12
TOKENS_MAX = 20  # ungrounded tokens kept per check
TOKEN_MAX_CHARS = 40
STEPS_MAX = 40
MAX_TRACE_BYTES = 16_000  # the serialised trace, before encryption

_current: ContextVar[TurnTrace | None] = ContextVar("oncofiles_chat_trace", default=None)


class TurnTrace:
    """One turn's steps; ``trace_id`` is the random id of the done event."""

    def __init__(self) -> None:
        self.trace_id = str(uuid.uuid4())
        self.t0 = time.monotonic()
        self.steps: list[dict] = []
        self.dropped = 0
        self.summary: dict[str, Any] = {}

    def add(self, kind: str, data: dict) -> None:
        if len(self.steps) >= STEPS_MAX:
            self.dropped += 1
            return
        self.steps.append({"kind": kind, "t": round(time.monotonic() - self.t0, 2), **data})

    def as_dict(self) -> dict:
        out = {
            "version": TRACE_VERSION,
            "trace_id": self.trace_id,
            **self.summary,
            "steps": self.steps,
        }
        if self.dropped:
            out["steps_dropped"] = self.dropped
        return out


def start() -> TurnTrace:
    """Open a trace for the current task's turn (the caller resets the token)."""
    trace = TurnTrace()
    _current.set(trace)
    return trace


def current() -> TurnTrace | None:
    return _current.get()


def record(kind: str, **data) -> None:
    """Add one step to the current turn's trace; nothing outside a traced turn."""
    trace = _current.get()
    if trace is not None:
        trace.add(kind, data)


def summarize(**data) -> None:
    """Set top-level fields (route, result, citations, error, …) of the trace."""
    trace = _current.get()
    if trace is not None:
        trace.summary.update(data)


# ── bounded values ──


def cap(text: Any, limit: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= limit else text[:limit] + "…"


def clean_args(args: Any) -> dict:
    """The model's (normalised) tool arguments with their values, each capped."""
    if not isinstance(args, dict):
        return {"_type": type(args).__name__}
    out: dict[str, Any] = {}
    for key in sorted(k for k in args if isinstance(k, str))[:ARG_KEYS_MAX]:
        value = args[key]
        if isinstance(value, bool | int | float) or value is None:
            out[cap(key, 40)] = value
        else:
            raw = value if isinstance(value, str) else json.dumps(value, default=str)
            out[cap(key, 40)] = cap(raw, ARG_VALUE_MAX_CHARS)
    return out


def tokens(items: Any) -> list[str]:
    return [cap(t, TOKEN_MAX_CHARS) for t in list(items or [])[:TOKENS_MAX]]


def _size(obj: dict) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str).encode())


def bounded(trace: dict, limit: int = MAX_TRACE_BYTES) -> dict:
    """The trace within ``limit`` bytes of JSON: replies are cut shorter first,
    then the middle steps are dropped (``steps_dropped`` counts them)."""
    out = json.loads(json.dumps(trace, ensure_ascii=False, default=str))
    if _size(out) <= limit:
        return out
    for reply_cap in (500, 120, 0):
        for step in out.get("steps", []):
            if "reply" in step:
                step["reply"] = cap(step["reply"], reply_cap) if reply_cap else ""
                step["reply_cut"] = True
        if _size(out) <= limit:
            return out
    steps = out.get("steps", [])
    while steps and _size(out) > limit:
        steps.pop(len(steps) // 2)
        out["steps_dropped"] = int(out.get("steps_dropped", 0)) + 1
    if _size(out) > limit:  # top-level fields alone too large: keep only codes
        out = {k: v for k, v in out.items() if k in ("version", "trace_id", "result", "error")}
        out["oversize"] = True
    return out
