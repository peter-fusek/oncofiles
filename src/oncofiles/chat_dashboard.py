"""The dashboard adapter of the chat core (#1023).

``POST /api/chat`` and ``GET /api/chat/suggestions`` live in ``server``; this
module holds what they need beyond the #867 ACL helpers, so the server module
stays thin:

* ``enabled()``: the runtime flag ``CHAT_ENABLED`` (default false). While it
  is false both routes raise the app's unknown-path 404 before anything else
  (``hidden_routes.unknown_path``) and ``/api/patients`` says
  ``chat_enabled: false``, so the dashboard hides the Chat section.
* ``available_to(email)`` (#1026): the flag AND the go-live allowlist
  ``CHAT_ALLOWED_EMAILS`` (runtime env, comma list; empty = everyone the
  caregiver ACL admits). An unlisted caller, no session and the operator
  bearer get the unknown-path 404 on every chat route, as with the flag off.
* ``TurnLimiter``: sliding-window turn limits per principal (the keyed hash of
  the session e-mail, never the address) and per client IP (``ratelimit``'s
  ``client_ip`` with ``TRUSTED_PROXIES``), per minute and per hour, each
  configurable by runtime env (``CHAT_TURNS_PER_MIN`` / ``_PER_HOUR``,
  ``CHAT_IP_TURNS_PER_MIN`` / ``_PER_HOUR``; ``0`` switches that window off).
  In memory, bounded, nothing is consumed by a refused turn.
* ``stream()``: the NDJSON framing of ``chat.core.answer`` (one JSON object
  per line, ``{"type": …, "data": …}``). The response carries the core's
  events plus the adapter's ``heartbeat`` lines and ETA fields (#1026, counts
  and codes only); the one log line per turn carries event counts and an error code,
  never a question, an answer, a tool result or a citation.
* ``suggestions()``: three to five suggested questions (SK + EN) built from the
  patient's own data without any model call: the most recently measured lab
  codes, a trend when a code has several values, the next planned date when
  one exists, the last report, an overview question.

* ``plan_turn()`` / ``stream()`` keep the conversation in the encrypted chat
  history (#1022, ``oncofiles.chat_history``): with a key configured the
  server reads the recent turns of ``conversation_id`` (this patient only; a
  foreign, unknown or trashed id is "not found", the same 404 as a foreign
  patient) and ignores the client's copy of the history; after ``done`` it
  stores the question and the answer (channel ``dashboard``, citations as
  document ids + pages, grounding counts, model, keyed caller hash) and the
  ``done`` event carries ``conversation_id``. Without a key nothing is stored,
  the client's bounded turns are used as before and ``done`` says
  ``conversation_id: null``. A storage failure never breaks the answer; it is
  counted (``history_counters()``) and logged as a code.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

from oncofiles import config

logger = logging.getLogger(__name__)

MEDIA_TYPE = "application/x-ndjson"
MAX_BODY_BYTES = 32 * 1024  # also the rate limiter's cap for /api/chat
LANGS = ("sk", "en")
MIN_SUGGESTIONS = 3
MAX_SUGGESTIONS = 5
MAX_KEYS = 10_000

DEFAULT_TURNS_PER_MIN = 6
DEFAULT_TURNS_PER_HOUR = 60
DEFAULT_IP_TURNS_PER_MIN = 12
DEFAULT_IP_TURNS_PER_HOUR = 120

# #1022: the server-side history of a conversation (``plan_turn`` reads it,
# ``stream`` writes the turn after ``done``). Messages read back per turn:
HISTORY_READ_MESSAGES = 40
CHANNEL = "dashboard"
# The conversation list and one conversation for rendering.
LIST_LIMIT = 50
RENDER_MESSAGES = 200

# In-memory counters of the history seam since process start (codes only).
_history_counters: Counter[str] = Counter()

STREAM_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Accel-Buffering": "no",
}


def enabled() -> bool:
    """The runtime flag, read at call time (tests patch ``config.CHAT_ENABLED``)."""
    return bool(config.CHAT_ENABLED)


# ── #1026: the chat for the listed callers only (go-live allowlist) ──


def allowed_emails() -> list[str]:
    """``CHAT_ALLOWED_EMAILS`` (runtime env, comma list), read at call time.
    Empty = no allowlist: every caregiver (the ACL decides) may use the chat."""
    raw = os.environ.get("CHAT_ALLOWED_EMAILS", "")
    return [e.strip() for e in raw.split(",") if e.strip()]


def caller_allowed(email: str | None) -> bool:
    """True when no allowlist is set, or when ``email`` (a verified dashboard
    session e-mail; None for the operator bearer or no session) is listed.
    Compared by the sign-in matching rule of the caregiver check
    (``persistent_oauth._email_matches_caregiver``: case-insensitive, Gmail by
    its canonical form), so one rule decides who a caller is."""
    listed = allowed_emails()
    if not listed:
        return True
    if not email:
        return False
    from oncofiles.persistent_oauth import _email_matches_caregiver

    return _email_matches_caregiver(email, ",".join(listed))


def available_to(email: str | None) -> bool:
    """The chat exists for this caller: the flag is on and the allowlist (when
    set) lists them. Otherwise every chat route is the unknown-path 404."""
    return enabled() and caller_allowed(email)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("chat: ignoring non-integer %s", name)
        return default
    return value if value >= 0 else default


def principal_key(email: str) -> str:
    """A non-reversible in-memory key for the limiter (never the address)."""
    return "p:" + hashlib.sha256(email.strip().lower().encode()).hexdigest()[:24]


def live_answer() -> bool:
    """``CHAT_LIVE_ANSWER=true`` (runtime env, default off, #1747): the answer
    is shown sentence by sentence while it is written."""
    return os.environ.get("CHAT_LIVE_ANSWER", "").strip().lower() == "true"


class TurnLimiter:
    """Sliding windows per key: a minute and an hour."""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def reset(self) -> None:
        self._hits.clear()

    @staticmethod
    def limits() -> dict[str, tuple[int, int]]:
        return {
            "principal": (
                _env_int("CHAT_TURNS_PER_MIN", DEFAULT_TURNS_PER_MIN),
                _env_int("CHAT_TURNS_PER_HOUR", DEFAULT_TURNS_PER_HOUR),
            ),
            "ip": (
                _env_int("CHAT_IP_TURNS_PER_MIN", DEFAULT_IP_TURNS_PER_MIN),
                _env_int("CHAT_IP_TURNS_PER_HOUR", DEFAULT_IP_TURNS_PER_HOUR),
            ),
        }

    def _wait(self, key: str, per_min: int, per_hour: int, now: float) -> float:
        hits = self._hits.get(key)
        if not hits:
            return 0.0
        while hits and now - hits[0] >= 3600:
            hits.popleft()
        wait = 0.0
        if per_hour and len(hits) >= per_hour:
            wait = max(wait, 3600 - (now - hits[-per_hour]))
        recent = [t for t in hits if now - t < 60]
        if per_min and len(recent) >= per_min:
            wait = max(wait, 60 - (now - recent[-per_min]))
        return wait

    def take(self, principal: str, ip: str) -> float:
        """0 when the turn is allowed (and counted), else seconds to wait."""
        now = self.clock()
        lim = self.limits()
        keys = [(principal, *lim["principal"]), ("ip:" + ip, *lim["ip"])]
        wait = max(self._wait(k, m, h, now) for k, m, h in keys)
        if wait > 0:
            return wait
        for key, _m, _h in keys:
            hits = self._hits.setdefault(key, deque())
            hits.append(now)
            self._hits.move_to_end(key)
            while len(self._hits) > MAX_KEYS:
                self._hits.popitem(last=False)
        return 0.0


limiter = TurnLimiter()


def client_ip(scope) -> str:
    """The client address the rate limiter uses (``TRUSTED_PROXIES`` only)."""
    from oncofiles import ratelimit

    nets, names = ratelimit.trusted_proxies_from_env()
    # The middleware already counted this request's X-Forwarded-For handling.
    return ratelimit.client_ip(scope, nets, names, count=False)


def frame(event_type: str, data: dict) -> bytes:
    return (json.dumps({"type": event_type, "data": data}, ensure_ascii=False) + "\n").encode()


# ── #1026: "still working" — heartbeat, phase, ETA from recent turns ──

# Seconds without a line before the adapter sends a ``heartbeat``.
HEARTBEAT_S = 3.0
# Turns remembered per route kind for the ETA (in memory, since process start).
ETA_WINDOW = 20
ROUTE_KINDS = ("router", "json", "refused")
# Until a kind has a measured turn: rough seeds (seconds) so the first turns
# after a restart still show a countdown; ``eta_basis`` says which one it is.
DEFAULT_ETA_S = {"router": 20, "json": 40, "refused": 1}


def route_kind(route) -> str | None:
    """``router:<intent>`` → ``router``; ``json`` / ``refused`` as they are."""
    if not isinstance(route, str) or not route:
        return None
    if route.startswith("router:") or route == "router":
        return "router"
    return route if route in ROUTE_KINDS else None


class EtaWindow:
    """Durations of the last ``ETA_WINDOW`` finished turns per route kind."""

    def __init__(self, size: int = ETA_WINDOW) -> None:
        self._turns = {kind: deque(maxlen=size) for kind in ROUTE_KINDS}

    def reset(self) -> None:
        for d in self._turns.values():
            d.clear()

    def record(self, route, seconds) -> None:
        kind = route_kind(route)
        if kind is None or not isinstance(seconds, int | float) or isinstance(seconds, bool):
            return
        if seconds < 0:
            return
        self._turns[kind].append(float(seconds))

    def expected_kind(self) -> str:
        """The kind most recent turns took (``router`` while nothing is known)."""
        counts = {k: len(v) for k, v in self._turns.items() if k != "refused"}
        best = max(counts.values())
        if not best:
            return "router"
        return next(k for k in ("router", "json") if counts[k] == best)

    def estimate(self, kind: str | None = None) -> tuple[int, str]:
        """(seconds, basis): the median of ``kind``'s window (``median``), else
        the seed for it (``default``)."""
        kind = kind if kind in ROUTE_KINDS else self.expected_kind()
        values = sorted(self._turns[kind])
        if not values:
            return DEFAULT_ETA_S[kind], "default"
        mid = len(values) // 2
        median = values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2
        return max(1, int(round(median))), "median"

    def counts(self) -> dict[str, int]:
        return {k: len(v) for k, v in self._turns.items()}


eta = EtaWindow()


def _queue_position() -> int:
    """Interactive requests waiting for a slot of the chat's local model
    (``llm_lanes``; #1162: the arbiter of the model the chat is routed to;
    counts only). Zero when the arbiter cannot tell."""
    try:
        from oncofiles.curated import llm, llm_lanes

        waiting = llm.lane_status_for("chat").get("waiting") or {}
        value = waiting.get(llm_lanes.INTERACTIVE, 0)
        return int(value) if isinstance(value, int) and value > 0 else 0
    except Exception:  # noqa: BLE001 - telemetry never breaks the stream
        return 0


_MODEL_PHASES = ("queued", "routing", "writing")


def heartbeat_data(phase: str, elapsed: float, eta_s: int | None) -> dict:
    """One ``heartbeat``: elapsed seconds, the phase (``queued`` with
    ``position`` while interactive requests wait for a model slot during a
    model phase), and the current ETA. Codes and counts only, never text."""
    data: dict = {"elapsed_s": int(elapsed), "phase": phase, "eta_s": eta_s}
    position = _queue_position() if phase in _MODEL_PHASES else 0
    if position:
        data["phase"], data["position"] = "queued", position
    return data


# ── server-side history of a conversation (#1022) ──


def history_counters() -> dict[str, int]:
    return dict(sorted(_history_counters.items()))


def _reset_history_for_tests() -> None:
    _history_counters.clear()


def _count(code: str) -> None:
    _history_counters[code] += 1


@dataclass
class TurnPlan:
    """What one turn sends to the core and where it is kept afterwards."""

    messages: list[dict]
    # The conversation the turn is stored in; None = nothing is stored (no key).
    conversation_id: str | None
    question: str
    # True when ``conversation_id`` already existed before this turn.
    existing: bool = False


def _cut_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore").rstrip()


def strip_disclaimer(text: str) -> str:
    """The answer without the fixed disclaimer line the core appends."""
    from oncofiles.chat import prompts

    out = text.rstrip()
    for line in prompts.DISCLAIMER.values():
        if out.endswith(line):
            return out[: -len(line)].rstrip()
    return out


def build_messages(history: list[dict], question: dict) -> list[dict]:
    """Stored turns (oldest first) + the new question, inside the core's bounds:
    at most ``core.MAX_MESSAGES`` messages, each ≤ ``MAX_MESSAGE_BYTES``, all
    ≤ ``MAX_TOTAL_BYTES``; the newest turns win. Unreadable rows are skipped."""
    from oncofiles.chat import core

    total = len(question["content"].encode("utf-8"))
    kept: list[dict] = []
    for msg in reversed(history):
        role, text = msg.get("role"), msg.get("text")
        if role not in ("user", "assistant") or not isinstance(text, str):
            continue
        text = strip_disclaimer(text) if role == "assistant" else text.strip()
        text = _cut_bytes(text, core.MAX_MESSAGE_BYTES)
        if not text:
            continue
        size = len(text.encode("utf-8"))
        if len(kept) >= core.MAX_MESSAGES - 1 or total + size > core.MAX_TOTAL_BYTES:
            break
        kept.append({"role": role, "content": text})
        total += size
    kept.reverse()
    return [*kept, question]


async def plan_turn(db, *, patient_id: str, conversation_id, messages, lang) -> TurnPlan | str:
    """The messages of this turn, or an error code: ``invalid_request`` (400) or
    ``not_found`` (the 404 of a foreign patient: a conversation_id that is not
    a live conversation of THIS patient, malformed included)."""
    from oncofiles import chat_history
    from oncofiles.chat import core

    clean = core.validate(messages, lang)  # the client's turns keep their bounds
    if clean is None:
        return "invalid_request"
    question = clean[-1]
    cid = None
    if conversation_id is not None:
        cid = chat_history.canonical_conversation_id(conversation_id)
        if cid is None:
            return "not_found"
        # Existence needs no key: one live row of this patient's conversation.
        rows = await db.get_chat_conversation_messages(
            patient_id=patient_id, conversation_id=cid, limit=1
        )
        if not rows:
            return "not_found"
    if not chat_history.available():
        _count("history_unavailable")
        return TurnPlan(messages=clean, conversation_id=None, question=question["content"])
    if cid is None:
        return TurnPlan(
            messages=[question],
            conversation_id=chat_history.new_conversation_id(),
            question=question["content"],
        )
    history = await chat_history.conversation_messages(
        db, patient_id=patient_id, conversation_id=cid, limit=HISTORY_READ_MESSAGES
    )
    return TurnPlan(
        messages=build_messages(history, question),
        conversation_id=cid,
        question=question["content"],
        existing=True,
    )


async def _store_turn(
    db,
    *,
    patient_id: str,
    plan: TurnPlan,
    answer_text: str,
    citations: list[dict],
    done: dict,
    caller_email: str,
) -> bool:
    """Keep the question and the answer; never raises (counted, logged by code)."""
    from oncofiles import chat_history

    try:
        uid = await chat_history.store_message(
            db,
            patient_id=patient_id,
            conversation_id=plan.conversation_id,
            channel=CHANNEL,
            role="user",
            text=plan.question,
            caller_email=caller_email,
        )
        if uid is None:
            _count("not_stored")
            logger.warning("chat history: turn not stored (not_stored)")
            return False
        aid = await chat_history.store_message(
            db,
            patient_id=patient_id,
            conversation_id=plan.conversation_id,
            channel=CHANNEL,
            role="assistant",
            text=strip_disclaimer(answer_text),
            citations=citations,
            model=done.get("model"),
            grounding=done.get("grounding") if isinstance(done.get("grounding"), dict) else None,
            caller_email=caller_email,
            trace_id=done.get("trace_id"),  # #1049: a random id, never text
        )
    except Exception as exc:  # noqa: BLE001 - storage never breaks the answer
        _count("store_failed")
        logger.warning("chat history: store failed (%s)", type(exc).__name__)
        return False
    _count("stored" if aid is not None else "answer_not_stored")
    return True


async def stream(
    db,
    *,
    patient_id: str,
    principal: str,
    messages: list[dict],
    lang: str,
    plan: TurnPlan | None = None,
) -> AsyncIterator[bytes]:
    """NDJSON lines of one turn; one count-only log line at the end. With a
    ``plan`` that names a conversation, the turn is stored before ``done`` is
    sent and ``done`` carries ``conversation_id``.

    #1026: the first ``status`` carries ``eta_s`` (+ ``eta_basis``) for the
    expected route kind, the first status naming the route (``route``) an
    updated one; a ``heartbeat`` line (``heartbeat_data``) follows whenever
    ``HEARTBEAT_S`` passed without a line. A finished turn's seconds join the
    ETA window of its route kind."""
    import asyncio

    from oncofiles.chat import core

    counts: Counter[str] = Counter()
    error_code = None
    t0 = time.monotonic()
    outcome = "cancelled"
    parts: list[str] = []
    cites: list[dict] = []
    stored = None
    phase = "queued"
    eta_s, eta_basis = eta.estimate()
    eta_sent = False
    route_seen = False
    heartbeats = 0
    queue: asyncio.Queue = asyncio.Queue()
    _end = object()

    async def produce() -> None:
        # ``lang`` (the UI language) is only the fallback: the core answers in
        # the language of the question and says so in ``done.answer_lang`` (#1020)
        try:
            live = {"live": True} if live_answer() else {}
            async for ev in core.answer(
                db, patient_id=patient_id, principal=principal, messages=messages, lang=lang, **live
            ):
                await queue.put(ev)
        finally:
            queue.put_nowait(_end)

    producer = asyncio.create_task(produce())
    try:
        while True:
            try:
                ev = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_S)
            except TimeoutError:
                heartbeats += 1
                yield frame("heartbeat", heartbeat_data(phase, time.monotonic() - t0, eta_s))
                continue
            if ev is _end:
                break
            counts[ev.type] += 1
            data = ev.data
            if ev.type == "status":
                phase = str(data.get("status") or phase)
                extra: dict = {}
                if not eta_sent:
                    eta_sent = True
                    extra = {"eta_s": eta_s, "eta_basis": eta_basis}
                kind = route_kind(data.get("route"))
                if kind is not None and not route_seen:
                    route_seen = True
                    eta_s, eta_basis = eta.estimate(kind)
                    extra = {"eta_s": eta_s, "eta_basis": eta_basis}
                if extra:
                    data = {**data, **extra}
            elif ev.type == "error":
                error_code = str(data.get("code") or "internal_error")
            elif ev.type == "delta":
                parts.append(str(data.get("text") or ""))
            elif ev.type == "citation":
                cites.append(data)
            elif ev.type == "done":
                eta.record(data.get("route"), data.get("seconds"))
            if ev.type == "done" and plan is not None:
                cid = None
                if plan.conversation_id is not None:
                    stored = await _store_turn(
                        db,
                        patient_id=patient_id,
                        plan=plan,
                        answer_text="".join(parts),
                        citations=cites,
                        done=data,
                        caller_email=principal,
                    )
                    # an existing conversation stays addressable even when this
                    # turn could not be kept; a new one only once it is stored
                    cid = plan.conversation_id if (plan.existing or stored) else None
                data = {**data, "conversation_id": cid, "history_stored": bool(stored)}
            yield frame(ev.type, data)
        await producer  # re-raises a failure of the core generator
        outcome = "error" if error_code else "done"
    finally:
        if not producer.done():
            producer.cancel()  # a client that left: the core's turn is cancelled
            await asyncio.gather(producer, return_exceptions=True)
        logger.info(
            "chat http: outcome=%s events=%s heartbeats=%d error=%s history=%s "
            "seconds=%.1f patient=%s",
            outcome,
            json.dumps(dict(sorted(counts.items()))),
            heartbeats,
            error_code,
            "off" if plan is None or plan.conversation_id is None else stored,
            time.monotonic() - t0,
            patient_id[:4],
        )


# ── the conversation list and one conversation (dashboard routes) ──


def _days_left(deleted_at: str | None, now: datetime | None = None) -> int | None:
    """Whole days until the purge of a trashed conversation (30 after the trash)."""
    from oncofiles.chat_retention_sql import PURGE_AFTER_TRASH_DAYS, TS_FORMAT

    if not deleted_at:
        return None
    try:
        at = datetime.strptime(str(deleted_at), TS_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None
    elapsed = ((now or datetime.now(UTC)) - at).total_seconds() / 86400
    return max(0, int(PURGE_AFTER_TRASH_DAYS - elapsed + 0.999))


async def conversations(db, patient_id: str, *, trashed: bool) -> dict:
    """The patient's dashboard conversations, newest first: id, a short title,
    last activity, turn count (and, in the trash, the days until the purge)."""
    from oncofiles import chat_history
    from oncofiles.chat_retention_sql import PURGE_AFTER_TRASH_DAYS, TRASH_AFTER_DAYS

    rows = await chat_history.list_conversations(
        db, patient_id=patient_id, trashed=trashed, limit=LIST_LIMIT
    )
    items = []
    for row in rows:
        item = {
            "conversation_id": row["conversation_id"],
            "title": row.get("title"),
            "unreadable": bool(row.get("unreadable")),
            "last_at": row.get("last_at"),
            "turns": int(row.get("messages") or 0),
        }
        if trashed:
            item["deleted_at"] = row.get("deleted_at")
            item["purge_in_days"] = _days_left(row.get("deleted_at"))
        items.append(item)
    return {
        "conversations": items,
        "history_available": chat_history.available(),
        "trash_after_days": TRASH_AFTER_DAYS,
        "purge_after_trash_days": PURGE_AFTER_TRASH_DAYS,
    }


async def conversation_turns(db, patient_id: str, conversation_id) -> list[dict] | None:
    """The turns of one live conversation for rendering (role, text, citations
    as document ids + pages, time), or None when it is not this patient's."""
    from oncofiles import chat_history

    cid = chat_history.canonical_conversation_id(conversation_id)
    if cid is None:
        return None
    msgs = await chat_history.conversation_messages(
        db, patient_id=patient_id, conversation_id=cid, limit=RENDER_MESSAGES
    )
    if not msgs:
        return None
    citations = await resolve_citations(
        db, patient_id, [c for m in msgs for c in m["citations"] or []]
    )
    from oncofiles import chat_trace

    tracing = chat_trace.enabled()
    out = []
    for m in msgs:
        turn = {
            "role": m["role"],
            "text": m["text"],
            "citations": [citations.get(_cite_key(c)) or c for c in m["citations"] or []],
            "created_at": m["created_at"],
        }
        if tracing and m.get("trace_id"):  # #1049: the answer's owner-only trace
            turn["trace_id"] = m["trace_id"]
        out.append(turn)
    return out


def _cite_key(c: dict) -> tuple:
    return (c.get("document_id"), c.get("page"), c.get("fact_id"))


async def resolve_citations(db, patient_id: str, stored: list[dict]) -> dict[tuple, dict]:
    """Stored citations (ids only, #1052) → chip-ready citations, resolved at
    read time through ``source_refs``: ``source`` (title without the
    patient's name, date, links), ``doc_label`` / ``doc_label_en``,
    ``doc_date``, ``fact_id``, ``dashboard_url``, ``drive_url``. One read of
    THIS patient's documents: a foreign or deleted id keeps the generic label
    and gets no Drive link (its deep link answers the #867 404)."""
    from oncofiles import source_refs

    try:
        rows = await source_refs.document_rows(
            db, patient_id, [c.get("document_id") for c in stored]
        )
        tokens = await source_refs.patient_tokens(db, patient_id) if rows else set()
    except Exception as exc:  # noqa: BLE001 - a label never breaks the reopened conversation
        logger.warning("chat history: citation resolve failed (%s)", type(exc).__name__)
        rows, tokens = {}, set()
    out: dict[tuple, dict] = {}
    for c in stored:
        if not isinstance(c, dict) or _cite_key(c) in out:
            continue
        row = rows.get(c.get("document_id"))
        ref = source_refs.build(
            row,
            document_id=c.get("document_id"),
            fact_id=c.get("fact_id"),
            page=c.get("page"),
            patient_tokens=tokens,
        )
        sk, en = source_refs.doc_label(row, tokens)
        out[_cite_key(c)] = {
            "document_id": ref["document_id"],
            "page": ref["page"],
            "fact_id": ref["fact_id"],
            "doc_label": sk,
            "doc_label_en": en,
            "doc_category": ref["category"],
            "doc_date": ref["date"],
            "dashboard_url": ref["dashboard_url"],
            "drive_url": ref["drive_url"],
            "source": ref,
        }
    return out


# ── suggested questions (no model call) ──


def _q(sk: str, en: str) -> dict:
    return {"sk": sk, "en": en}


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _lab_names(row: dict) -> tuple[str, str]:
    """(SK, EN) name of a lab test for a suggested question; the code only
    when the vocabulary has no name."""
    code = str(row.get("code") or "")
    sk = str(row.get("name_sk") or row.get("name_en") or code).strip()
    en = str(row.get("name_en") or row.get("name_sk") or code).strip()
    return sk[:1].upper() + sk[1:], en[:1].upper() + en[1:]


async def suggestions(db, patient_id: str) -> list[dict]:
    """Three to five questions from this patient's data (sequential reads)."""
    out: list[dict] = []
    catalog = await db.fact_catalog_rows(patient_id=patient_id)
    labs = [
        r
        for r in catalog
        if r.get("code") and str(r.get("category") or "") == "lab" and r.get("last_at")
    ]
    labs.sort(key=lambda r: (str(r.get("last_at") or ""), str(r.get("code"))), reverse=True)
    # #1645 U-051: the test's name, never a database code; a declension-free
    # pattern ("Name: question") so the verb never has to agree with the name
    for row in labs[:2]:
        sk, en = _lab_names(row)
        out.append(_q(f"{sk}: aká je posledná hodnota?", f"{en}: what is the latest value?"))
    trend = next((r for r in labs if int(r.get("count") or 0) >= 2), None)
    if trend is not None:
        sk, en = _lab_names(trend)
        out.append(
            _q(
                f"{sk}: ako sa menila hodnota v čase?",
                f"{en}: how has the value changed over time?",
            )
        )
    planned = await db.timeline_rows(
        patient_id=patient_id, date_from=_today(), kinds=["planned"], limit=1
    )
    if planned:
        out.append(_q("Kedy je najbližší plánovaný termín?", "When is the next planned date?"))
    if await db.count_documents(patient_id=patient_id) > 0:
        out.append(_q("Čo bolo v poslednej správe?", "What did the last report say?"))
    for extra in (
        _q("Aké diagnózy sú v dokumentoch?", "Which diagnoses are in the records?"),
        _q("Aké dokumenty sú v záznamoch?", "Which documents are in the records?"),
        _q("Aké lieky sú v dokumentoch?", "Which medications are in the records?"),
    ):
        if len(out) >= MIN_SUGGESTIONS:
            break
        out.append(extra)
    return out[:MAX_SUGGESTIONS]
