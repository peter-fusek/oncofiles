"""Minimal client for the local OpenAI-compatible LLM (LM Studio) (#565).

Decision 2026-11-07: OCR — and, by extension, classification — of curated
folders runs on a local vision model on the self-hosted server, so medical
document content never leaves it. Plain ``httpx`` against
``/chat/completions``; no SDK dependency.

The model "thinks" by default; ``/no_think`` is sent in the system prompt
(and, with ``thinking=False``, in the last user message, #689) and any
``<think>`` block or echoed ``/no_think`` is stripped from the answer.
With ``LLM_REASONING_MARKER`` (#770) no ``/no_think`` is sent; thinking-off
calls end the system message with ``REASONING_OFF_MARKER`` instead. An
explicit ``thinking=True`` call (#926, classification) never carries
``/no_think`` nor the off-marker: its reasoning must not hang on a template
that might one day honour the soft switch.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ipaddress
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from urllib.parse import urlsplit

import httpx

from oncofiles import cloud_guard, config, llm_usage
from oncofiles.curated import llm_config, llm_lanes

logger = logging.getLogger(__name__)

# #1025: the chat scorecard runs the REAL chat core, which calls ``chat`` itself
# (its own lane, no model argument). Inside ``scorecard_call_overrides`` every
# call of THAT context (the scorecard job's task, the core's turn task it
# spawns and their ``to_thread`` workers, which copy the context) goes to the
# background lane, so a scorecard never takes the slot reserved for a person
# waiting in a chat, and gets the job's model override when the caller passed
# none. A ContextVar, never module state or config: production calls outside
# that context are unchanged (lock tests in tests/test_1025_chat_scorecard.py).
_JOB_OVERRIDES: ContextVar[dict | None] = ContextVar("oncofiles_llm_job_overrides", default=None)


@contextlib.contextmanager
def scorecard_call_overrides(*, model: str | None = None) -> Iterator[None]:
    """Chat scorecard only (#1025): background lane (+ optional model) for every
    ``chat`` call made in this context."""
    token = _JOB_OVERRIDES.set({"lane": llm_lanes.BACKGROUND, "model": model})
    try:
        yield
    finally:
        _JOB_OVERRIDES.reset(token)


def job_call_overrides() -> dict | None:
    """The overrides of the current context (``scorecard_call_overrides``), or None."""
    current = _JOB_OVERRIDES.get()
    return dict(current) if current is not None else None


# #1044: which code path made a call, for the ``local llm call:`` log line
# only (never sent to the model, never content). A fixed allowlist: an unknown
# code is logged as ``other``. ``caller=None`` falls back to the context: the
# chat scorecard's (``chat_scorecard``), else the enclosing
# ``cloud_guard.local_only`` zone when its name is a code here (the chat
# core's zone is "chat", holding's "holding_extract") or is mapped in
# ``ZONE_CALLERS``, else ``other``.
CALLERS = frozenset(
    {
        "ocr_ingest",  # ingest transcription of one page (curated run)
        "ocr_retry",  # the #806/#931 near-empty retry of an ingest page
        "orientation",  # the direction question (#609/#882)
        "orientation_probe",  # a re-OCR reading that only settles an unsure direction
        "reocr_pass",  # a re-OCR / re-read / compare pass over a whole page
        "reocr_tile",  # one half of a re-OCR second pass (#883)
        "reocr_check",  # a re-OCR pass-2 reading by LOCAL_LLM_MODEL_OCR_CHECK (#1162)
        "reocr_retry",  # the near-empty retry of a re-OCR pass
        "classify",  # curated classification (#926)
        "extract_lab",  # LLM lab extractor (#714)
        "extract_lab_code",  # a model-proposed code for unmapped lab labels (#814)
        "health_facts_split",  # components of a reading said as "128/82" (#1582)
        "extract_clinical",  # LLM clinical extractor (#726)
        "extract_exercise",  # exercise programs from visit transcripts (#1353)
        "extract_admin",  # administrative events from documents (#1674)
        "chat",  # the dashboard / Signal chat core (#1020)
        "chat_scorecard",  # the chat scorecard (#1025)
        "holding_extract",  # ingest transcription of a held trial document (#950)
        "video_frames",  # a keyframe of a rehabilitation / exercise video (curated/video.py)
        "video_audio",  # a video's own audio, local speech-to-text (curated/asr.py, #1353)
        "other",
    }
)
ZONE_CALLERS = {"curated chat scorecard": "chat_scorecard"}

# #1162: per-task model routing. Each task has one runtime env (a LiteLLM
# alias; empty = LOCAL_LLM_MODEL), and every caller code belongs to one task
# (``other`` to none: always the production model). ``model_for`` is the ONE
# resolver; ``chat`` asks it when the call passes no ``model``.
TASKS = (
    "ocr",  # ingest transcription, re-OCR pass 1 (+ its retries and probe readings)
    "ocr_check",  # re-OCR / re-read pass 2 (plain user-only prompt, ``reocr_check``)
    "orientation",  # the direction question
    "classify",
    "extract_lab",
    "extract_clinical",
    "chat",
    # #1353: local speech-to-text (curated/asr.py, never ``chat``). The one task
    # with no fallback: unrouted (env empty, or the alias not confirmed by the
    # model list) = no transcription at all, never LOCAL_LLM_MODEL.
    "asr",
)
TASK_ENV = {task: f"LOCAL_LLM_MODEL_{task.upper()}" for task in TASKS}
NO_FALLBACK_TASKS = frozenset({"asr"})
CALLER_TASKS: dict[str, str | None] = {
    "ocr_ingest": "ocr",
    "ocr_retry": "ocr",
    "holding_extract": "ocr",  # the ingest path for a held trial document
    "video_frames": "ocr",  # an inbox video's keyframe: the ingest vision model
    "reocr_pass": "ocr",
    "reocr_tile": "ocr",  # a pass-2 half WITHOUT a check model: the pass-1 model, as before
    "reocr_retry": "ocr",
    "orientation_probe": "ocr",  # a transcription that only settles a direction
    "reocr_check": "ocr_check",
    "orientation": "orientation",
    "classify": "classify",
    "extract_lab": "extract_lab",
    "extract_lab_code": "extract_lab",  # the lab extractor's model
    "health_facts_split": "extract_lab",  # the lab extractor's model (#1582)
    "extract_clinical": "extract_clinical",
    "extract_exercise": "extract_clinical",  # the clinical extractor's model (#1353)
    "extract_admin": "extract_clinical",  # the clinical extractor's model (#1674)
    "chat": "chat",
    "chat_scorecard": "chat",  # the scorecard measures what the chat would use
    "video_audio": "asr",  # only curated/asr.py; off unless routed (NO_FALLBACK_TASKS)
    "other": None,
}


def resolve_caller(caller: str | None) -> str:
    """The logged caller code: an allowlisted ``caller``; an unknown one is
    ``other``; ``None`` falls back to the context (see ``CALLERS``)."""
    if caller is not None:
        return caller if caller in CALLERS else "other"
    if _JOB_OVERRIDES.get() is not None:
        return "chat_scorecard"
    zone = cloud_guard.local_only_job() or ""
    if zone in CALLERS:
        return zone
    return ZONE_CALLERS.get(zone, "other")


def caller_tags_metadata(caller_code: str, lane: str) -> dict:
    """#1137: the LiteLLM ``metadata`` of one request (SpendLogs tags), sent only
    with ``LOCAL_LLM_SEND_CALLER_TAGS``. Codes only: a caller outside
    ``CALLERS`` becomes ``other``, a lane outside ``llm_lanes.LANES`` raises."""
    code = caller_code if caller_code in CALLERS else "other"
    if lane not in llm_lanes.LANES:
        raise ValueError(f"unknown local-model lane: {lane!r}")
    return {"tags": [f"caller:{code}", f"lane:{lane}"]}


_THINK_RE = re.compile(r"<think>.*?</think>", re.S)
NO_THINK = "/no_think"
# A "/no_think" the model echoes back must never reach a transcript or sidecar.
_NO_THINK_ECHO_RE = re.compile(r"[ \t]*/no_think\b")
# #770: the Qwen3.8 MLX chat template has no /no_think soft switch. This marker
# at the end of the system message is mapped to enable_thinking=false by a
# Prompt Template rule in LM Studio (private RUNBOOK, AI zone, #770); without
# that rule it does nothing. Sent only behind LLM_REASONING_MARKER (or the
# extractors' explicit per-call dry-run override) and only with thinking=False.
REASONING_OFF_MARKER = "[[reasoning:off]]"
# A model that has nothing to read (e.g. a turned OCR page, 2026-12-15) may
# echo this last line of its system message as its answer; it is our control
# token, never content, so ``strip_think`` drops it like the /no_think echo.
_MARKER_ECHO_RE = re.compile(r"[ \t]*" + re.escape(REASONING_OFF_MARKER) + r"[ \t]*")

# Room for the model's reasoning *plus* the answer. Measured 2026-11-07 on
# qwen3.8-27b-mlx: ~2400 reasoning tokens for one classification.
REASONING_BUDGET = 12_000
# LM Studio serves the model with a fixed context (macmini invariant, 32K;
# env LOCAL_LLM_CONTEXT_WINDOW): prompt + max_tokens must fit, or the call
# fails or truncates mid-answer.
CONTEXT_MARGIN = 1_024  # chat template, tokeniser drift
CHARS_PER_TOKEN = 3.0  # Slovak/Czech medical text, measured ~3.0-3.5 (2026-11-09)
IMAGE_TOKENS = 3_000  # one page PNG at 150 dpi (vision models tile ~28 px patches)
MIN_ANSWER_TOKENS = 1_500  # below this the model cannot reason and answer

# What ``chat`` sends as ``reasoning_effort`` unless a caller passes one. Only
# the dry-run scorecards override it, per job, next to an optional ``model``.
DEFAULT_REASONING_EFFORT = "low"
REASONING_EFFORTS = ("none", "low", "medium", "high")
MODEL_ID_MAX = 200
_MODEL_ID_RE = re.compile(r"[A-Za-z0-9._:/@-]+")
MODELS_TIMEOUT_S = 10.0
# #1203: HTTP answers of the gateway counted as refusals per caller code.
GATEWAY_REFUSAL_STATUSES = (400, 401, 403, 404)

# Named sampling profiles (#767, #926). The Qwen3.8 model card: thinking
# T 1.0 / top_p 0.95 / top_k 20, non-thinking T 0.7 / top_p 0.8 / top_k 20 /
# presence_penalty 1.5; greedy decoding (T 0) makes Qwen3-family models loop,
# worst with thinking off. ``greedy`` is the request every caller sent before.
SAMPLING_PROFILES: dict[str, dict] = {
    "greedy": {"temperature": 0.0},
    "qwen_thinking": {"temperature": 1.0, "top_p": 0.95, "top_k": 20},
    "qwen_non_thinking": {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "presence_penalty": 1.5},
    # dry-run arm of the extraction scorecards only (never an env value): the
    # non-thinking profile without the presence penalty
    "qwen_pp0": {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "presence_penalty": 0.0},
}


def sampling_profile(name: str) -> dict:
    """A copy of one named profile's request parameters (``chat`` kwargs)."""
    return dict(SAMPLING_PROFILES[name])


def estimate_prompt_tokens(system: str, user_content: list[dict] | str) -> int:
    """Conservative token estimate for the prompt (no tokenizer available locally)."""
    chars = len(system)
    images = 0
    if isinstance(user_content, str):
        chars += len(user_content)
    else:
        for part in user_content:
            if part.get("type") == "text":
                chars += len(part.get("text", ""))
            else:
                images += 1
    return int(chars / CHARS_PER_TOKEN) + images * IMAGE_TOKENS


def clamp_budget(max_tokens: int, prompt_tokens: int) -> int:
    """max_tokens that still fits the context window next to the prompt."""
    window = config.LOCAL_LLM_CONTEXT_WINDOW
    return max(0, min(max_tokens, window - prompt_tokens - CONTEXT_MARGIN))


# What kind of failure a ``LocalLLMError`` is, for callers that must tell a
# down model (stop) from one bad answer (this document only). Decided where
# the error is raised, never by reading its message.
TRANSPORT = "transport"  # unreachable, timeout, reset, non-200, no usable payload
ANSWER = "answer"  # the model answered: truncated, not JSON, wrong shape
UNKNOWN = "unknown"  # a plain LocalLLMError: callers treat it as transport


class LocalLLMError(RuntimeError):
    """The local model is unreachable, misconfigured, or answered nonsense.

    ``failure`` is ``TRANSPORT``, ``ANSWER`` or ``UNKNOWN``; raise one of the
    two subclasses so callers do not have to fail closed."""

    failure: str = UNKNOWN


class LocalLLMTransportError(LocalLLMError):
    """No usable answer came back: the model or the server is down or erroring."""

    failure = TRANSPORT


class LocalLLMAnswerError(LocalLLMError):
    """The model answered, but not usably for this request (a per-document problem)."""

    failure = ANSWER


class LocalLLMLaneBusyError(LocalLLMTransportError):
    """No slot of the local-model arbiter within the caller's ``slot_timeout``
    (#1020 tuning); nothing was sent. A transport error for every caller that
    does not tell it apart."""


class LocalLLMBareRefusalError(LocalLLMTransportError):
    """HTTP 400 whose error message names no reason (#1654, ``_bare_refusal``);
    no answer was started. Same message as any other HTTP 400, never the body.
    A transport error for every caller that does not tell it apart (the
    interactive chat and the extractors' ``llm_extract_call`` do)."""


class LocalLLMHostRefusedError(LocalLLMError):
    """LOCAL_LLM_BASE_URL points at a host that is not private (#925); nothing was sent."""


# #925: document text and page images go to LOCAL_LLM_BASE_URL, so it must be
# this server or its private network, never a hosted API. Names that resolve
# only on a private network (or nowhere: RFC 2606/6761 test names) pass; any
# other host needs an explicit LOCAL_LLM_ALLOWED_HOSTS entry.
PRIVATE_HOST_NAMES = frozenset({"localhost", "host.lima.internal", "host.docker.internal"})
PRIVATE_HOST_SUFFIXES = (
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".localhost",
    ".test",
    ".invalid",
)
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)
_refusals_logged: set[str] = set()


def _allowed_hosts() -> set[str]:
    raw = config.LOCAL_LLM_ALLOWED_HOSTS or ""
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def base_url_refusal(base_url: str | None = None) -> str | None:
    """Why ``LOCAL_LLM_BASE_URL`` may not be used, or None when its host is private.

    Allowed: loopback, RFC 1918 / ULA addresses, ``host.lima.internal``,
    ``host.docker.internal``, ``localhost``, a name under ``.local``,
    ``.internal``, ``.lan``, ``.home.arpa``, ``.localhost``, ``.test`` or
    ``.invalid``, and any host listed in ``LOCAL_LLM_ALLOWED_HOSTS``. The
    reason names the host only (never the path, query or credentials).
    """
    url = config.LOCAL_LLM_BASE_URL if base_url is None else base_url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return "LOCAL_LLM_BASE_URL is not a valid URL"
    if parts.scheme not in ("http", "https"):
        return "LOCAL_LLM_BASE_URL must be an http(s) URL"
    if not host:
        return "LOCAL_LLM_BASE_URL has no host"
    if host in _allowed_hosts() or host in PRIVATE_HOST_NAMES:
        return None
    if any(host.endswith(sfx) for sfx in PRIVATE_HOST_SUFFIXES):
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback or any(ip in net for net in _PRIVATE_NETWORKS):
            return None
    shown = host[:64]
    return (
        f"LOCAL_LLM_BASE_URL host {shown!r} is not loopback, private or allowlisted; "
        "document content may only go to a model on this server or its private "
        "network (set LOCAL_LLM_ALLOWED_HOSTS to allow a host)"
    )


def require_private_base_url() -> None:
    """Raise ``LocalLLMHostRefusedError`` (logged once per process and host) unless private."""
    reason = base_url_refusal()
    if reason is None:
        return
    if reason not in _refusals_logged:
        _refusals_logged.add(reason)
        logger.error("local LLM refused (#925): %s", reason)
    raise LocalLLMHostRefusedError(reason)


def configured() -> bool:
    return bool(config.LOCAL_LLM_BASE_URL and config.LOCAL_LLM_MODEL)


def model_id() -> str:
    return config.LOCAL_LLM_MODEL or "unconfigured"


def model_override_error(model, reasoning_effort) -> str | None:
    """Why a per-job ``model`` / ``reasoning_effort`` override is invalid, or
    None. ``model``: a non-empty string of at most ``MODEL_ID_MAX`` characters
    from ``[A-Za-z0-9._:/@-]``; ``reasoning_effort``: one of
    ``REASONING_EFFORTS``. ``None`` = no override for either."""
    if model is not None and (
        not isinstance(model, str)
        or not model
        or len(model) > MODEL_ID_MAX
        or not _MODEL_ID_RE.fullmatch(model)
    ):
        return (
            f"model must be 1-{MODEL_ID_MAX} characters of letters, digits or . _ : / @ - "
            "(a model id of the LiteLLM model list), or null"
        )
    if reasoning_effort is not None and reasoning_effort not in REASONING_EFFORTS:
        return f"reasoning_effort must be one of {list(REASONING_EFFORTS)} or null"
    return None


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    if config.LOCAL_LLM_API_KEY:
        headers["Authorization"] = f"Bearer {config.LOCAL_LLM_API_KEY}"
    return headers


def allowed_models(*, client: httpx.Client | None = None, timeout: float | None = None) -> set[str]:
    """The model ids ``LOCAL_LLM_API_KEY`` may use, from the LiteLLM proxy's
    OpenAI-compatible ``GET {LOCAL_LLM_BASE_URL}/models`` (#1088): LiteLLM
    returns exactly the aliases this key is allowed (the infra-owned
    allowlist). Same host, key and #925 check as ``chat``; blocking,
    read-only (never a completion, never LiteLLM's ``/health``, which calls
    every model). Raises ``LocalLLMTransportError`` when the list is
    unavailable (unreachable, any non-200, a body that is not
    ``{"data": [{"id": ...}, ...]}``); the message holds an exception class
    or HTTP status only, never the URL or the key; its ``code`` attribute
    (#1203) is ``not_configured`` | ``unreachable`` | ``http_<status>`` |
    ``bad_payload``. ``timeout`` (seconds) defaults to ``MODELS_TIMEOUT_S``."""
    if not config.LOCAL_LLM_BASE_URL:
        raise _coded(LocalLLMTransportError("LOCAL_LLM_BASE_URL not set"), "not_configured")
    require_private_base_url()  # #925
    own = client is None
    http = client or httpx.Client(timeout=MODELS_TIMEOUT_S if timeout is None else timeout)
    try:
        resp = http.get(f"{config.LOCAL_LLM_BASE_URL.rstrip('/')}/models", headers=_headers())
    except httpx.HTTPError as exc:
        raise _coded(
            LocalLLMTransportError(f"local LLM unreachable: {type(exc).__name__}"), "unreachable"
        ) from exc
    finally:
        if own:
            http.close()
    if resp.status_code != 200:
        raise _coded(
            LocalLLMTransportError(f"local LLM HTTP {resp.status_code}"),
            f"http_{resp.status_code}",
        )
    try:
        data = resp.json().get("data")
        if not isinstance(data, list) or not all(
            isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"] for m in data
        ):
            raise TypeError("unexpected model list")
        return {m["id"] for m in data}
    except (AttributeError, TypeError, ValueError) as exc:
        raise _coded(
            LocalLLMTransportError("local LLM returned an unexpected model list"), "bad_payload"
        ) from exc


def _coded(exc: LocalLLMError, code: str) -> LocalLLMError:
    """``exc`` with a short ``code`` attribute (#1203: the startup model check
    reports why the list was unreadable as a code, never a message)."""
    exc.code = code
    return exc


def model_refusal(model: str, *, client: httpx.Client | None = None) -> str | None:
    """None only when ``model`` is in the LiteLLM model list of
    ``LOCAL_LLM_API_KEY`` (``allowed_models``, #1088). Since 2026-12-02
    ``LOCAL_LLM_BASE_URL`` is the LiteLLM proxy and the app cannot reach LM
    Studio itself, so infra's LiteLLM allowlist is the guard against a
    scorecard override JIT-loading a second large model next to the
    production one; adding a model to it stays an infra decision (RAM
    budget). Else ``model_not_allowed``, or ``model_state_unknown`` when the
    list cannot be read (fail closed). This is the only rule: a base URL
    pointing straight at LM Studio is not supported for overrides (its
    ``/v1/models`` lists unloaded just-in-time models)."""
    try:
        allowed = allowed_models(client=client)
    except LocalLLMError as exc:
        logger.info("model override check: model_state_unknown (%s)", exc)
        return "model_state_unknown"
    return None if model in allowed else "model_not_allowed"


# ── per-task model routing (#1162) ──────────────────────────────────────────
# A task is routed only after its alias was found in the LiteLLM model list
# (``validate_routes``, once at startup, a GET of ``/models``: never a
# completion, so nothing is loaded on purpose). Until then, and for an alias
# that is not in the list, the task uses LOCAL_LLM_MODEL (fail closed). The
# re-OCR child gets the parent's validated routes in its header
# (``install_routes``), so both processes resolve alike.
_ROUTES: dict[str, str] = {}  # validated task -> alias, never the production model
_ROUTES_LOCK = threading.Lock()
_route_errors_logged: set[tuple[str, str]] = set()
ROUTE_CHECK_DELAYS_S = (0.0, 30.0, 120.0, 600.0, 1800.0)  # list unavailable: try again
FALLBACK_LOG_INTERVAL_S = 60.0
_fallback_logged_at: dict[str, float] = {}
# Short negative cache: after a routed fallback the task goes straight to
# LOCAL_LLM_MODEL for this long, so an unloaded routed model does not cost
# one failed request per call (task -> monotonic end of the cooldown).
ROUTED_FALLBACK_COOLDOWN_S = 60.0
_fallback_cooldown_until: dict[str, float] = {}
NO_LANE = object()  # a model with no arbiter (a dry-run bench model)
# #1162 fallback: a routed model the server does not know or has not loaded.
# HTTP 404 or 400, only with one of these phrasings in the body (LiteLLM's
# "Invalid model name", LM Studio's "model ... not found / not loaded").
_MODEL_MISSING_RE = re.compile(
    r"model[^.\n]{0,80}?(?:not found|not loaded|does not exist|doesn't exist|"
    r"is not available|isn't loaded)"
    r"|(?:invalid|unknown|no such|unsupported) model"
    r"|model_not_found|no models? (?:are )?loaded",
    re.I,
)
# #1654: a 400 without a reason. While the model server's memory guard refused
# requests (seconds at a time, 2026-12-26), LiteLLM reported only
# "litellm.BadRequestError: OpenAIException - Error code: 400", nothing after
# the number. A genuine bad request might look the same, which is why the chat
# asks at most once more. Any text after the number is a reason: no match,
# except LiteLLM's own note about fallbacks, which its router appends to the
# message a client gets (not to its log line; source of 1.108.33,
# ``router_utils/common_utils.py``, on by default).
_GATEWAY_NOTE = "\n\nLiteLLM: model group '"
_BARE_REFUSAL_RE = re.compile(r"\bError code: 400\Z")
# what may be logged of an error's ``type`` / ``code``: an identifier or a status
_ERROR_CODE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}|[0-9]{3}")


def _route_error_once(task: str, code: str, message: str, *args) -> None:
    if (task, code) not in _route_errors_logged:
        _route_errors_logged.add((task, code))
        logger.error(message, *args)


def configured_routes() -> dict[str, str]:
    """task → alias as the runtime env asks (``TASK_ENV``), before any check
    against the model list. Empty, unset or equal to LOCAL_LLM_MODEL = not a
    route. An alias that is not a valid model id is left out with one ERROR.
    Nothing is routed while LOCAL_LLM_MODEL is unset (it is every fallback)."""
    if not config.LOCAL_LLM_MODEL:
        return {}
    out: dict[str, str] = {}
    for task in TASKS:
        alias = str(getattr(config, TASK_ENV[task], "") or "").strip()
        if alias and alias == config.LOCAL_LLM_MODEL and task in NO_FALLBACK_TASKS:
            _route_error_once(
                task, "production_model",
                "local llm routing (#1162): %s names LOCAL_LLM_MODEL; task=%s stays off",
                TASK_ENV[task], task,
            )  # fmt: skip
            continue
        if not alias or alias == config.LOCAL_LLM_MODEL:
            continue
        if model_override_error(alias, None):
            _route_error_once(
                task, "invalid_alias",
                "local llm routing (#1162): %s is not a valid model id; task=%s uses "
                "LOCAL_LLM_MODEL", TASK_ENV[task], task,
            )  # fmt: skip
            continue
        out[task] = alias
    return out


def install_routes(routes: object) -> dict[str, str]:
    """Replace the validated routes (the re-OCR child with its parent's
    header; tests). Only known tasks and valid model ids are kept; the
    production model is never a route. Returns what was installed."""
    clean: dict[str, str] = {}
    if isinstance(routes, dict):
        for task, alias in routes.items():
            if (
                task in TASKS
                and isinstance(alias, str)
                and alias != config.LOCAL_LLM_MODEL
                and model_override_error(alias, None) is None
            ):
                clean[task] = alias
    with _ROUTES_LOCK:
        _ROUTES.clear()
        _ROUTES.update(clean)
    llm_lanes.note_routing(routes=clean)  # telemetry for operator /readiness
    return dict(clean)


def validate_routes(*, client: httpx.Client | None = None) -> dict[str, str]:
    """Check every configured route against the LiteLLM model list
    (``allowed_models``: one GET, same host, key and #925 check; never a
    completion, never a warm-up) and install the ones it lists. An alias it
    does not list logs one ERROR (task and alias only) and that task keeps
    LOCAL_LLM_MODEL. No configured route: nothing is sent. Raises
    ``LocalLLMTransportError`` when the list cannot be read (the caller tries
    again later; meanwhile every task keeps LOCAL_LLM_MODEL)."""
    configured = configured_routes()
    if not configured:
        install_routes({})
        llm_lanes.note_routing(state="unconfigured", refused={})
        return {}
    allowed = allowed_models(client=client)
    routes, refused = {}, {}
    for task, alias in configured.items():
        if alias in allowed:
            routes[task] = alias
        else:
            refused[task] = "not_in_model_list"
            _route_error_once(
                task, "not_in_model_list",
                "local llm routing (#1162): task=%s alias=%s is not in the LiteLLM model "
                "list; the task uses LOCAL_LLM_MODEL", task, alias,
            )  # fmt: skip
    install_routes(routes)
    llm_lanes.note_routing(state="validated", refused=refused)
    logger.info(
        "local llm routing (#1162): %s",
        ", ".join(f"{t}={a}" for t, a in routes.items()) or "every task uses LOCAL_LLM_MODEL",
    )
    return routes


async def validate_routes_at_startup(delays: tuple[float, ...] = ROUTE_CHECK_DELAYS_S) -> None:
    """The lifespan's one background check (#1162): never blocks startup and
    sends nothing when no route is configured. The model list is read once;
    while it cannot be read, it is tried again after each of ``delays``, then
    every task keeps LOCAL_LLM_MODEL until the next start (one ERROR)."""
    if not configured_routes():
        return
    llm_lanes.note_routing(state="pending")
    for delay in delays:
        if delay:
            await asyncio.sleep(delay)
        try:
            await asyncio.to_thread(validate_routes)
            return
        except LocalLLMError as exc:
            llm_lanes.note_routing(state="unavailable")
            logger.warning("local llm routing (#1162): model list unavailable (%s)", exc)
    logger.error(
        "local llm routing (#1162): model list never readable; every task uses "
        "LOCAL_LLM_MODEL until the next start"
    )


def routes() -> dict[str, str]:
    """The validated routes, task → alias (``{}`` = everything on LOCAL_LLM_MODEL)."""
    with _ROUTES_LOCK:
        return dict(_ROUTES)


def routed_model(task: str | None) -> str | None:
    """The validated alias of ``task``, or None (the task uses LOCAL_LLM_MODEL)."""
    if task is None:
        return None
    with _ROUTES_LOCK:
        return _ROUTES.get(task)


def task_for(caller: str | None) -> str | None:
    """The routing task of a caller code (``None`` resolves from the context,
    as on the log line); ``other`` and unknown codes have none."""
    return CALLER_TASKS.get(resolve_caller(caller))


def model_for(caller: str | None = None) -> str:
    """THE resolver (#1162): the model a call of this caller code goes to when
    it names no model itself: its task's validated alias, else LOCAL_LLM_MODEL
    (``model_id()``). With every routing env unset it is always LOCAL_LLM_MODEL."""
    return routed_model(task_for(caller)) or model_id()


def lane_model_for(caller: str | None = None) -> str | None:
    """The ``llm_lanes`` arbiter key of this caller's model: None for the
    production model, else its routed alias (status / queue position)."""
    return routed_model(task_for(caller))  # a route is never the production model


def lane_status_for(caller: str | None = None) -> dict:
    """``llm_lanes.status`` of this caller's model: the production arbiter's
    (exactly ``llm_lanes.status()``, as before) unless the caller's task is
    routed, then that model's arbiter."""
    key = lane_model_for(caller)
    return llm_lanes.status() if key is None else llm_lanes.status(model=key)


def arbiter_key(model: str):
    """Arbiter key for a model about to be sent: None = production; a routed
    alias (also when named by a per-job override) = its own arbiter; any other
    model (a dry-run bench model) = ``NO_LANE``, as before #1162."""
    if model == config.LOCAL_LLM_MODEL:
        return None
    with _ROUTES_LOCK:
        routed = model in _ROUTES.values()
    return model if routed else NO_LANE


def engine_name(model: str) -> str:
    """The ``ocr_engine`` a sidecar records for a transcription by ``model``:
    LOCAL_LLM_MODEL unchanged (today's sidecars byte for byte); a routed alias
    as ``local:<alias>``, so ``reocr.is_local_engine`` keeps treating the read
    as local whatever infra named the alias."""
    if model == model_id() or model.startswith("local:"):
        return model
    return f"local:{model}"


def routing_status() -> dict:
    """State of the check, the validated and the refused routes (task → alias
    / reason code; config ids only). Kept in ``llm_lanes.routing`` so operator
    ``/readiness`` serves it inside ``llm_lanes`` without this module."""
    return llm_lanes.routing()


def _model_missing(resp) -> bool:
    """The routed model is unknown to or not loaded by the server: HTTP 404 or
    HTTP 400 whose body names that (never a context overflow). A bare 404 (a
    wrong base URL or path) is not about the model: no fallback, the call
    fails like any other HTTP error."""
    if resp.status_code not in (400, 404) or _is_overflow(resp):
        return False
    return bool(_MODEL_MISSING_RE.search((resp.text or "")[:4000]))


def _error_object(resp) -> dict:
    """The ``error`` object of an OpenAI-shaped error body, or ``{}``."""
    try:
        body = resp.json()
    except ValueError:
        return {}
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


def _bare_refusal(resp) -> bool:
    """HTTP 400 whose error message ends right after ``Error code: 400``
    (#1654). Never a context overflow or a missing model; an empty message or
    another body shape is an ordinary HTTP 400 (not what was observed)."""
    if resp.status_code != 400 or _is_overflow(resp) or _model_missing(resp):
        return False
    message = _error_object(resp).get("message")
    if not isinstance(message, str):
        return False
    return bool(_BARE_REFUSAL_RE.search(message.split(_GATEWAY_NOTE, 1)[0].strip()))


def _log_refusal(resp) -> None:
    """The status and the error's ``type`` / ``code`` of a refused request, only
    when they are code-like; never the message, the body or the prompt."""
    error = _error_object(resp)

    def code_like(key: str) -> str:
        value = str(error.get(key))
        return value if key in error and _ERROR_CODE_RE.fullmatch(value) else "-"

    logger.warning(
        "local llm refused: status=%d type=%s code=%s",
        resp.status_code, code_like("type"), code_like("code"),
    )  # fmt: skip


def _in_fallback_cooldown(task: str | None) -> bool:
    """True while ``task`` had a routed fallback less than
    ``ROUTED_FALLBACK_COOLDOWN_S`` ago (it then goes straight to production)."""
    key = task or "other"
    with _ROUTES_LOCK:
        until = _fallback_cooldown_until.get(key)
        if until is None:
            return False
        if time.monotonic() < until:
            return True
        _fallback_cooldown_until.pop(key, None)
        return False


def _note_fallback(task: str | None, alias: str, status: int) -> None:
    """One WARNING per task and minute (codes only) + the per-model counter;
    the task's cooldown starts (``ROUTED_FALLBACK_COOLDOWN_S``)."""
    llm_lanes.note_routed_fallback(alias)
    key = task or "other"
    now = time.monotonic()
    with _ROUTES_LOCK:
        if ROUTED_FALLBACK_COOLDOWN_S > 0:
            _fallback_cooldown_until[key] = now + ROUTED_FALLBACK_COOLDOWN_S
        last = _fallback_logged_at.get(key)
        due = last is None or now - last >= FALLBACK_LOG_INTERVAL_S
        if due:
            _fallback_logged_at[key] = now
    if due:
        logger.warning(
            "local llm routed fallback (#1162): task=%s alias=%s status=%s; retried on "
            "LOCAL_LLM_MODEL",
            key, alias, status,
        )  # fmt: skip


def image_part(png_bytes: bytes, mime: str = "image/png") -> dict:
    b64 = base64.b64encode(png_bytes).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}


def strip_think(text: str) -> str:
    """Remove reasoning from a model answer: ``<think>…</think>`` blocks
    (including the empty one Qwen emits under ``/no_think``), anything before
    a stray ``</think>`` whose opening tag the template ate, and a literal
    ``/no_think`` (#689) or ``REASONING_OFF_MARKER`` echoed by the model."""
    text = _THINK_RE.sub("", text or "")
    if "</think>" in text:  # opening tag eaten by the template
        text = text.split("</think>", 1)[1]
    text = _NO_THINK_ECHO_RE.sub("", text)
    text = _MARKER_ECHO_RE.sub("", text)
    return text.strip()


def _with_no_think(user_content: list[dict] | str) -> list[dict] | str:
    """User content carrying the Qwen ``/no_think`` soft switch exactly once (#689).

    LM Studio ignores ``chat_template_kwargs.enable_thinking=false`` for the
    Qwen3.x MLX model; the soft switch in the last user turn is what the
    model itself honours. Text content gets it appended. Multimodal content
    gets a NEW text part after the image part(s), so the instruction text and
    part order are unchanged (infra review). The caller's list is not mutated."""
    if isinstance(user_content, str):
        if NO_THINK in user_content:
            return user_content
        return user_content + " " + NO_THINK
    if any(
        part.get("type") == "text" and NO_THINK in (part.get("text") or "") for part in user_content
    ):
        return user_content
    return [*user_content, {"type": "text", "text": " " + NO_THINK}]


def _system_content(system: str, thinking: bool | None, marker: bool) -> str:
    """System message text. ``thinking=True`` (#926): always bare. Marker off
    (default): ``/no_think`` appended, as before #770. Marker on: the marker
    only with ``thinking=False``, else bare."""
    if thinking is True:
        return system
    if not marker:
        return system + "\n" + NO_THINK
    if thinking is False:
        return system + "\n" + REASONING_OFF_MARKER
    return system


def chat(
    system: str,
    user_content: list[dict] | str,
    *,
    max_tokens: int = REASONING_BUDGET,
    temperature: float = 0.0,
    client: httpx.Client | None = None,
    timeout: float | None = None,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    model: str | None = None,
    thinking: bool | None = None,
    response_format: dict | None = None,
    info: dict | None = None,
    top_p: float | None = None,
    top_k: int | None = None,
    presence_penalty: float | None = None,
    reasoning_marker: bool | None = None,
    lane: str = "background",
    slot_timeout: float | None = None,
    caller: str | None = None,
    system_role: bool = True,
    on_text: Callable[[str], None] | None = None,
) -> str:
    """One blocking chat completion; returns the answer text.

    ``on_text`` (#1747, the chat only): the request is streamed and the
    callback gets all the text written so far, reasoning removed, after every
    piece (in this thread). The return value, ``info``, errors and usage are
    those of a request without it; a stream that ends without a finish reason
    is a transport error, never a short answer. Without ``on_text`` the
    request body is unchanged.

    ``lane`` (#1021): ``"background"`` (default, every existing caller) or
    ``"interactive"`` (a person waiting in a chat). The request holds one
    slot of the process-wide arbiter (:mod:`llm_lanes`) while it is sent;
    interactive calls are admitted first. The request body never changes,
    except the #1137 LiteLLM tags below.

    ``reasoning_effort`` is sent but LM Studio ignores it for the current
    Qwen3.8 MLX model (it logs "cannot be converted to any custom KVs"), so
    the model always thinks. ``thinking=False`` asks the chat template to skip
    the reasoning (``chat_template_kwargs.enable_thinking=false``) and, unless
    ``LLM_NO_THINK_SOFT_SWITCH=false``, also adds the Qwen ``/no_think`` soft
    switch to the last user message, since LM Studio ignores the kwarg for
    Qwen3.x MLX (#689); ``None`` leaves the model's default. Pass a matching
    ``max_tokens`` budget.
    ``response_format`` (OpenAI shape, e.g. ``{"type": "json_schema", ...}``)
    asks LM Studio for structured output; callers still parse defensively.
    ``top_p`` / ``top_k`` / ``presence_penalty`` are sent only when set
    (sampling profiles of the extractors, #767); every other caller keeps
    the greedy ``temperature=0`` request unchanged.
    ``timeout`` (seconds) overrides ``LOCAL_LLM_TIMEOUT_S`` for this call,
    also on a caller-supplied ``client``.
    ``info`` (optional dict) receives ``finish_reason`` and the token counts
    (``prompt_tokens``, ``completion_tokens``, ``reasoning_tokens``) of the
    completion, plus the raw answer channels (in memory only).
    ``reasoning_marker`` (``None`` = env ``LLM_REASONING_MARKER``; #770): when
    on, no ``/no_think`` is sent anywhere; with ``thinking=False`` the system
    message ends with ``REASONING_OFF_MARKER``, otherwise it is sent bare.
    The extractor call path, the chat and every OCR call (``ocr_mode``,
    #1044) pass it explicitly per call (never global state); every other
    caller (classification) follows the env, except the classification
    scorecard's per-job marker (#1059, dry run). Off = byte-identical request.
    ``model`` (``None`` = ``model_for(caller)``, #1162: the caller's task
    route, else ``LOCAL_LLM_MODEL``): another model id (a LiteLLM alias,
    #1088) for this call only. Only the dry-run scorecards and benches pass
    it (validated with ``model_override_error`` and ``model_refusal`` first),
    and it always wins over the route; every production caller leaves it
    unset. With no routing env set the request body is unchanged.
    Lanes (#1162): the production model and every routed alias hold a slot of
    their own model's arbiter; any other model (a dry-run bench override)
    holds none, as before. A ROUTED call (the resolver picked a
    non-production alias) that gets HTTP 404, or HTTP 400 saying the model is
    not found / not loaded, is sent once more on ``LOCAL_LLM_MODEL`` (a slot
    of the production lane; one WARNING per task and minute; counted per
    model in ``llm_lanes.status``); never on a timeout or a 5xx, never for an
    explicit ``model``, never on a bare 404 whose body does not name the model
    (a wrong base URL). The retry waits at most what is left of
    ``slot_timeout``. After a fallback the task goes straight to
    ``LOCAL_LLM_MODEL`` for ``ROUTED_FALLBACK_COOLDOWN_S`` (counted per model
    as ``routed_cooldowns``). ``info`` then also gets ``model_used`` (the
    model that answered) and, after a fallback or during the cooldown,
    ``routed_fallback: True`` (+ ``routed_cooldown: True``); an unrouted call
    leaves the ``info`` keys unchanged.
    ``slot_timeout`` (seconds, ``None`` = wait as long as it takes, every
    caller but the chat): the longest wait for an arbiter slot; past it
    :class:`LocalLLMLaneBusyError` is raised and nothing is sent. With a
    ``slot_timeout`` ``info`` also gets ``lane_wait_s`` (seconds waited for
    the slot) and, on that error, ``lane_timeout: True``; without one the
    ``info`` keys are unchanged.
    ``caller`` (#1044): a code from ``CALLERS`` naming the code path, written
    to the usage log line only (``resolve_caller``) together with
    ``marker=on|off``. With ``LOCAL_LLM_SEND_CALLER_TAGS`` (#1137, default
    off) the body also gets ``metadata.tags`` = ``caller:<resolved code>`` and
    ``lane:<lane>`` for LiteLLM's SpendLogs (``caller_tags_metadata``); off,
    the request body is the same with or without ``caller``. The tags name
    the caller code and the lane class this call uses (after the scorecard's
    override); a routed call (#1162) and its one fallback request on the
    production model carry the same tags, the model is in the body's
    ``model`` field.
    ``system_role`` (default ``True`` = every production caller, request
    unchanged): ``False`` sends NO system message at all, only the user turn,
    for specialised OCR models whose chat template rejects the system role
    (PaddleOCR-VL answers HTTP 400 to system + user). ``system`` must then be
    empty (the instruction goes in ``user_content``); a non-empty one raises
    ``ValueError`` before anything is sent. Only the dry re-OCR compare's
    ``ocr_prompt="plain"`` passes it."""
    if not system_role and system:
        raise ValueError("system_role=False takes no system text")
    if not configured():
        raise LocalLLMTransportError("LOCAL_LLM_BASE_URL / LOCAL_LLM_MODEL not set")
    require_private_base_url()  # #925: before anything is built or sent
    job = _JOB_OVERRIDES.get()
    if job is not None:  # the chat scorecard's context (#1025)
        lane = job["lane"]
        if model is None and job.get("model"):
            model = job["model"]
    if lane not in llm_lanes.LANES:
        raise ValueError(f"unknown local-model lane: {lane!r}")
    code = resolve_caller(caller)
    task = CALLER_TASKS.get(code)
    if task in NO_FALLBACK_TASKS:  # #1353: speech-to-text is never a chat completion
        raise ValueError(f"caller {code!r} does not send chat completions")
    routed = None  # #1162: the alias the resolver picked (never an explicit model)
    cooled = None  # a routed alias skipped: its task is in the fallback cooldown
    if model is None:
        routed = routed_model(task)
        if routed is not None and _in_fallback_cooldown(task):
            cooled, routed = routed, None
        model = routed  # None = LOCAL_LLM_MODEL below, exactly as before
    est = estimate_prompt_tokens(system, user_content)
    requested = max_tokens
    max_tokens = clamp_budget(max_tokens, est)
    # A caller that asks for a short answer on purpose (the chat, #1020
    # tuning: 400 / 500 tokens, thinking off) is held to its own budget; the
    # floor only guards a budget the context window cut below it.
    if max_tokens < min(requested, MIN_ANSWER_TOKENS):
        # A per-document problem (worded "truncated" so the run is not aborted
        # as "model down"): the document goes to review, it never loops.
        raise LocalLLMAnswerError(
            f"local LLM answer truncated: prompt ~{est} tokens leaves no room "
            f"in the {config.LOCAL_LLM_CONTEXT_WINDOW}-token context"
        )
    marker = config.LLM_REASONING_MARKER if reasoning_marker is None else bool(reasoning_marker)
    payload = {
        "model": model or config.LOCAL_LLM_MODEL,
        "temperature": temperature,
        "max_tokens": max_tokens,
        # Qwen3.x reasons before answering and ignores "/no_think" in the SYSTEM
        # prompt in LM Studio; the reasoning counts against max_tokens, so callers
        # pass a large budget. thinking=False also puts it in the user turn (#689).
        "reasoning_effort": reasoning_effort,
        "messages": [
            *(
                [{"role": "system", "content": _system_content(system, thinking, marker)}]
                if system_role
                else []
            ),
            {"role": "user", "content": user_content},
        ],
    }
    sampling = {"top_p": top_p, "top_k": top_k, "presence_penalty": presence_penalty}
    payload.update({k: v for k, v in sampling.items() if v is not None})
    if response_format is not None:
        payload["response_format"] = response_format
    if thinking is not None:
        payload["chat_template_kwargs"] = {"enable_thinking": bool(thinking)}
    if thinking is False and config.LLM_NO_THINK_SOFT_SWITCH and not marker:
        # The kwarg alone is ignored by LM Studio for Qwen3.x MLX (#689).
        # With the #770 marker the template rule switches thinking off instead.
        payload["messages"][-1]["content"] = _with_no_think(user_content)
    if config.LOCAL_LLM_SEND_CALLER_TAGS:
        payload["metadata"] = caller_tags_metadata(code, lane)
    headers = _headers()
    own = client is None
    http = client or httpx.Client(timeout=timeout or config.LOCAL_LLM_TIMEOUT_S)
    # A caller's client keeps its own timeout unless this call sets one (#767).
    per_call = {"timeout": timeout} if timeout else {}
    waited = [0.0]  # seconds waited for arbiter slots in this call (both sends)

    def send(bound=slot_timeout):
        # #1021: one arbiter slot for the request only (never while building
        # or parsing); an in-flight request is never interrupted.
        # #1162: the production model and every routed alias are budgeted,
        # each by its own arbiter. A per-job bench ``model`` that no task is
        # routed to runs on an instance with its own parallel slots and must
        # not throttle production: no arbiter, as before.
        key = arbiter_key(payload["model"])
        guard = (
            contextlib.nullcontext()
            if key is NO_LANE
            else llm_lanes.slot(lane, timeout=bound, model=key)
        )
        with contextlib.ExitStack() as held:
            t_slot = time.monotonic()
            try:
                held.enter_context(guard)
            except llm_lanes.LaneBusyError as exc:
                if info is not None:  # only a bounded wait can time out
                    info["lane_wait_s"] = round(waited[0] + time.monotonic() - t_slot, 3)
                    info["lane_timeout"] = True
                raise LocalLLMLaneBusyError("local LLM lane busy: no slot (Timeout)") from exc
            waited[0] += time.monotonic() - t_slot
            if info is not None and slot_timeout is not None:
                info["lane_wait_s"] = round(waited[0], 3)
            url = f"{config.LOCAL_LLM_BASE_URL}/chat/completions"
            if on_text is not None:
                bound_s = timeout or config.LOCAL_LLM_TIMEOUT_S
                return _post_stream(http, url, payload, headers, per_call, bound_s, on_text)
            return http.post(url, json=payload, headers=headers, **per_call)

    t0 = time.monotonic()
    try:
        resp = send()
        if routed is not None and _model_missing(resp):
            # #1162 (infra): the routed model is unknown or not loaded: once more
            # on the production model, in its own lane; the routed slot is free.
            _note_fallback(task, routed, resp.status_code)
            payload["model"] = config.LOCAL_LLM_MODEL
            if info is not None:
                info["routed_fallback"] = True
            # The retry gets what is left of the caller's slot bound, never a
            # fresh one: a call never waits longer than ``slot_timeout``.
            remaining = None if slot_timeout is None else max(0.0, slot_timeout - waited[0])
            resp = send(remaining)
    except httpx.HTTPError as exc:
        raise LocalLLMTransportError(f"local LLM unreachable: {type(exc).__name__}") from exc
    finally:
        if own:
            http.close()
    # #1423: every request that got an answer counts in the local-model usage
    # (model sent, caller code, lane, tokens when the answer has them, seconds
    # without the lane wait). Never raises, never touches the request.
    _record_usage(resp, payload, code, lane, time.monotonic() - t0 - waited[0])
    if cooled is not None:
        llm_lanes.note_routed_cooldown(cooled)
        if info is not None:
            info["routed_fallback"] = True
            info["routed_cooldown"] = True
    if (routed is not None or cooled is not None) and info is not None:
        info["model_used"] = payload["model"]
    if resp.status_code in GATEWAY_REFUSAL_STATUSES and not (
        resp.status_code == 400 and _is_overflow(resp)
    ):
        # #1203: a refusal by the gateway (wrong alias, key, route): counted
        # per caller code for operator /readiness; nothing else changes.
        llm_config.note_gateway_refusal(code, resp.status_code)
    if resp.status_code == 400 and _is_overflow(resp):
        # Our estimate was low: same per-document path as a truncation
        # (review after limited retries), never a run abort.
        raise LocalLLMAnswerError("local LLM answer truncated: context overflow (HTTP 400)")
    if resp.status_code == 400:
        _log_refusal(resp)
    if _bare_refusal(resp):
        raise LocalLLMBareRefusalError(f"local LLM HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise LocalLLMTransportError(f"local LLM HTTP {resp.status_code}")
    try:
        choice = resp.json()["choices"][0]
        content = choice["message"].get("content")
    except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
        raise LocalLLMTransportError("local LLM returned an unexpected payload") from exc
    if info is not None:
        # Diagnostics for the caller only (in memory, never logged or stored).
        # LM Studio may leave ``content`` empty and put the text in
        # ``reasoning_content`` (reasoning parser + structured output); only
        # callers that opt in read it (#714 shadow extractor).
        message = choice.get("message") or {}
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        info["finish_reason"] = choice.get("finish_reason")
        info["raw_content"] = (
            content
            if isinstance(content, str)
            else ("" if content is None else json.dumps(content))
        )
        info["reasoning_content"] = reasoning if isinstance(reasoning, str) else ""
    effective_timeout = timeout or (config.LOCAL_LLM_TIMEOUT_S if own else "client")
    usage = _log_usage(resp, choice, payload, est, time.monotonic() - t0,
                       timeout=effective_timeout, caller=code, marker=marker)  # fmt: skip
    if info is not None:
        info.update(usage)  # counts only
    if not (content or "").strip() and choice.get("finish_reason") == "length":
        # The whole budget went to reasoning (2026-11-07: 1199/1200 tokens).
        raise LocalLLMAnswerError(
            f"local LLM answer truncated: reasoning used the whole budget ({max_tokens} tokens)"
        )
    return strip_think(content if isinstance(content, str) else json.dumps(content))


def _post_stream(http, url, payload, headers, per_call, bound_s, on_text) -> httpx.Response:
    """Send ``payload`` as a streamed request and return the response an
    unstreamed one would have given. ``bound_s`` limits the whole answer (httpx
    limits each read only)."""
    body = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    deadline = time.monotonic() + bound_s
    content: list[str] = []
    reasoning: list[str] = []
    usage: dict = {}
    finish = None
    with http.stream("POST", url, json=body, headers=headers, **per_call) as resp:
        kind = resp.headers.get("content-type", "")
        if resp.status_code != 200 or "json" in kind:  # an error, or a server that does not stream
            raw = resp.read()
            return httpx.Response(resp.status_code, headers={"content-type": kind}, content=raw)
        for line in resp.iter_lines():
            if time.monotonic() > deadline:
                raise httpx.ReadTimeout("the streamed answer took too long")
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                piece = json.loads(data)
            except ValueError as exc:
                raise httpx.RemoteProtocolError("unreadable piece of a streamed answer") from exc
            if not isinstance(piece, dict):
                continue
            if piece.get("error"):
                err = piece["error"]
                code = str(err.get("code") if isinstance(err, dict) else "")
                status = int(code) if re.fullmatch(r"[45]\d\d", code) else 502
                return httpx.Response(status, json=piece)
            usage = piece["usage"] if isinstance(piece.get("usage"), dict) else usage
            for choice in (piece.get("choices") or [])[:1]:
                finish = choice.get("finish_reason") or finish
                delta = choice.get("delta") or {}
                thought = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(thought, str):
                    reasoning.append(thought)
                if isinstance(delta.get("content"), str) and delta["content"]:
                    content.append(delta["content"])
                    written = "".join(content)
                    if "<think>" not in written or "</think>" in written:
                        on_text(strip_think(written))
    if finish is None:
        raise httpx.RemoteProtocolError("the streamed answer ended early")
    message = {"content": "".join(content), "reasoning_content": "".join(reasoning)}
    choices = [{"message": message, "finish_reason": finish}]
    return httpx.Response(200, json={"choices": choices, "usage": usage})


def _record_usage(resp, payload: dict, caller: str, lane: str, seconds: float) -> None:
    """#1423: count one answered request in ``llm_usage`` (counts and codes only)."""
    try:
        try:
            usage = resp.json().get("usage") or {}
        except (ValueError, AttributeError):
            usage = {}
        if not isinstance(usage, dict):
            usage = {}
        details = usage.get("completion_tokens_details") or {}
        llm_usage.record(
            model=payload.get("model"),
            caller=caller,
            lane=lane,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            reasoning_tokens=details.get("reasoning_tokens") if isinstance(details, dict) else None,
            seconds=seconds,
        )
    except Exception:  # noqa: BLE001 - usage telemetry never breaks a model call
        pass


def _is_overflow(resp) -> bool:
    """A JSON error from the model server saying the prompt does not fit. An HTML
    or other non-JSON body (a proxy error page) is never one: that is transport."""
    try:
        resp.json()
    except ValueError:
        return False
    text = (resp.text or "").lower()
    return any(k in text for k in ("context", "n_ctx", "too many tokens", "maximum length"))


def _log_usage(
    resp, choice: dict, payload: dict, est: int, seconds: float, *, timeout: float | str | None,
    caller: str = "other", marker: bool = False,
) -> dict:  # fmt: skip
    """Token counts and the effective request parameters per call — numbers
    and codes only, never prompt or answer text. ``caller`` (an allowlisted
    code, #1044), ``marker`` (the #770 reasoning marker, on/off) and the
    model id that was sent (``model=``, #1162: a LiteLLM alias, config only)
    are logged too. Returns the token counts."""
    try:
        usage = resp.json().get("usage") or {}
    except (ValueError, AttributeError):
        usage = {}
    if not isinstance(usage, dict):
        usage = {}
    details = usage.get("completion_tokens_details") or {}
    counts = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "reasoning_tokens": details.get("reasoning_tokens") if isinstance(details, dict) else None,
    }
    thinking = (payload.get("chat_template_kwargs") or {}).get("enable_thinking")
    logger.info(
        "local llm call: prompt_tokens=%s completion_tokens=%s reasoning_tokens=%s "
        "max_tokens=%s prompt_estimate=%s finish=%s seconds=%.1f "
        "temperature=%s top_p=%s top_k=%s presence_penalty=%s thinking=%s timeout=%s "
        "model=%s caller=%s marker=%s",
        counts["prompt_tokens"],
        counts["completion_tokens"],
        counts["reasoning_tokens"],
        payload.get("max_tokens"),
        est,
        choice.get("finish_reason"),
        seconds,
        payload.get("temperature"),
        payload.get("top_p"),
        payload.get("top_k"),
        payload.get("presence_penalty"),
        "default" if thinking is None else ("on" if thinking else "off"),
        timeout,
        _log_model(payload.get("model")),
        caller if caller in CALLERS else "other",
        "on" if marker else "off",
    )
    return counts


def _log_model(model) -> str:
    """The sent model id for the log line: a valid id (``model_override_error``
    rules), else ``-``; never anything that is not a config id."""
    if isinstance(model, str) and model_override_error(model, None) is None:
        return model
    return "-"


def parse_json_object(text: str) -> dict:
    """Extract the first JSON object from a model answer (tolerates ```json fences)."""
    text = strip_think(text)
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fenced.group(1) if fenced else text[text.find("{") : text.rfind("}") + 1]
    try:
        obj = json.loads(candidate)
    except ValueError as exc:
        raise LocalLLMAnswerError("local LLM answer is not valid JSON") from exc
    if not isinstance(obj, dict):
        raise LocalLLMAnswerError("local LLM answer is not a JSON object")
    return obj
