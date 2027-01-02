"""The chat core (#1020): answer one question about ONE patient's records.

``answer(db, patient_id=…, principal=…, messages=…, lang=…)`` streams
``ChatEvent`` s: ``status`` (queued | routing | tool:<name> | writing),
``delta`` (text), ``citation`` (document_id, page, label, date, verification),
``done`` (counts, seconds, model, route, grounding, ``answer_lang``) or
``error`` (code + message). ``answer_text`` collects them into one dict.

Language (#1020): the answer comes in the language of the QUESTION
(``language.detect``); the caller's ``lang`` (the UI or adapter language) is
only the fallback when the question is short or ambiguous. The prompt names
the language; the fixed phrases (disclaimer, not found, refusal, errors) come
from the ``prompts`` tables in that language, English for a language the
tables lack. ``done.answer_lang`` is the language asked for,
``done.phrase_lang`` the language of the fixed phrases. A question detected
as a language other than SK/EN never takes a keyword route (JSON loop); only
the language-neutral ``documents_on_dates`` intent (``chat.dates``) applies.

Contract with the caller (the adapter: dashboard route #1023, WhatsApp, …):
``patient_id`` is already resolved and ACL-checked (caregiver of that
patient; a system admin who is not the caregiver gets no chat, maintainer
decision 2026-11-27, enforced by the adapter); ``principal`` is the opaque
caller key (the session e-mail on the dashboard) used for the one-answer
lock and hashed for the audit row; ``messages`` are the recent turns
(bounded, validated here; v1 keeps no server-side history, #1022).

How a turn runs (inside its own task, so the scope never leaks to the
caller): ``chat_scope(patient_id)`` fixes the patient (no admin bypass, no
slug can widen it) and ``cloud_guard.local_only("chat")`` covers every step.

1. The deterministic person check (``router.other_person``) refuses a
   question about another person BEFORE any model call.
2. The intent router (``router.route``) picks tool calls for a recognised
   intent and the model only writes the answer (``ROUTER_ANSWER_BUDGET``);
   otherwise the strict JSON next-action loop (``{"action": "tool"|"answer",
   …}``, at most ``MAX_STEPS`` model calls, ``JSON_STEP_BUDGET`` each, the
   last one told to answer; each tool result shown to the model capped at
   ``TOOL_RESULT_MODEL_BYTES``, all of them at ``TOOL_CONTEXT_BYTES`` with the
   oldest summarised to their sources; ``EMPTY_RESULTS_STOP`` tool calls in a
   row without new data end the loop with the not-found answer). Thinking
   off, no native tool_calls. A cut answer (``finish_reason=length``) is
   never shown: it takes the safe path like an empty one.
3. Guards: an empty answer becomes the deterministic not-found text with the
   tools and documents searched; every number and date must be grounded in
   this turn's tool results or the question (``grounding``), otherwise one
   regeneration naming the offending tokens, then the safe not-found text.
   A document list route (``router.Route.lists_documents``) whose question
   is not ``router.wants_list`` shows the model only the newest
   ``router.LIST_PREVIEW_ROWS`` rows; the core appends the count of the rest
   (``prompts.MORE_ROWS``, from the tool result) after the answer (#1063).
4. Citations only from tool results, unverified values marked, one fixed
   disclaimer line (in the answer's language) on every answer. An ``answered`` result always
   carries at least one citation (a ``timeline`` citation without a document
   id when a planned row names none); an answer no tool result supports is
   replaced by the not-found text (``uncited_replaced``). Before that, a
   JSON-loop answer that never searched page text gets ONE page-text search
   for the question's own words (``text_search_terms``, never model-chosen)
   and one more answer call on that result (``text_search_retry``, #1071);
   so does a JSON loop whose answer came back empty (``no_data``; an early
   stop or the step limit keep their bounded call count).

The model is only ``oncofiles.curated.llm.chat`` (the #925 host check
applies). There is NO cloud fallback: a busy or unavailable model is an
``error`` event (``model_busy`` / ``model_unavailable``). A bare HTTP 400
that names no reason is asked once more per interactive turn after
``REFUSAL_RETRY_DELAY_S`` (#1654); nothing else is.

Logs and the one ``activity_log`` row per turn carry counts, codes, seconds,
route and model only, never question or answer text, names or values.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Callable
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta

from oncofiles import chat_trace, cloud_guard, source_refs
from oncofiles.chat import clock, dates, grounding, language, prompts, router
from oncofiles.chat import monitor as chat_monitor
from oncofiles.chat import tools as chat_tools
from oncofiles.chat import trace as turn_trace
from oncofiles.chat.live import LiveAnswer
from oncofiles.chat.scope import chat_scope
from oncofiles.curated import llm

logger = logging.getLogger(__name__)

CHAT_JOB = "chat"
MAX_MESSAGES = 12  # turns the caller may send (user + assistant)
MAX_MESSAGE_BYTES = 4_000
MAX_TOTAL_BYTES = 16_000
MAX_STEPS = 3  # model calls of the JSON loop (the regeneration is extra)
# #1020 tuning after the first #1025 scorecard: the model writes ~17 tokens/s,
# so the answer length is the speed; the prompt asks for ~120 words.
# Production scorecard "second" (#1043): without the reasoning marker the MLX
# build ignored ``/no_think`` and reasoning ate 400/500 tokens; every call now
# sends the marker (``_call_llm``) and keeps headroom.
ROUTER_ANSWER_BUDGET = 800  # max_tokens of the router's answer call, thinking off
JSON_STEP_BUDGET = 800  # max_tokens of one JSON-loop reply (an action or the answer)
# #1020 full series: a question asking for all / the intermediate values gets
# room for a full list of ~60 rows (``router.wants_list``); others stay short.
LIST_ANSWER_BUDGET = 1_600
# #1020 p95: the grounding regeneration rewrites one sentence, so it gets a
# short cap; a list question keeps its full budget (a capped table would be cut).
REGENERATE_BUDGET = 500
# A documents_on_dates answer is a list of at most ``router.DATE_LIST_LIMIT``
# matches (production: ~680 tokens), never a full lab table: its regeneration
# is capped here whatever ``router.wants_list`` says, and not lower, so the
# short list is never cut.
REGENERATE_DATE_BUDGET = ROUTER_ANSWER_BUDGET
SEARCHED_DAYS_MAX = 62  # a longer searched range is not spelled out day by day
TOOL_RESULT_MODEL_BYTES = 2_500  # one tool result as the JSON loop shows it (series: own budget)
TOOL_CONTEXT_BYTES = 8_000  # all tool results of one JSON-loop prompt (a full series + one more)
# #1071: an empty JSON-loop answer the model chose (no early stop, no step limit:
# those keep their bounded call count) still gets the one page-text search
RETRY_EMPTY_REASONS = frozenset({"no_data"})
EMPTY_RESULTS_STOP = 2  # tool calls in a row without new data end the JSON loop
# #1071: the page-text search of an uncited JSON-loop answer
TEXT_SEARCH_MAX_TERMS = 3
TEXT_SEARCH_LIMIT = 5
# A person waits for an interactive turn; a background caller (the scorecard,
# ``llm.job_call_overrides()``) may wait longer for a slot before model_busy.
CALL_TIMEOUT_S = 90.0  # per model call, interactive
BACKGROUND_CALL_TIMEOUT_S = 300.0
INTERACTIVE_LANE_WAIT_S = 60.0  # longest wait for an arbiter slot, interactive
BACKGROUND_LANE_WAIT_S = 300.0
# #1654: the gateway refused with a bare HTTP 400 that names no reason (the
# model server's memory guard, for seconds): an interactive turn asks ONCE more
# after a pause of this range, within what is left of the call's own limits and
# only with room for an answer.
REFUSAL_RETRY_DELAY_S = (2.0, 3.0)
REFUSAL_RETRY_MIN_CALL_S = 30.0
MAX_CITATIONS = 8
# Per patient and UTC day (#1052): counted in memory, and the first check of a
# (patient, day) in this process seeds it from that day's ``chat_turn`` rows in
# ``activity_log`` (one per turn, written by ``_audit``), so a restart or a
# deploy never resets the limit. No table of its own. A background turn (the
# chat scorecard) has its own budget and never uses the patient's: its audit
# row carries ``agent_id`` ``AUDIT_AGENT_BACKGROUND`` and the seed counts each
# kind apart, so an evening of scorecards never locks a person out of chat.
DAILY_TURNS_PER_PATIENT = 200
DAILY_BACKGROUND_TURNS_PER_PATIENT = 2000
AUDIT_AGENT = "chat"
AUDIT_AGENT_BACKGROUND = "chat-scorecard"

_running: set[str] = set()  # principals with an answer in progress
# patients with an INTERACTIVE answer in progress, whatever the channel (#1052);
# a background turn (the chat scorecard) never takes or checks it
_running_patients: set[str] = set()
# (patient_id, UTC day, audit agent) → accepted turns of that kind
_turns: dict[tuple[str, str, str], int] = {}
_seeded: set[tuple[str, str, str]] = set()  # day keys already read from the DB


@dataclass(frozen=True)
class ChatEvent:
    type: str  # status | delta | citation | done | error
    data: dict


class ModelUnavailableError(Exception):
    """The local model cannot answer now; ``code`` is model_busy | model_unavailable."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class Stats:
    route: str = "json"
    model_calls: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    invalid_actions: int = 0
    answer_errors: int = 0
    max_steps_hit: bool = False
    early_stop: bool = False  # EMPTY_RESULTS_STOP tool calls without new data
    truncated: int = 0  # answers cut at the budget (finish=length), never shown
    tool_context_summarised: int = 0  # tool results shown to the model as sources only
    prompt_tokens: int = 0
    completion_tokens: int = 0
    lane_wait_seconds: float = 0.0  # summed waits for an arbiter slot
    lane_timeouts: int = 0
    grounding: dict = field(
        default_factory=lambda: {
            "checked": 0,
            "ungrounded": 0,
            "computed_allowed": 0,
            "pruned": 0,
            "regenerated": 0,
            "replaced": 0,
            # #1071: ungrounded tokens by shape over every check (codes only)
            **{f"ungrounded_{k}": 0 for k in grounding.SHAPES},
        }  # fmt: skip
    )
    result: str = "answered"  # answered | not_found | refused | grounding_replaced
    uncited_replaced: bool = False  # an answer without any citation became not-found
    text_search_retry: bool = False  # #1071: an uncited JSON answer re-asked on a page search
    finish_reason: str | None = None  # of the last model call (stop | length | …)
    reasoning_tokens: int = 0  # summed over the turn's model calls
    retried_short: bool = False  # a cut reply was asked again once, shorter
    # #1654: HTTP 400 answers without a reason (every one, also in the
    # background scorecard, which never retries) and the turn's one retry
    bare_refusals: int = 0
    retried_bare_refusal: bool = False
    # why a not_found / grounding_replaced result: truncated | answer_error |
    # uncited | early_stop | max_steps | no_data | grounding
    not_found_reason: str | None = None
    # #1020 date questions, codes and counts only (never a date or a value):
    date_intent: bool = False  # the documents_on_dates route answered
    dates_parsed: int = 0  # asked days / ranges ``chat.dates`` read in the question
    date_args_normalized: int = 0  # tool date arguments rewritten (``normalize_args``)
    # every tool call of the turn: its name and the argument KEYS it used
    tool_trace: list = field(default_factory=list)
    # #1063 bounded list answers: the model saw only the newest rows of a
    # document list; ``rows_hidden`` = rows of the tool result it did not see
    list_trimmed: bool = False
    rows_hidden: int = 0
    # #1747, all zero without ``live``: seconds to the first shown sentence, the
    # length shown while writing, and whether the final text starts with it
    live_first_s: float | None = None
    live_chars: int = 0
    live_kept: bool = False


def _today() -> str:
    """Today in the patient zone (#1052, ``chat.clock``); tests patch this."""
    return clock.today()


def _utc_day() -> str:
    return datetime.now(UTC).date().isoformat()


def is_busy(principal: str, *, patient_id: str | None = None) -> bool:
    """True while this principal has an answer in progress, or (with
    ``patient_id``) any interactive answer for that patient is in progress on
    any channel (adapters pre-check it)."""
    if principal in _running:
        return True
    return patient_id is not None and patient_id in _running_patients


def reset_state() -> None:
    """Forget locks and counters (tests; a "restart" re-seeds from the DB)."""
    _running.clear()
    _running_patients.clear()
    _turns.clear()
    _seeded.clear()


async def _seed_turns(db, day_key: tuple[str, str, str]) -> None:
    """Seed the day's count from the persisted ``chat_turn`` rows of that kind
    (interactive or background), once per key and process; a DB error keeps
    the in-memory count (never breaks chat)."""
    if day_key in _seeded:
        return
    pid, day, agent = day_key
    # #1618: only today's counts are ever read; earlier days leave the memory
    for old in [k for k in _turns if k[1] < day]:
        del _turns[old]
    _seeded.difference_update([k for k in _seeded if k[1] < day])
    try:
        stored = await db.count_chat_turns_on_day(patient_id=pid, day=day, agent_id=agent)
    except Exception as exc:  # noqa: BLE001 - the limit falls back to memory
        logger.warning("chat: turn count seed failed (%s)", type(exc).__name__)
        return
    _seeded.add(day_key)
    _turns[day_key] = max(_turns.get(day_key, 0), int(stored))


# ── request validation ──


def validate(messages, lang) -> list[dict] | None:
    """Clean copies of the bounded recent turns, or None when anything is off."""
    if lang not in prompts.LANGS or not isinstance(messages, list):
        return None
    if not 1 <= len(messages) <= MAX_MESSAGES:
        return None
    out, total = [], 0
    for msg in messages:
        if not isinstance(msg, dict) or set(msg) != {"role", "content"}:
            return None
        role, content = msg["role"], msg["content"]
        if role not in ("user", "assistant") or not isinstance(content, str):
            return None
        content = content.strip()
        size = len(content.encode())
        if not content or size > MAX_MESSAGE_BYTES:
            return None
        total += size
        out.append({"role": role, "content": content})
    if total > MAX_TOTAL_BYTES or out[-1]["role"] != "user":
        return None
    return out


def monitor_channel(principal) -> str | None:
    """The monitoring channel of a turn (#1026): ``signal`` or ``dashboard``;
    None for the background scorecard, which is never counted."""
    p = principal if isinstance(principal, str) else ""
    if _background() or p.startswith(SCORECARD_PRINCIPAL_PREFIX):
        return None
    return "signal" if p.startswith(SIGNAL_PRINCIPAL_PREFIX) else "dashboard"


def _monitored(channel: str | None, event: ChatEvent) -> ChatEvent:
    """Record a turn's end event in the in-memory monitor, return it unchanged."""
    chat_monitor.record_end(channel, event.type, event.data)
    return event


def _error(code: str, lang: str) -> ChatEvent:
    texts = prompts.ERRORS.get(code, prompts.ERRORS["internal_error"])
    return ChatEvent("error", {"code": code, "message": prompts.phrase(texts, lang)})


def answer_language(question: str, fallback: str) -> tuple[str, str | None]:
    """(language to answer in, detected language or None): the question's
    language, else the caller's ``fallback`` (UI / adapter language)."""
    detected = language.detect(question, None)
    return detected or fallback, detected


# ── public API ──


async def answer(
    db, *, patient_id: str, principal: str, messages: list[dict], lang: str, live: bool = False
) -> AsyncIterator[ChatEvent]:
    """Stream the answer to the last user message (see the module docstring).

    ``live`` (#1747): also send ``partial`` events while the model writes, the
    checked sentences to append (``chat.live``). The first ``delta`` starts the
    final text and replaces them.

    ``lang`` (the UI or adapter language) is only the fallback for a question
    whose language ``language.detect`` cannot tell."""
    lang_ok = lang if lang in prompts.LANGS else "en"
    # #1026 monitoring: the end event of every person's turn (never the scorecard)
    channel = monitor_channel(principal)
    clean = validate(messages, lang)
    if (
        clean is None
        or not isinstance(patient_id, str)
        or not patient_id
        or not isinstance(principal, str)
        or not principal
    ):
        yield _monitored(channel, _error("invalid_request", lang_ok))
        return
    answer_lang, detected = answer_language(clean[-1]["content"], lang)
    interactive = not _background()
    agent = AUDIT_AGENT if interactive else AUDIT_AGENT_BACKGROUND
    limit = DAILY_TURNS_PER_PATIENT if interactive else DAILY_BACKGROUND_TURNS_PER_PATIENT
    day_key = (patient_id, _utc_day(), agent)
    await _seed_turns(db, day_key)
    # From here to the adds there is no await: check and take are atomic on
    # the one event loop.
    if principal in _running or (interactive and patient_id in _running_patients):
        yield _monitored(channel, _error("busy", answer_lang))
        return
    if _turns.get(day_key, 0) >= limit:
        yield _monitored(channel, _error("daily_limit", answer_lang))
        return
    _turns[day_key] = _turns.get(day_key, 0) + 1
    _running.add(principal)
    if interactive:
        _running_patients.add(patient_id)
    queue: asyncio.Queue[ChatEvent | None] = asyncio.Queue()
    task = asyncio.create_task(
        _turn(
            db,
            patient_id,
            principal,
            clean,
            answer_lang,
            detected,
            queue.put_nowait,
            **({"live": True} if live else {}),
        )
    )
    ended = False
    try:
        while True:
            event = await queue.get()
            if event is None:
                break
            if not ended and event.type in ("done", "error"):
                ended = True
                _monitored(channel, event)
            yield event
        await task
    finally:
        if not ended:
            chat_monitor.record_cancelled(channel)
        if not task.done():
            task.cancel()
        _running.discard(principal)
        if interactive:
            _running_patients.discard(patient_id)


async def answer_text(
    db, *, patient_id: str, principal: str, messages: list[dict], lang: str, live: bool = False
) -> dict:
    """The whole turn as one dict: text, citations, statuses, done, error, and
    with ``live`` (the scorecard) also ``partial``, the text shown while the
    model was writing."""
    out: dict = {"text": "", "citations": [], "statuses": [], "done": None, "error": None}
    async for ev in answer(
        db, patient_id=patient_id, principal=principal, messages=messages, lang=lang, live=live
    ):
        if ev.type == "delta":
            out["text"] += ev.data["text"]
        elif ev.type == "partial":
            out["partial"] = out.get("partial", "") + ev.data["text"]
        elif ev.type == "citation":
            out["citations"].append(ev.data)
        elif ev.type == "status":
            out["statuses"].append(ev.data["status"])
        else:
            out[ev.type] = ev.data
    return out


# ── one turn ──


@dataclass
class Frame:
    patient_name: str
    vocab: router.Vocab
    # folded name tokens of THIS patient only (display, chart name): a document
    # title holding one is never shown as a citation label
    patient_tokens: set[str] = field(default_factory=set)


async def _frame(db, pid: str) -> Frame:
    """This patient's name and routing vocabulary (sequential reads, one connection)."""
    from oncofiles import patient_context

    patient = await db.get_patient(pid)
    try:
        await patient_context.ensure_loaded(db, pid)
        ctx = patient_context.get_context(pid)
    except Exception:  # noqa: BLE001 - names are a refusal aid, not required
        ctx = {}
    display = patient.display_name if patient else ""
    caregivers = [
        e.split("@", 1)[0] for e in str(getattr(patient, "caregiver_email", "") or "").split(",")
    ]
    people = await db.people_and_places_rows(patient_id=pid)
    institutions = await db.document_institution_counts(patient_id=pid)
    catalog = await db.fact_catalog_rows(patient_id=pid)
    vocabulary = await db.fact_code_vocabulary()
    org_names: dict[str, list[str]] = {}
    for org in people.get("organizations", []):
        org_names.setdefault(org.get("code") or "", []).append(org.get("name") or "")
    vocab = router.Vocab(
        codes=router.build_codes(catalog, vocabulary),
        institutions={
            value: router.institution_terms(value, org_names.get(value)) for value in institutions
        },
    )
    allowed = router.name_tokens(
        display,
        str(ctx.get("name") or ""),
        str(ctx.get("medical_record_name") or ""),
        *caregivers,
        *(p.get("display_name") or "" for p in people.get("practitioners", [])),
        *(p.get("surname_token") or "" for p in people.get("practitioners", [])),
        *(f"{o.get('code') or ''} {o.get('name') or ''}" for o in people.get("organizations", [])),
        *institutions,
    )
    for terms in [*vocab.institutions.values(), *vocab.codes.values()]:
        allowed |= router.name_tokens(*terms)
    # #1353: the patient's own exercises route an exercise question, and their
    # names ("Dead Bug") are never read as another person's name
    vocab.exercises = router.exercise_names(await db.list_exercise_prescriptions(patient_id=pid))
    allowed |= router.name_tokens(*vocab.exercises)
    vocab.allowed_names = allowed
    vocab.doc_days = await db.document_days(patient_id=pid)
    vocab.event_days = await db.timeline_days(patient_id=pid)
    own = router.name_tokens(
        display, str(ctx.get("name") or ""), str(ctx.get("medical_record_name") or "")
    )
    return Frame(patient_name=display, vocab=vocab, patient_tokens=own)


def _background() -> bool:
    """True inside a background job's context (the chat scorecard, #1025)."""
    job = llm.job_call_overrides()
    return bool(job) and job.get("lane") == "background"


def lane_limits() -> tuple[float, float]:
    """(longest slot wait, per-call timeout) for this context: a background
    caller waits longer before ``model_busy``; a person keeps the short one."""
    if _background():
        return BACKGROUND_LANE_WAIT_S, BACKGROUND_CALL_TIMEOUT_S
    return INTERACTIVE_LANE_WAIT_S, CALL_TIMEOUT_S


# #1747: when the running turn shows its answer while it is written, its start
# time, and the text shown so far (set in the turn's own task)
_LIVE_SINCE: ContextVar[float | None] = ContextVar("chat_live_since", default=None)
_LIVE_TEXT: ContextVar[str] = ContextVar("chat_live_text", default="")


def _live_answer(
    emit, stats: Stats, results, question: str, today: str, extra=(), *, as_json: bool = False
) -> LiveAnswer | None:
    """The live part of the next model call, or None: not asked for, or no
    fetched row could be cited (then there will be no answer either)."""
    since = _LIVE_SINCE.get()
    if since is None or not chat_tools.citation_candidates(results):
        return None

    def send(text: str) -> None:
        if not stats.live_chars:
            stats.live_first_s = round(time.monotonic() - since, 2)
            emit(ChatEvent("status", {"status": "writing"}))
        stats.live_chars += len(text)
        emit(ChatEvent("partial", {"text": text}))

    def cited(text: str) -> bool:
        return bool(_citations(text, results) or _fallback_citations(text, results, stats.route))

    sources = [r.text for r in results] + [question, today, *extra]
    return LiveAnswer(send, sources, cited, as_json=as_json)


def _call_llm(
    system: str,
    user: str,
    info: dict,
    max_tokens: int = ROUTER_ANSWER_BUDGET,
    limits: tuple[float, float] | None = None,
    on_text: Callable[[str], None] | None = None,
) -> str:
    """The one place the chat hands content to the local model (thinking off).

    Content = this patient's tool results (read tools, raw genotype excluded
    by ``chat.tools``) and the caller's question; no page text is read.
    ``limits`` = (slot wait, call timeout) of a #1654 retry: what the first
    attempt left; None = ``lane_limits()``."""
    slot_wait, call_timeout = limits or lane_limits()
    return llm.chat(
        system,
        user,
        max_tokens=max_tokens,
        timeout=call_timeout,
        thinking=False,
        # per call, never global state: the MLX build ignores ``/no_think``;
        # the marker is what turns reasoning off (CLAUDE.md #770, #1043)
        reasoning_marker=True,
        info=info,
        lane="interactive",  # #1021/#1023: a person is waiting for this answer
        slot_timeout=slot_wait,
        **({"on_text": on_text} if on_text is not None else {}),
        **llm.sampling_profile("qwen_non_thinking"),
    )


def _unavailable_code(exc: Exception) -> str:
    text = str(exc)
    if isinstance(exc, llm.LocalLLMHostRefusedError):
        return "model_unavailable"
    if isinstance(exc, llm.LocalLLMLaneBusyError):
        return "model_busy"
    if re.search(r"HTTP (429|503)|Timeout", text):
        return "model_busy"
    return "model_unavailable"


def _refusal_retry_limits(
    stats: Stats, info: dict, elapsed: float, delay: float
) -> tuple[float, float] | None:
    """(slot wait, call timeout) left for the one retry after a bare
    refusal (#1654), or None: already retried in this turn, a background
    caller (the scorecard must show an outage, not hide it), or no time left.
    The slot wait keeps its own bound; the refused request and the pause count against
    the call timeout, so a retried call never outlasts an ordinary one."""
    if stats.retried_bare_refusal or _background():
        return None
    slot_wait, call_timeout = lane_limits()
    waited = info.get("lane_wait_s")
    waited = float(waited) if isinstance(waited, int | float) else 0.0
    slot_left = slot_wait - waited
    call_left = call_timeout - max(0.0, elapsed - waited) - delay
    if slot_left <= 0 or call_left < REFUSAL_RETRY_MIN_CALL_S:
        return None
    return slot_left, call_left


def _lane_counts(stats: Stats, info: dict) -> None:
    wait = info.get("lane_wait_s")
    if isinstance(wait, int | float) and not isinstance(wait, bool):
        stats.lane_wait_seconds = round(stats.lane_wait_seconds + float(wait), 3)
    if info.get("lane_timeout"):
        stats.lane_timeouts += 1


def _count_tokens(stats: Stats, info: dict) -> None:
    """Token counts of one call, read from ``info`` also when the call raised."""
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
        value = info.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            setattr(stats, key, getattr(stats, key) + value)


def _trace_model(
    purpose: str,
    system: str,
    user: str,
    max_tokens: int,
    info: dict,
    t0: float,
    outcome: str,
    reply: str = "",
    exc: Exception | None = None,
) -> None:
    """#1049: one model call into the owner-only trace (sizes, never the prompt)."""
    if turn_trace.current() is None:
        return
    nums = {k: info.get(k) for k in ("prompt_tokens", "completion_tokens", "reasoning_tokens")}
    turn_trace.record(
        "model",
        purpose=purpose,
        max_tokens=max_tokens,
        prompt_bytes=len(system.encode()) + len(user.encode()),
        outcome=outcome,
        finish_reason=turn_trace.cap(info.get("finish_reason"), 32) or None,
        **{k: v for k, v in nums.items() if isinstance(v, int) and not isinstance(v, bool)},
        seconds=round(time.monotonic() - t0, 2),
        lane_wait_s=info.get("lane_wait_s"),
        lane_timeout=bool(info.get("lane_timeout")),
        reply=turn_trace.cap(reply, turn_trace.REPLY_MAX_CHARS),
        **({"exception": type(exc).__name__} if exc is not None else {}),
    )


async def _model_call(
    system: str,
    user: str,
    stats: Stats,
    max_tokens: int,
    purpose: str = "answer",
    limits: tuple[float, float] | None = None,
    live: LiveAnswer | None = None,
) -> tuple[str, bool]:
    """(text, truncated). A cut reply (``finish_reason=length``, or the
    answer error ``llm.chat`` raises when reasoning used the whole budget) is
    never shown: ``("", True)``. Tokens are counted on every path.
    A bare HTTP 400 without a reason is asked once more per turn after
    ``REFUSAL_RETRY_DELAY_S`` (#1654, ``_refusal_retry_limits``)."""
    stats.model_calls += 1
    info: dict = {}
    t0 = time.monotonic()
    args: list = [system, user, info, max_tokens, limits]
    if live is not None:
        loop = asyncio.get_running_loop()
        # the model call runs in a worker thread, the check and the events here
        args.append(lambda written: loop.call_soon_threadsafe(live.feed, written))
    try:
        text = await asyncio.to_thread(_call_llm, *args)
    except llm.LocalLLMAnswerError as exc:
        _lane_counts(stats, info)
        _count_tokens(stats, info)
        truncated = info.get("finish_reason") == "length"
        stats.finish_reason = "length" if truncated else "answer_error"
        if truncated:
            stats.truncated += 1
        else:
            stats.answer_errors += 1
        outcome = "truncated" if truncated else "answer_error"
        _trace_model(purpose, system, user, max_tokens, info, t0, outcome, exc=exc)
        return "", truncated
    except llm.LocalLLMError as exc:
        _lane_counts(stats, info)
        _count_tokens(stats, info)
        _trace_model(purpose, system, user, max_tokens, info, t0, "unavailable", exc=exc)
        left = None
        if isinstance(exc, llm.LocalLLMBareRefusalError):
            stats.bare_refusals += 1
            delay = random.uniform(*REFUSAL_RETRY_DELAY_S)
            left = _refusal_retry_limits(stats, info, time.monotonic() - t0, delay)
        if left is None:
            raise ModelUnavailableError(_unavailable_code(exc)) from exc
        stats.retried_bare_refusal = True
        logger.info("chat: model refused without a reason, one retry in %.1f s", delay)
        # the arbiter slot was released when the refused call returned; the
        # retry takes a new one through the arbiter
        await asyncio.sleep(delay)
        return await _model_call(
            system, user, stats, max_tokens, f"{purpose}:refusal_retry", left, live
        )
    finally:
        if live is not None:
            _LIVE_TEXT.set(live.shown)
    _lane_counts(stats, info)
    _count_tokens(stats, info)
    reason = info.get("finish_reason")
    stats.finish_reason = reason if isinstance(reason, str) and len(reason) <= 32 else None
    if reason == "length":
        stats.truncated += 1  # never a silent cut: the short retry or the safe path
        _trace_model(purpose, system, user, max_tokens, info, t0, "truncated", text or "")
        return "", True
    _trace_model(purpose, system, user, max_tokens, info, t0, "ok", text or "")
    return (text or "").strip(), False


async def _model(
    system: str, user: str, stats: Stats, max_tokens: int, purpose: str = "answer"
) -> str:
    return (await _model_call(system, user, stats, max_tokens, purpose))[0]


async def _model_retry_short(
    system: str,
    user: str,
    stats: Stats,
    max_tokens: int,
    note: str,
    purpose: str = "answer",
    live: LiveAnswer | None = None,
) -> str:
    """One call; a cut reply is asked ONCE more with ``note`` (answer in at
    most ``prompts.SHORT_ANSWER_WORDS`` words) before the safe path."""
    text, truncated = await _model_call(system, user, stats, max_tokens, purpose, live=live)
    if live is not None:
        live.close()
    if truncated and not stats.retried_short:
        stats.retried_short = True
        text, _ = await _model_call(
            system, user + "\n\n" + note, stats, max_tokens, f"{purpose}:short_retry"
        )
    return text


async def _tool(
    db, name: str, args, stats: Stats, emit, frame=None, limit_max: int | None = None
) -> chat_tools.ToolResult:
    emit(ChatEvent("status", {"status": f"tool:{name if name in chat_tools.SPECS else 'unknown'}"}))
    stats.tool_calls += 1
    t0 = time.monotonic()
    result = await chat_tools.run_tool(
        db,
        name,
        args,
        today=_today(),
        data_days=frame.vocab.data_days() if frame else None,
        limit_max=limit_max,
        institutions=list(frame.vocab.institutions) if frame else None,
    )
    if not result.ok:
        stats.tool_errors += 1
    stats.date_args_normalized += result.normalized
    stats.tool_trace.append({
        "tool": result.name if result.name in chat_tools.SPECS else "unknown",
        "arg_keys": sorted(k for k in result.args if isinstance(k, str))[:12],
    })  # fmt: skip
    _trace_tool(result, args, t0)
    return result


def _trace_tool(result: chat_tools.ToolResult, asked, t0: float) -> None:
    """#1049: one tool call into the owner-only trace: the arguments WITH
    values (as asked and as run), the result's size and truncation marks;
    never the result text."""
    if turn_trace.current() is None:
        return
    text = result.text or ""
    turn_trace.record(
        "tool",
        name=result.name if result.name in chat_tools.SPECS else "unknown",
        args_asked=turn_trace.clean_args(asked),
        args=turn_trace.clean_args(result.args),
        ok=result.ok,
        error=result.error,
        normalized=result.normalized,
        result_bytes=len(text.encode()),
        truncated="…(truncated)" in text,
        items_omitted="items omitted)" in text,
        points_omitted=chat_tools.OMITTED_MARK in text,
        has_data=bool(result.ok and _has_data(result.data)),
        seconds=round(time.monotonic() - t0, 2),
    )


def _newest_document_id(result: chat_tools.ToolResult) -> int | None:
    docs = result.data.get("documents") if result.ok and isinstance(result.data, dict) else None
    rows = [d for d in docs or [] if isinstance(d, dict) and isinstance(d.get("id"), int)]
    rows = [d for d in rows if not d.get("excluded")]
    if not rows:
        return None
    return max(rows, key=lambda d: (str(d.get("document_date") or ""), d["id"]))["id"]


async def _no_regenerate(bad: list[str]) -> str:
    return ""


def answer_budget(question: str, default: int) -> int:
    """max_tokens of an answer call: ``LIST_ANSWER_BUDGET`` when the question
    asks for all / the intermediate values or a list (a full table of ~60
    rows must fit), else the short ``default``."""
    return max(default, LIST_ANSWER_BUDGET) if router.wants_list(question) else default


def regenerate_budget(question: str, budget: int, intent: str | None = None) -> int:
    """max_tokens of the grounding regeneration: ``REGENERATE_BUDGET`` at most,
    except for a list question, which keeps ``budget`` (its table must fit);
    the ``documents_on_dates`` intent is keyed on the intent, not the wording:
    ``REGENERATE_DATE_BUDGET`` at most."""
    if intent == "documents_on_dates":
        return min(budget, REGENERATE_DATE_BUDGET)
    return budget if router.wants_list(question) else min(budget, REGENERATE_BUDGET)


def _doc_order(row) -> tuple[str, int]:
    if not isinstance(row, dict):
        return ("", 0)
    did = row.get("id")
    return (str(row.get("document_date") or ""), did if isinstance(did, int) else 0)


def list_preview(
    result: chat_tools.ToolResult, rows: int = router.LIST_PREVIEW_ROWS
) -> tuple[chat_tools.ToolResult, int]:
    """(the result as the model sees it, rows hidden) for a document list
    (#1063): more than ``rows`` documents -> a new ``ToolResult`` with only the
    newest ``rows`` (data and text; citations, grounding and links then see
    exactly what the model saw) and the count of the rest, from the tool
    result. Otherwise the result itself and 0."""
    docs = result.data.get("documents") if result.ok and isinstance(result.data, dict) else None
    if not isinstance(docs, list) or len(docs) <= rows:
        return result, 0
    shown = sorted(docs, key=_doc_order, reverse=True)[:rows]
    # the paging fields of #1256 describe the fetched page, not this preview:
    # left out, so the preview shows exactly what it did before
    data = {k: v for k, v in result.data.items() if k not in _PAGING_KEYS}
    data.update({"documents": shown, "total": len(shown)})
    text = chat_tools.render(result.name, chat_tools.model_data(data), result.args)
    trimmed = chat_tools.ToolResult(
        result.name, result.args, True, data, text, normalized=result.normalized
    )
    return trimmed, len(docs) - len(shown)


def exercise_count(result: chat_tools.ToolResult) -> int:
    """Exercises an ``exercise_program`` result lists (0 for any other result,
    an error or an empty program)."""
    if result.name != "exercise_program" or not result.ok or not isinstance(result.data, dict):
        return 0
    count = result.data.get("count")
    return count if isinstance(count, int) and not isinstance(count, bool) else 0


async def _router_path(db, frame, plan, question, history, today, stats, emit, answer_lang):
    results: list[chat_tools.ToolResult] = []
    trim = plan.lists_documents and not router.wants_list(question)
    limit_max = router.LIST_FETCH_LIMIT if plan.lists_documents else None
    for name, args in plan.calls:
        result = await _tool(db, name, args, stats, emit, frame, limit_max)
        if trim:
            result, hidden = list_preview(result)
            if hidden:
                stats.list_trimmed = True
                stats.rows_hidden += hidden
                chat_tools.record_result(result)  # the scorecard re-checks what the model saw
        results.append(result)
        if plan.detail_newest and (doc_id := _newest_document_id(result)) is not None:
            results.append(
                await _tool(db, "document_detail", {"document_id": doc_id}, stats, emit, frame)
            )
        if name == "exercise_program" and "body_region" in args and not exercise_count(result):
            # #1353: nothing for the asked body part: the whole program, so the
            # answer can say so and name what the program does hold
            unfiltered = {k: v for k, v in args.items() if k != "body_region"}
            results.append(await _tool(db, name, unfiltered, stats, emit, frame))
    if plan.intent == "exercises" and not any(exercise_count(r) for r in results):
        # #1353: no exercise program in the records: the transparent not-found
        turn_trace.record("exercises", found=False)
        return "", results, _no_regenerate, []
    blocks = "\n\n".join(prompts.data_block(r.name, r.args, r.text) for r in results)
    matches = ""
    extra_sources: list[str] = []
    if plan.intent == "documents_on_dates":
        summary, found = date_matches(plan.windows, results)
        turn_trace.record("date_match", found=found, windows=[list(w) for w in plan.windows][:20])
        if not found:  # nothing on or next to any asked day: the transparent not-found
            return "", results, _no_regenerate, []
        matches = f"\n\n{summary}"
        extra_sources = [summary, searched_days(plan.calls)]
    user = (
        prompts.history_block(history)
        + f"Question: {question}\n\nTool results:\n{blocks or '(none)'}{matches}"
    )
    system = prompts.router_system(frame.patient_name, today, answer_lang)
    if matches:
        system += "\n\n" + prompts.DATE_ANSWER_NOTE
    if plan.intent == "exercises":
        system += "\n\n" + prompts.EXERCISE_ANSWER_NOTE
    if plan.intent == "visit_brief":
        system += "\n\n" + prompts.VISIT_BRIEF_ANSWER_NOTE
    if stats.list_trimmed:
        system += "\n\n" + prompts.list_preview_note(router.LIST_PREVIEW_ROWS)
        turn_trace.record("list_preview", rows_hidden=stats.rows_hidden)
    budget = answer_budget(question, ROUTER_ANSWER_BUDGET)
    emit(ChatEvent("status", {"status": "writing"}))
    text = await _model_retry_short(
        system,
        user,
        stats,
        budget,
        prompts.SHORT_RETRY_NOTE,
        "router_answer",
        _live_answer(emit, stats, results, question, today, extra_sources),
    )

    async def regenerate(bad: list[str]) -> str:
        emit(ChatEvent("status", {"status": "writing"}))
        again = user + "\n\n" + prompts.regenerate_note(bad)
        cap = regenerate_budget(question, budget, plan.intent)
        return await _model(system, again, stats, cap, "regenerate")

    return text, results, regenerate, extra_sources


def _parse_action(raw: str) -> dict | None:
    try:
        obj = llm.parse_json_object(raw)
    except llm.LocalLLMAnswerError:
        return None
    action = obj.get("action")
    if action == "answer" and isinstance(obj.get("text"), str):
        return {"action": "answer", "text": obj["text"]}
    if action == "tool":
        name = obj.get("name") or obj.get("tool")
        if isinstance(name, str):
            args = obj.get("args")
            return {"action": "tool", "name": name, "args": {} if args is None else args}
    return None


# #1256 N1: list paging fields (counts and flags, never data)
_PAGING_KEYS = frozenset({"total_matches", "has_more", "next_offset", "paging_note"})
_COUNT_KEYS = frozenset({"total", "count", "duplicates_removed"}) | _PAGING_KEYS


def _has_data(obj) -> bool:
    """True when a tool result holds anything: a non-empty list or a value
    other than a count (``{"total": 0}`` and ``{}`` are empty)."""
    if isinstance(obj, list):
        return any(_has_data(v) for v in obj) if obj else False
    if isinstance(obj, dict):
        return any(_has_data(v) for k, v in obj.items() if k not in _COUNT_KEYS)
    return obj not in (None, "", 0, False)


def _sources_of(result: chat_tools.ToolResult) -> list[str]:
    """A tool result reduced to its sources (document ids with dates, or
    timeline dates): what an older result keeps in the JSON loop's prompt."""
    out: list[str] = []
    for c in chat_tools.citation_candidates([result]):
        if c.kind == "timeline":
            entry = f"timeline {c.date[:10]}" if c.date else "timeline"
        else:
            entry = f"doc {c.document_id}" + (f" {c.date[:10]}" if c.date else "")
        if entry not in out:
            out.append(entry)
        if len(out) >= 8:
            break
    return out


@dataclass
class _Step:
    shown: str  # the action as JSON
    result: chat_tools.ToolResult
    note: str
    full: str = ""  # the result capped at TOOL_RESULT_MODEL_BYTES
    short: str = ""  # the result summarised to its sources


def _step_text(step: _Step, summarised: bool) -> str:
    return f"\nYour action: {step.shown}\n{step.short if summarised else step.full}\n{step.note}"


def _render(head: str, steps: list[_Step], tail: str, stats: Stats) -> str:
    """The JSON loop's prompt: every step's tool result in full (each capped)
    while all of them fit ``TOOL_CONTEXT_BYTES``; past it the oldest are
    summarised to their sources first."""
    summarised = [False] * len(steps)

    def size() -> int:
        return sum(
            len((s.short if summed else s.full).encode())
            for s, summed in zip(steps, summarised, strict=True)
        )

    for i in range(len(steps)):
        if size() <= TOOL_CONTEXT_BYTES:
            break
        summarised[i] = True
    stats.tool_context_summarised = max(stats.tool_context_summarised, sum(summarised))
    body = "".join(_step_text(s, summed) for s, summed in zip(steps, summarised, strict=True))
    return head + body + tail


def _model_view(result: chat_tools.ToolResult) -> str:
    """One tool result as the JSON loop shows it: at most
    ``TOOL_RESULT_MODEL_BYTES`` (``fit`` drops the middle of the longest list
    with a marker, or cuts the text with one). ``fit`` shortens in place, so
    it works on a copy: citations still see the whole result."""
    text = result.text
    budget = model_budget(result.name)
    if result.ok and len(text.encode()) > budget:
        shown = chat_tools.model_data(result.data)  # a new copy: data stays whole
        if chat_tools.has_renderer(result.name):  # compact rows; omissions are written out
            text = chat_tools.render(result.name, shown, result.args, budget)
        else:
            text = chat_tools.fit(copy.deepcopy(shown), budget)
    return prompts.data_block(result.name, result.args, text)


def model_budget(name: str) -> int:
    """The JSON loop's cap for one tool result: a series (compact rows, #1020
    full series) keeps its own larger budget, so ~60 points are never cut;
    every other tool keeps ``TOOL_RESULT_MODEL_BYTES``."""
    if name == "fact_series":
        return chat_tools.SERIES_RESULT_MAX_BYTES
    return TOOL_RESULT_MODEL_BYTES


async def _json_path(db, frame, question, history, today, stats, emit, answer_lang):
    system = prompts.json_system(
        frame.patient_name,
        today,
        chat_tools.tools_text(),
        max_steps=MAX_STEPS,
        answer_lang=answer_lang,
    )
    head = prompts.history_block(history) + f"Question: {question}\n"
    budget = answer_budget(question, JSON_STEP_BUDGET)
    steps: list[_Step] = []
    notes = ""  # loop notes after the steps (invalid actions)
    results: list[chat_tools.ToolResult] = []
    seen: dict[str, chat_tools.ToolResult] = {}
    seen_texts: set[str] = set()
    empty_in_a_row = 0
    text = ""
    for step in range(MAX_STEPS):
        last = step == MAX_STEPS - 1
        tail = notes + ("\n" + prompts.LAST_STEP_NOTE + "\n" if last else "")
        emit(ChatEvent("status", {"status": "routing"}))
        raw = await _model_retry_short(
            system,
            _render(head, steps, tail, stats),
            stats,
            budget,
            prompts.SHORT_RETRY_JSON_NOTE,
            "json_step",
            _live_answer(emit, stats, results, question, today, as_json=True),
        )
        action = _parse_action(raw)
        turn_trace.record(
            "action",
            step=step,
            action=action["action"] if action else "invalid",
            name=turn_trace.cap(action.get("name"), 60) if action else None,
        )
        if action is None:
            stats.invalid_actions += 1
            notes += (
                "\n[note] That was not one valid JSON action. Reply with exactly one JSON "
                "object as specified.\n"
            )
            continue
        if action["action"] == "answer":
            text = action["text"].strip()
            break
        if last:  # no reply left to read a result: best effort below, never an error
            stats.max_steps_hit = True
            break
        key = json.dumps([action["name"], action["args"]], sort_keys=True, default=str)
        if key in seen:
            result = seen[key]
            note = "\n[note] You already called this tool with these arguments; answer now.\n"
            new_data = False
            turn_trace.record("tool_repeat", name=turn_trace.cap(result.name, 60))
        else:
            result = await _tool(db, action["name"], action["args"], stats, emit, frame)
            seen[key] = result
            results.append(result)
            note = ""
            new_data = result.ok and _has_data(result.data) and result.text not in seen_texts
            seen_texts.add(result.text)
        shown = json.dumps(
            {"action": "tool", "name": result.name, "args": result.args}, ensure_ascii=False
        )
        steps.append(
            _Step(
                shown,
                result,
                note,
                full=_model_view(result),
                short=prompts.summarised_block(result.name, result.args, _sources_of(result)),
            )
        )
        empty_in_a_row = 0 if new_data else empty_in_a_row + 1
        turn_trace.record(
            "step_result", step=step, new_data=new_data, empty_in_a_row=empty_in_a_row
        )
        if empty_in_a_row >= EMPTY_RESULTS_STOP:
            stats.early_stop = True  # nothing new twice: the not-found answer, no more calls
            break
    else:
        stats.max_steps_hit = True
    transcript = _render(head, steps, notes, stats)

    async def regenerate(bad: list[str]) -> str:
        emit(ChatEvent("status", {"status": "writing"}))
        prior = json.dumps({"action": "answer", "text": text}, ensure_ascii=False)
        again = (
            transcript
            + f"\nYour action: {prior}\n[note] {prompts.regenerate_note(bad)} Reply with "
            '{"action": "answer", "text": "..."}.\n'
        )
        action = _parse_action(
            await _model(system, again, stats, regenerate_budget(question, budget), "regenerate")
        )
        return action["text"].strip() if action and action["action"] == "answer" else ""

    if text:
        emit(ChatEvent("status", {"status": "writing"}))
    # nothing deterministic to add: the loop's tool arguments come from the
    # model, so they never ground its own answer
    return text, results, regenerate, []


# ── #1071: one page-text search for an uncited JSON-loop answer ──

# folded question and filler words of five or more letters (shorter words are
# never search terms): asking words, "records" / "documents", politeness
_QUESTION_STOP = frozenset({
    "ktory", "ktora", "ktore", "ktoru", "ktoreho", "kolko", "akeho", "akych",
    "prosim", "viete", "mozete", "povedat", "povedz", "povedzte", "napis", "napiste",
    "zaznamoch", "zaznamy", "zaznamov", "dokumentoch", "dokumenty", "dokument",
    "dokumentov", "sprave", "spravy", "mojich", "mojej", "mojom", "nieco", "nejaky",
    "nejaka", "nejake", "vlastne", "ktery", "ktera", "ktere", "kolik",
    "which", "where", "there", "about", "please", "records", "record", "document",
    "documents", "would", "could", "should", "their", "files", "anything",
})  # fmt: skip


def text_search_terms(question: str) -> str | None:
    """The page-text search of an uncited answer, from the QUESTION alone:
    its content words (folded, five or more letters, no asking / filler
    words), one per stem, the ``TEXT_SEARCH_MAX_TERMS`` longest, each cut to
    its ``_stem`` so a declined form still matches the printed one ("krvnú
    skupinu" finds "Krvná skupina"; the search is a substring AND). None when
    the question holds no such word. A stem keeps the question's own letters
    (lower case, diacritics kept: page text is printed with them and the
    search is a plain ``LIKE``), so "očkovanie" searches "očkov", never the
    folded "ockov" that no Slovak page holds."""
    words: dict[str, tuple[str, str]] = {}
    for raw in re.findall(r"[^\W\d_]{5,}", (question or "").casefold()):
        w = grounding.fold(raw)
        if not re.fullmatch(r"[a-z]{5,}", w) or w in _QUESTION_STOP:
            continue
        stem = _stem(w)
        term = raw[: len(stem)] if grounding.fold(raw[: len(stem)]) == stem else stem
        words.setdefault(stem, (w, term))
    if not words:
        return None
    longest = sorted(words.items(), key=lambda kv: -len(kv[1][0]))[:TEXT_SEARCH_MAX_TERMS]
    keep = {stem for stem, _w in longest}
    return " ".join(term for stem, (_w, term) in words.items() if stem in keep)


def _search_already_hit(results: list[chat_tools.ToolResult], terms: str) -> bool:
    """True when a page-text search of this turn already returned what the
    retry would: the same search text, or a hit whose page snippet holds
    every one of ``terms`` (the model saw that page and still answered
    without it, so a second search adds nothing)."""
    needles = [t.casefold() for t in terms.split()]
    for r in results:
        if r.name != "search_documents" or not r.args.get("text"):
            continue
        if sorted(str(r.args["text"]).casefold().split()) == sorted(needles):
            return True
        for c in chat_tools.citation_candidates([r]):
            low = (c.match_text or "").casefold()
            if low and all(n in low for n in needles):
                return True
    return False


async def _no_regenerate(_bad: list[str]) -> str:
    return ""  # the retry gets no second regeneration: prune, else not found


async def _text_search_retry(db, frame, question, history, today, stats, emit, lang, results):
    """#1071: the JSON loop answered without any citable row (the blood
    group: ``fact_catalog`` holds no such fact, the page prints it). ONE ``search_documents`` for
    the question's own words (``text_search_terms``; never a model-chosen
    argument) and, if it returns citable rows, ONE more answer call on that
    result alone. Returns (text, results with the search) or None.

    It also runs after a page-text search of the model's own whose words
    missed the page (a declined form such as "krvnú skupinu" is a substring
    of no page, an English "blood group" of no Slovak one): it is skipped
    only when a search of the turn already returned that page
    (``_search_already_hit``)."""
    terms = text_search_terms(question)
    if terms is None or _search_already_hit(results, terms):
        return None
    result = await _tool(
        db, "search_documents", {"text": terms, "limit": TEXT_SEARCH_LIMIT}, stats, emit, frame
    )
    turn_trace.record("text_search_retry", ok=result.ok)
    if not (result.ok and chat_tools.citation_candidates([result])):
        return None
    stats.text_search_retry = True
    system = prompts.json_system(
        frame.patient_name,
        today,
        chat_tools.tools_text(),
        max_steps=MAX_STEPS,
        answer_lang=lang,
    )
    head = prompts.history_block(history) + f"Question: {question}\n"
    action_shown = {"action": "tool", "name": result.name, "args": result.args}
    step = _Step(
        json.dumps(action_shown, ensure_ascii=False),
        result,
        "",
        full=_model_view(result),
        short=prompts.summarised_block(result.name, result.args, _sources_of(result)),
    )
    emit(ChatEvent("status", {"status": "writing"}))
    raw = await _model_retry_short(
        system,
        _render(head, [step], "\n" + prompts.TEXT_SEARCH_NOTE + "\n", stats),
        stats,
        answer_budget(question, JSON_STEP_BUDGET),
        prompts.SHORT_RETRY_JSON_NOTE,
        "text_search",
    )
    action = _parse_action(raw)
    if not action or action["action"] != "answer" or not action["text"].strip():
        return None
    return action["text"].strip(), [*results, result]


# ── #1020 date questions: which result belongs to which asked day ──


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _rows_of(results: list[chat_tools.ToolResult]) -> list[tuple[str, list[date]]]:
    """(label, days) of every document and timeline row of the results."""
    out: list[tuple[str, list[date]]] = []
    for r in results:
        if not r.ok or not isinstance(r.data, dict):
            continue
        if r.name == "search_documents":
            for d in r.data.get("documents") or []:
                if not isinstance(d, dict) or not isinstance(d.get("id"), int):
                    continue
                events = d.get("event_dates") or []
                days = [_day(d.get("document_date")), *(_day(x) for x in events)]
                out.append((f"doc {d['id']}", [x for x in days if x]))
        elif r.name == "timeline":
            for row in r.data.get("rows") or []:
                if not isinstance(row, dict) or row.get("kind") == "document":
                    continue  # a document row: the search lists it with its own days
                if day := _day(row.get("at")):
                    did = row.get("source_document_id")
                    kind = str(row.get("kind") or "event")[:20]
                    ref = f" doc {did}" if isinstance(did, int) else ""
                    out.append((f"{kind}{ref}", [day]))
    return out


def searched_days(calls: list[tuple[str, dict]]) -> str:
    """Every day the router's date plan searched (``date_from`` … ``date_to``
    of its own calls, built from the question and today, never by the model):
    a grounding source, so "nothing on <the neighbouring day>" is grounded."""
    days: list[str] = []
    for _name, args in calls:
        lo, hi = _day(args.get("date_from")), _day(args.get("date_to"))
        if lo is None or hi is None or (hi - lo).days > SEARCHED_DAYS_MAX:
            continue
        days += [(lo + timedelta(days=i)).isoformat() for i in range((hi - lo).days + 1)]
    return "Searched days: " + " ".join(dict.fromkeys(days))


def date_matches(windows: list[tuple[str, str]], results) -> tuple[str, bool]:
    """(the block telling the model which rows belong to which asked day,
    whether anything is on or next to an asked day). A row is ``exact`` for
    the first window holding one of its days (document date, a sample or
    visit day of its facts, a timeline date), else ``neighbouring`` for the
    first window within ``router.DATE_PAD_DAYS`` of one."""
    asked = [(a, b) for w in windows if (a := _day(w[0])) and (b := _day(w[1]))]
    pad = timedelta(days=router.DATE_PAD_DAYS)
    exact: dict[int, list[str]] = {i: [] for i in range(len(asked))}
    near: dict[int, list[str]] = {i: [] for i in range(len(asked))}
    found = False
    for label, days in _rows_of(results):
        bucket = exact
        slot = next((i for i, (a, b) in enumerate(asked) if any(a <= d <= b for d in days)), None)
        if slot is None:
            bucket = near
            slot = next(
                (i for i, (a, b) in enumerate(asked) if any(a - pad <= d <= b + pad for d in days)),
                None,
            )
        if slot is None:
            continue
        found = True
        shown = f"{label} ({', '.join(sorted({d.isoformat() for d in days}))})"
        if shown not in bucket[slot]:
            bucket[slot].append(shown)
    lines = ["Asked days (each searched one day before and after):"]
    for i, (a, b) in enumerate(asked):
        day = a.isoformat() if a == b else f"{a.isoformat()} to {b.isoformat()}"
        lines.append(
            f"- {day}: exact: {'; '.join(exact[i][:12]) or 'none'} | neighbouring day: "
            f"{'; '.join(near[i][:12]) or 'none'}"
        )
    return "\n".join(lines), found


def _searched_windows(results: list[chat_tools.ToolResult]) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    for r in results:
        lo, hi = _day(r.args.get("date_from")), _day(r.args.get("date_to"))
        if lo is None and hi is None:
            continue
        w = (lo or hi, hi or lo)
        if w not in out:
            out.append(w)
    return out


def _nearest(doc_days, windows) -> tuple[tuple[str, int] | None, tuple[str, int] | None]:
    """The newest document before the earliest searched day and the oldest
    after the latest one (``Vocab.doc_days``, oldest first)."""
    lo = min(a for a, _b in windows).isoformat()
    hi = max(b for _a, b in windows).isoformat()
    before = next((x for x in reversed(doc_days) if x[0] < lo), None)
    after = next((x for x in doc_days if x[0] > hi), None)
    return before, after


def _not_found_text(
    results: list[chat_tools.ToolResult], lang: str, doc_days: list | None = None
) -> str:
    """The deterministic not-found answer: what was searched (tools and, for a
    date search, the searched days), the nearest documents before and after
    those days, and the documents seen."""
    lang = language.phrase_lang(lang)
    names = list(dict.fromkeys(r.name for r in results))
    searched = ", ".join(names) if names else prompts.NOTHING_SEARCHED[lang]
    lines = [prompts.NOT_FOUND[lang]]
    windows = _searched_windows(results)
    if windows:
        shown = ", ".join(dates.window_text(a, b, lang) for a, b in windows[:6])
        lines.append(f"{prompts.SEARCHED_DATES[lang]} {shown}.")
    lines.append(f"{prompts.SEARCHED[lang]}: {searched}.")
    if windows and doc_days:
        before, after = _nearest(doc_days, windows)
        near = [f"[doc {x[1]}, {x[0]}] ({word[lang]})"
                for x, word in ((before, prompts.BEFORE), (after, prompts.AFTER)) if x]  # fmt: skip
        if near:
            lines.append(f"{prompts.NEAREST_DOCUMENTS[lang]}: {', '.join(near)}.")
    docs: list[str] = []
    for c in chat_tools.citation_candidates(results):
        if c.document_id is None:
            continue
        entry = f"[doc {c.document_id}" + (f", {c.date[:10]}" if c.date else "") + "]"
        if entry not in docs:
            docs.append(entry)
    if docs:
        lines.append(f"{prompts.DOCUMENTS_SEEN[lang].capitalize()}: {', '.join(docs[:5])}.")
    return "\n".join(lines)


_DOC_REF = re.compile(r"\bdoc\w*\s*#?\s*(\d+)")


def _cited(candidates) -> list[dict]:
    """Citation events (deduplicated, at most ``MAX_CITATIONS``). ``kind`` is
    ``document`` or ``timeline`` (a timeline row with no source document: a
    date and a label, ``document_id`` None)."""
    out, keys = [], set()
    for c in candidates:
        key = (c.kind, c.document_id, c.page, c.label, c.date)
        if key in keys:
            continue
        keys.add(key)
        out.append({
            "kind": c.kind, "document_id": c.document_id, "page": c.page, "label": c.label,
            "date": c.date, "evidence": c.evidence, "verification": c.verification,
            "verification_label": c.verification_label,
            "unverified": c.verification == "unverified",
            # #1052: the row's own source (``_label_citations`` completes it)
            "fact_id": c.fact_id, "date_kind": c.date_kind, "date_precision": c.date_precision,
            "drive_url": c.drive_url, "dashboard_url": c.dashboard_url,
        })  # fmt: skip
        if len(out) >= MAX_CITATIONS:
            break
    return out


def _citations(text: str, results: list[chat_tools.ToolResult]) -> list[dict]:
    answer_tokens = set(grounding.tokens(text))
    refs = {int(m) for m in _DOC_REF.findall(grounding.fold(text))}
    scored: list[tuple[int, int, chat_tools.Candidate]] = []
    for i, c in enumerate(chat_tools.citation_candidates(results)):
        value_hit = bool(set(grounding.tokens(" ".join(c.values[:1]))) & answer_tokens)
        date_hit = bool(set(grounding.tokens(c.date or "")) & answer_tokens)
        score = 2 * value_hit + date_hit + (c.document_id is not None and c.document_id in refs)
        if score:
            scored.append((-score, i, c))
    return _cited(c for _s, _i, c in sorted(scored, key=lambda t: (t[0], t[1])))


_LABEL_STOP = frozenset({"other", "labs", "report", "unknown", "document", "dokument", "sprava"})
FALLBACK_PER_RESULT = 3


def _label_words(label: str | None) -> set[str]:
    words = re.findall(r"[a-z]{5,}", grounding.fold(label or ""))
    return {w for w in words if w not in _LABEL_STOP}


SNIPPET_MIN_SHARED_WORDS = 2  # #1061: answer words a search snippet must hold


def _snippet_hit(snippet: str | None, answer_words: set[str]) -> bool:
    """A search hit's page-text snippet supports the answer when it holds at
    least ``SNIPPET_MIN_SHARED_WORDS`` of the answer's label words (the
    ``_label_words`` rule: five or more letters, folded, no stop words),
    compared by ``_stem`` so a declined form counts ("skupina" / "skupinu",
    "krvná" / "krvnú")."""
    if not snippet:
        return False
    stems = {_stem(w) for w in _label_words(snippet)}
    shared = {_stem(w) for w in answer_words if w not in _LABEL_STOP} & stems
    return len(shared) >= SNIPPET_MIN_SHARED_WORDS


def _stem(word: str) -> str:
    """Five letters for a word of seven or more, else four: a Slovak case
    ending reaches into the fifth letter of a short word ("krvna" / "krvnu" /
    "krvnej" all give "krvn", "skupina" / "skupinu" / "skupiny" give "skupi";
    #1071, the blood-group answer whose declined label lost its citation)."""
    return word[:5] if len(word) >= 7 else word[:4]


def _fallback_citations(text: str, results: list[chat_tools.ToolResult], route: str) -> list[dict]:
    """Citations when no row matched the answer's values, dates or document
    ids: (1) the rows of every tool result that holds a number or date of the
    answer; (2) the rows whose label words the answer repeats, or whose
    page-text snippet (a search hit, #1061) holds at least two of the answer's
    words, cited at the page that matched; (3) on the
    planned route, the nearest planned row. Empty = nothing supports it."""
    answer_tokens = set(grounding.tokens(text))
    picked: list[chat_tools.Candidate] = []
    if answer_tokens:
        for r in results:
            if r.ok and answer_tokens & grounding.pool([r.text]):
                picked += chat_tools.citation_candidates([r])[:FALLBACK_PER_RESULT]
    if not picked:
        words = set(re.findall(r"[a-z]{5,}", grounding.fold(text)))
        picked = [
            c
            for c in chat_tools.citation_candidates(results)
            if _label_words(c.label) & words or _snippet_hit(c.match_text, words)
        ]
    if not picked and route == "router:planned":
        rows = [
            c
            for r in results
            if r.name == "timeline"
            for c in chat_tools.citation_candidates([r])
            if c.date
        ]
        picked = sorted(rows, key=lambda c: c.date)[:1]
    return _cited(picked)


# #1052: the chip label lives in ``source_refs`` (one implementation for every
# channel); these names stay for the callers and tests of #1050.
_safe_title = source_refs.safe_title
doc_label = source_refs.doc_label


async def _label_citations(db, pid: str, citations: list[dict], frame: Frame) -> None:
    """Complete every citation with its SourceRef (``source``, #1051) and the
    chip fields ``doc_label`` / ``doc_label_en`` / ``doc_category`` /
    ``doc_date``. One read of this patient's documents (a foreign id is
    simply missing and gets the generic label and no Drive link)."""
    ids = [c.get("document_id") for c in citations if isinstance(c.get("document_id"), int)]
    try:
        rows = await source_refs.document_rows(db, pid, ids)
    except Exception as exc:  # noqa: BLE001 - a label never breaks the answer
        logger.warning("chat: citation label read failed (%s)", type(exc).__name__)
        rows = {}
    for c in citations:
        did = c.get("document_id")
        row = rows.get(did) if isinstance(did, int) else None
        ref = source_refs.build(
            row,
            document_id=did,
            fact_id=c.get("fact_id"),
            page=c.get("page"),
            evidence=c.get("evidence"),
            date=c.get("date"),
            date_kind=c.get("date_kind"),
            date_precision=c.get("date_precision"),
            verification=c.get("verification"),
            verification_label=c.get("verification_label"),
            patient_tokens=frame.patient_tokens,
        )
        c["source"] = ref
        c["drive_url"], c["dashboard_url"] = ref["drive_url"], ref["dashboard_url"]
        if ref["verification"] == "unverified" and not c.get("unverified"):
            # a visit transcript (speech to text) is never a printed record
            # (``source_refs.spoken_verification``): the chip says unverified
            c["verification"], c["verification_label"] = "unverified", ref["verification_label"]
            c["unverified"] = True
        if isinstance(did, int):
            c["doc_label"], c["doc_label_en"] = doc_label(row, frame.patient_tokens)
            c["doc_category"] = (row or {}).get("category")
            c["doc_date"] = source_refs.document_date(row)[0]


async def _guard(
    text, results, question, today, regenerate, stats, lang, doc_days=None, extra_sources=()
) -> str:
    """Empty-answer and grounding guards; returns the text to show.

    ``extra_sources``: deterministic text the path showed the model besides the
    tool results (the date plan's "Asked days" summary and searched days,
    built only from the question, today and the tool results)."""
    if not text.strip():
        stats.result, stats.not_found_reason = "not_found", _empty_reason(stats, results)
        turn_trace.record("empty_answer", reason=stats.not_found_reason)
        return _not_found_text(results, lang, doc_days)
    sources = [r.text for r in results] + [question, today, *extra_sources]
    chat_tools.record_sources(list(extra_sources))
    check = grounding.check(text, sources)
    stats.grounding["checked"] += check.checked
    stats.grounding["computed_allowed"] += check.computed_allowed
    _trace_check(1, check)
    if check.ok:
        return text
    _count_ungrounded(stats, check)
    # the cheap repair first: drop the one line / sentence with the bad token
    pruned = grounding.prune(text, check.ungrounded, sources)
    turn_trace.record("grounding_prune", pruned=pruned is not None)
    if pruned is not None:
        stats.grounding["pruned"] += 1
        return pruned
    stats.grounding["regenerated"] += 1
    text = await regenerate(check.ungrounded)
    if not text.strip():
        stats.result, stats.not_found_reason = "not_found", "grounding"
        turn_trace.record("empty_answer", reason="grounding")
        return _not_found_text(results, lang, doc_days)
    check = grounding.check(text, sources)
    stats.grounding["checked"] += check.checked
    stats.grounding["computed_allowed"] += check.computed_allowed
    _trace_check(2, check)
    if check.ok:
        return text
    _count_ungrounded(stats, check)
    stats.grounding["replaced"] += 1
    stats.result, stats.not_found_reason = "grounding_replaced", "grounding"
    return _not_found_text(results, lang, doc_days)


def _count_ungrounded(stats: Stats, check) -> None:
    """Ungrounded tokens of one failed check: the total and one count per shape."""
    stats.grounding["ungrounded"] += len(check.ungrounded)
    for tok in check.ungrounded:
        stats.grounding[f"ungrounded_{grounding.shape(tok)}"] += 1


def _trace_check(attempt: int, check) -> None:
    """#1049: one grounding check with the offending tokens themselves (why a
    turn was pruned / regenerated / replaced; encrypted, owner only)."""
    turn_trace.record(
        "grounding",
        attempt=attempt,
        ok=check.ok,
        checked=check.checked,
        computed_allowed=check.computed_allowed,
        ungrounded=turn_trace.tokens(check.ungrounded),
    )


def _empty_reason(stats: Stats, results: list[chat_tools.ToolResult]) -> str:
    """Why the answer came back empty (a code for the scorecard and ``done``)."""
    if stats.finish_reason == "length":
        return "truncated"
    if stats.finish_reason == "answer_error":
        return "answer_error"
    if stats.early_stop:
        return "early_stop"
    if stats.max_steps_hit:
        return "max_steps"
    return "no_data"


def _route_tagger(
    emit: Callable[[ChatEvent | None], None], kind: str
) -> Callable[[ChatEvent | None], None]:
    """``emit`` that adds ``route`` (a route kind code) to every status event."""

    def routed(ev: ChatEvent | None) -> None:
        if ev is not None and ev.type == "status":
            ev = ChatEvent("status", {**ev.data, "route": kind})
        emit(ev)

    return routed


def _trace_route(plan, stats: Stats, detected, today: str, history_turns: int) -> None:
    """#1049: the router decision (intent, planned calls with their arguments,
    the parsed date windows) into the owner-only trace."""
    if turn_trace.current() is None:
        return
    if plan is None:
        turn_trace.record(
            "route",
            route="json",
            detected_lang=detected,
            dates_parsed=stats.dates_parsed,
            history_turns=history_turns,
        )
        return
    turn_trace.record(
        "route",
        route=f"router:{plan.intent}",
        intent=plan.intent,
        detected_lang=detected,
        today=today,
        dates_parsed=stats.dates_parsed,
        windows=[list(w) for w in plan.windows][:20],
        calls=[{"name": n, "args": turn_trace.clean_args(a)} for n, a in plan.calls][:10],
        detail_newest=plan.detail_newest,
        history_turns=history_turns,
    )


async def _store_trace(
    db,
    pid: str,
    trace,
    stats: Stats,
    t0: float,
    lang: str,
    citations: list[dict] | None = None,
    doc_ids: list[int] | None = None,
    error: str | None = None,
    exception: str | None = None,
) -> str | None:
    """#1049: the turn's end state into the trace, then sealed and stored
    (``chat_trace.store`` never raises). Returns the trace id, or None."""
    if trace is None:
        return None
    trace.summary.update(
        route=stats.route,
        result=stats.result if error is None else "error",
        not_found_reason=stats.not_found_reason,
        uncited_replaced=stats.uncited_replaced,
        citations=[
            {k: c.get(k) for k in ("kind", "document_id", "page", "fact_id") if c.get(k)}
            for c in (citations or [])
        ][:MAX_CITATIONS],
        doc_ids=list(doc_ids or [])[:MAX_LINKABLE_IDS],
        error=error,
        exception=exception,
        counts={
            k: getattr(stats, k)
            for k in (
                "model_calls",
                "tool_calls",
                "tool_errors",
                "invalid_actions",
                "truncated",
                "tool_context_summarised",
                "prompt_tokens",
                "completion_tokens",
                "reasoning_tokens",
                "lane_timeouts",
                "bare_refusals",
            )
        },
        flags={
            k: getattr(stats, k)
            for k in (
                "max_steps_hit",
                "early_stop",
                "retried_short",
                "retried_bare_refusal",
                "date_intent",
                "text_search_retry",
            )
        },
        grounding=dict(stats.grounding),
        lane_wait_seconds=stats.lane_wait_seconds,
        finish_reason=stats.finish_reason,
        model=llm.model_for("chat"),
        answer_lang=lang,
        seconds=round(time.monotonic() - t0, 2),
    )
    return await chat_trace.store(db, patient_id=pid, trace=trace.as_dict())


async def _turn(
    db,
    pid,
    principal,
    messages,
    lang,
    detected,
    emit: Callable[[ChatEvent | None], None],
    live: bool = False,
):
    """One turn. ``lang`` = the language to answer in; ``detected`` = the
    question's detected language or None (the router only takes SK/EN)."""
    t0 = time.monotonic()
    stats = Stats()
    _LIVE_SINCE.set(t0 if live else None)  # this task only
    phrase_lang = language.phrase_lang(lang)
    error_code: str | None = None
    # #1049: the owner-only trace (CHAT_TRACE_MODE=owner); never for the
    # background scorecard. ``trace_id`` is only set once the trace is stored.
    trace = turn_trace.start() if chat_trace.enabled() and not _background() else None
    trace_id: str | None = None
    try:
        with chat_scope(pid), cloud_guard.local_only(CHAT_JOB):
            emit(ChatEvent("status", {"status": "queued"}))
            frame = await _frame(db, pid)
            question, history = messages[-1]["content"], messages[:-1]
            today = _today()
            emit(ChatEvent("status", {"status": "routing"}))
            citations: list[dict] = []
            doc_ids: list[int] = []  # #1051: ids the answer may link inline
            if router.other_person(question, frame.vocab.allowed_names, detected):
                stats.route, stats.result = "refused", "refused"
                turn_trace.record("route", route="refused", reason="other_person")
                shown = prompts.REFUSE_OTHER_PERSON[phrase_lang]
            elif router.clinical_advice(question):
                # #1249: a clinical judgement or advice, refused with no model call
                stats.route, stats.result = "refused", "refused"
                turn_trace.record("route", route="refused", reason="clinical_advice")
                shown = prompts.REFUSE_CLINICAL_ADVICE[phrase_lang]
            else:
                stats.dates_parsed = len(dates.parse(question, today, frame.vocab.data_days()))
                plan = router.route(question, frame.vocab, today, detected)
                # #1026: every later status names the route kind (router | json)
                # so the adapter can update its ETA once the route is known
                routed = _route_tagger(emit, "router" if plan is not None else "json")
                _trace_route(plan, stats, detected, today, len(history))
                if plan is not None:
                    stats.route = f"router:{plan.intent}"
                    stats.date_intent = plan.intent == "documents_on_dates"
                    text, results, regen, extra = await _router_path(
                        db, frame, plan, question, history, today, stats, routed, lang
                    )
                else:
                    text, results, regen, extra = await _json_path(
                        db, frame, question, history, today, stats, routed, lang
                    )
                doc_days = frame.vocab.doc_days
                shown = await _guard(
                    text, results, question, today, regen, stats, lang, doc_days, extra
                )
                # #1071: a JSON loop that came back EMPTY (the model saw no row
                # with the fact and wrote nothing) gets the same one page-text
                # search as an uncited answer; truncation / errors / grounding
                # keep their own not-found
                empty_json = (
                    plan is None
                    and stats.result == "not_found"
                    and stats.not_found_reason in RETRY_EMPTY_REASONS
                )
                if stats.result == "answered" or empty_json:
                    citations = (
                        []
                        if empty_json
                        else _citations(shown, results)
                        or _fallback_citations(shown, results, stats.route)
                    )
                    if not citations and plan is None:
                        retried = await _text_search_retry(
                            db, frame, question, history, today, stats, routed, lang, results
                        )
                        if retried is not None:
                            text, results = retried
                            if empty_json:
                                stats.result, stats.not_found_reason = "answered", None
                            shown = await _guard(
                                text, results, question, today, _no_regenerate, stats, lang,
                                doc_days, extra,
                            )  # fmt: skip
                            if stats.result == "answered":
                                citations = _citations(shown, results) or _fallback_citations(
                                    shown, results, stats.route
                                )
                    if citations:
                        await _label_citations(db, pid, citations, frame)
                    elif stats.result == "answered":  # invariant: an answer names its source
                        stats.result, stats.uncited_replaced = "not_found", True
                        # #1026: ``uncited`` only when the tools returned rows
                        # that could have been cited; no row at all (an empty
                        # timeline, a failed tool) is ``no_data``
                        stats.not_found_reason = (
                            "uncited" if chat_tools.citation_candidates(results) else "no_data"
                        )
                        shown = _not_found_text(results, lang, doc_days)
                doc_ids = linkable_ids(shown, results, citations, doc_days)
            if stats.live_chars:
                stats.live_kept = shown[: stats.live_chars].rstrip() == _LIVE_TEXT.get().rstrip()
            emit(ChatEvent("delta", {"text": shown}))
            if stats.result == "answered" and stats.rows_hidden:
                # #1063: the count of the rows the model did not see, from the
                # tool result (never the model's), like the disclaimer
                more = prompts.more_rows(stats.rows_hidden, phrase_lang, source_refs.DASHBOARD_URL)
                emit(ChatEvent("delta", {"text": "\n\n" + more}))
            if any(c["unverified"] for c in citations):
                emit(ChatEvent("delta", {"text": "\n\n" + prompts.UNVERIFIED_NOTE[phrase_lang]}))
            for c in citations:
                emit(ChatEvent("citation", c))
            emit(ChatEvent("delta", {"text": "\n\n" + prompts.DISCLAIMER[phrase_lang]}))
            trace_id = await _store_trace(db, pid, trace, stats, t0, lang, citations, doc_ids)
            emit(
                ChatEvent(
                    "done",
                    {
                        **_done(stats, t0, len(citations), lang),
                        "doc_ids": doc_ids,
                        "trace_id": trace_id,
                    },
                )
            )
    except ModelUnavailableError as exc:
        error_code = exc.code
        cause = exc.__cause__
        trace_id = await _store_trace(
            db,
            pid,
            trace,
            stats,
            t0,
            lang,
            error=error_code,
            exception=type(cause).__name__ if cause else None,
        )
        err = _error(exc.code, lang)
        # counts only: how long the turn waited for a model slot (scorecard #1025)
        err.data.update(lane_wait_seconds=stats.lane_wait_seconds,
                        lane_timeouts=stats.lane_timeouts,
                        bare_refusals=stats.bare_refusals,
                        retried_bare_refusal=stats.retried_bare_refusal)  # fmt: skip
        if trace_id:
            err.data["trace_id"] = trace_id
        emit(err)
    except asyncio.CancelledError:
        error_code = "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001 - one failed turn never takes the caller down
        error_code = "internal_error"
        logger.warning("chat: turn failed (%s)", type(exc).__name__)
        trace_id = trace_id or await _store_trace(
            db, pid, trace, stats, t0, lang, error=error_code, exception=type(exc).__name__
        )
        err = _error("internal_error", lang)
        if trace_id:
            err.data["trace_id"] = trace_id
        emit(err)
    finally:
        seconds = time.monotonic() - t0
        logger.info(
            "chat turn: route=%s result=%s model_calls=%d tool_calls=%d tool_errors=%d "
            "invalid_actions=%d grounding=%s seconds=%.1f model=%s error=%s lang=%s trace=%s",
            stats.route, stats.result, stats.model_calls, stats.tool_calls, stats.tool_errors,
            stats.invalid_actions, json.dumps(stats.grounding, sort_keys=True), seconds,
            llm.model_for("chat"), error_code, lang, trace_id or "-",
        )  # fmt: skip
        if error_code != "cancelled":
            await _audit(db, pid, principal, stats, seconds, error_code, lang)
        emit(None)


MAX_LINKABLE_IDS = 50


def linkable_ids(shown: str, results, citations: list[dict], doc_days=None) -> list[int]:
    """Document ids an inline "[doc N]" of this answer may link (#1051): the
    citations' and this turn's tool results' ids, plus, in the server-built
    not-found text, the patient's own nearest documents (``doc_days``). An id
    the model wrote that none of these named is never linked. Ids only."""
    ids = {c.get("document_id") for c in citations}
    ids |= {c.document_id for c in chat_tools.citation_candidates(results)}
    if not citations:  # the not-found text (server-built) names the nearest own documents
        own = {i for _d, i in doc_days or []}
        ids |= {int(m) for m in _DOC_REF.findall(grounding.fold(shown))} & own
    return sorted(i for i in ids if isinstance(i, int) and i > 0)[:MAX_LINKABLE_IDS]


def _done(stats: Stats, t0: float, n_citations: int, lang: str) -> dict:
    data = asdict(stats)
    data.update({
        "seconds": round(time.monotonic() - t0, 2),
        "model": llm.model_for("chat"),
        "citations": n_citations,
        "disclaimer": prompts.phrase(prompts.DISCLAIMER, lang),
        "answer_lang": lang,
        "phrase_lang": language.phrase_lang(lang),
    })  # fmt: skip
    return data


SIGNAL_PRINCIPAL_PREFIX = "signal:"
SCORECARD_PRINCIPAL_PREFIX = "chat-scorecard"


def turn_identity(principal: str) -> tuple[str, str, str | None]:
    """(channel, auth_method, caller hash) of a chat turn's principal (#709).

    * the background scorecard (``chat-scorecard:<row>``, or any turn in the
      scorecard's background context): ``scorecard``, no caller;
    * Signal (``signal:<sender hash prefix>``): ``signal``, the caller is that
      keyed sender hash prefix itself (never a number);
    * otherwise the dashboard session e-mail: ``dashboard`` /
      ``dashboard_session``, the caller its keyed ``caller_email_hash``.
    """
    p = principal or ""
    if _background() or p.startswith(SCORECARD_PRINCIPAL_PREFIX):
        return "scorecard", "scorecard", None
    if p.startswith(SIGNAL_PRINCIPAL_PREFIX):
        return "signal", "signal", p[len(SIGNAL_PRINCIPAL_PREFIX) :] or None
    try:
        from oncofiles.secrets_keys import caller_email_hash

        caller = caller_email_hash(p)
    except Exception:  # noqa: BLE001 - no key configured: no hash
        caller = None
    return "dashboard", "dashboard_session", caller


def turn_result(stats: Stats, error_code) -> str:
    """answered | not_found | refused | error (``usage.CHAT_TURN_RESULTS``)."""
    if error_code is not None:
        return "error"
    if stats.result in ("answered", "refused"):
        return stats.result
    return "not_found"  # not_found, grounding_replaced: the safe not-found text


async def _audit(db, pid, principal, stats: Stats, seconds: float, error_code, lang=None) -> None:
    """One ``activity_log`` row per turn: counts and codes, the caller as a keyed hash.

    #709: ``auth_method``, ``caller_email_hash``, ``result`` and ``channel``
    are columns too, so a turn can be attributed and counted per result.
    """
    from oncofiles.models import ActivityLogEntry

    channel, auth_method, caller = turn_identity(principal)
    summary = {
        "route": stats.route,
        "result": stats.result if error_code is None else "error",
        "error": error_code,
        "model_calls": stats.model_calls,
        "tool_calls": stats.tool_calls,
        "tool_errors": stats.tool_errors,
        "invalid_actions": stats.invalid_actions,
        "grounding": stats.grounding,
        "truncated": stats.truncated,
        "early_stop": stats.early_stop,
        "uncited_replaced": stats.uncited_replaced,
        "finish_reason": stats.finish_reason,
        "reasoning_tokens": stats.reasoning_tokens,
        "retried_short": stats.retried_short,
        "bare_refusals": stats.bare_refusals,
        "retried_bare_refusal": stats.retried_bare_refusal,
        "not_found_reason": stats.not_found_reason,
        "lane_wait_seconds": stats.lane_wait_seconds,
        "lane_timeouts": stats.lane_timeouts,
        "model": llm.model_for("chat"),
        "answer_lang": lang,
        "date_intent": stats.date_intent,
        "dates_parsed": stats.dates_parsed,
        "date_args_normalized": stats.date_args_normalized,
        "tool_trace": stats.tool_trace,
    }
    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="chat",
                agent_id=AUDIT_AGENT_BACKGROUND if _background() else AUDIT_AGENT,
                tool_name="chat_turn",
                input_summary=json.dumps({"caller_email_hash": caller}),
                output_summary=json.dumps(summary, sort_keys=True),
                duration_ms=int(seconds * 1000),
                status="ok" if error_code is None else "error",
                auth_method=auth_method,
                caller_email_hash=caller,
                result=turn_result(stats, error_code),
                channel=channel,
            )
        )
    except Exception as exc:  # noqa: BLE001 - the audit never changes the answer
        logger.warning("chat: audit row failed (%s)", type(exc).__name__)
