"""One call + parse path for the local-LLM fact extractors (#767).

Both extractors — lab values (``curated.llm_extract``, #714) and the clinical
kinds (``curated.llm_extract_clinical``, #726) — send one page of sidecar text
to the LOCAL model and parse a JSON answer. Everything about *how* the model
is called and how its answer channels are read lives here, once:

* call settings: thinking on/off, sampling profile, answer budget, timeout,
  reasoning-off marker (env defaults, per-job overrides for the dry-run A/B
  only);
* an optional ``response_format`` with the HTTP-400 retry without it;
* ``finish_reason=length`` → the page is ``truncated`` (never "found nothing");
* the strict reasoning-channel fallback (the caller's validator decides, and
  every item from it stays unverified in the verifier);
* error kind / class and per-page counts (tokens, seconds) — never text;
* the one-level page split (#773): a page whose answer came back truncated
  is retried ONCE as 2 line-boundary chunks (optionally split before the
  first call, ``LLM_EXTRACT_SPLIT_LINES``). Worst case per page: 3 calls,
  each bounded by the answer budget and the timeout;
* the opt-in density split (#826, lab extractor): a page with many
  result-like segments is cut at its separators into chunks of at most
  ``DENSE_SEGMENTS_PER_CHUNK`` segments, each with the page's date / heading
  lines as context. Still one level, at most ``DENSE_MAX_CHUNKS`` chunks. The
  clinical imaging requests use it by LINES (``DensitySplit.by_lines``,
  #1104): findings hold no digit, and two halves of a long page did not fit.

Each extractor keeps its own prompt, schema and kind-specific parsing.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from oncofiles.curated import llm

logger = logging.getLogger(__name__)

THINKING_MODES = ("on", "off")
SAMPLING_MODES = ("greedy", "qwen")  # the valid LLM_EXTRACT_SAMPLING values
# Dry-run-only profiles a per-job ``sampling`` override may also name (never
# an env value): ``qwen_pp0`` = the model-card non-thinking profile with
# presence_penalty 0, whatever the thinking mode.
DRY_SAMPLING_PROFILES = {"qwen_pp0": "qwen_pp0"}
OVERRIDE_SAMPLING_MODES = (*SAMPLING_MODES, *DRY_SAMPLING_PROFILES)
# Per-job ``answer_budget`` (dry run only) over LLM_EXTRACT_ANSWER_BUDGET, the
# ``max_tokens`` of a thinking-off call. Lower bound: under about 1000 tokens
# even one dense chunk (~1.5k answer tokens, DENSE_SEGMENTS_PER_CHUNK) is cut.
# Upper bound: the clinical context guard (largest system prompt ~4.2k tokens
# + a 10k-token page + the answer inside the 32k window) leaves room for 8000;
# ``llm.chat`` still clamps a budget the context cannot hold.
ANSWER_BUDGET_MIN, ANSWER_BUDGET_MAX = 1000, 8000
# Qwen3.8 model-card recommendations (#770): greedy decoding makes Qwen3-family
# models repeat endlessly, especially in non-thinking mode (#767).
QWEN_NON_THINKING = llm.SAMPLING_PROFILES["qwen_non_thinking"]
QWEN_THINKING = llm.SAMPLING_PROFILES["qwen_thinking"]
GREEDY = llm.SAMPLING_PROFILES["greedy"]
# #770: reasoning-off marker in the system message (llm.REASONING_OFF_MARKER),
# for the LM Studio Prompt Template rule; env LLM_EXTRACT_REASONING_MARKER
# (extractor default on, #773; the global LLM_REASONING_MARKER is not read here).
REASONING_MARKER_MODES = ("on", "off")
# #814: per-job switch of the model-proposed codes (dry runs only), over the
# env LLM_LAB_CODE_PROPOSALS (``curated.llm_code_proposals``)
CODE_PROPOSAL_MODES = ("on", "off")
TIMEOUT_MIN_S, TIMEOUT_MAX_S = 30, 900
PARALLEL_DOCS_MIN, PARALLEL_DOCS_MAX = 1, 3  # documents at once (#773)

ERROR_KINDS = ("http_status", "json_decode", "schema_shape", "empty", "timeout", "truncated",
               "reasoning_ambiguous", "no_json",
               "other")  # fmt: skip


class AnswerError(llm.LocalLLMAnswerError):
    """The model answered, but not with a usable facts JSON."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def error_kind(exc: BaseException) -> str:
    if isinstance(exc, AnswerError):
        return exc.kind
    msg = str(exc)
    if "truncated" in msg:
        return "truncated"
    if "unreachable" in msg and "Timeout" in msg:
        return "timeout"
    if "HTTP" in msg:
        return "http_status"
    return "other"


_HTTP_STATUS = re.compile(r"HTTP (\d{3})")


def model_unavailable(exc: BaseException) -> bool:
    """Did the call fail because the local model was not there (not because of
    this page)? A transport error (unreachable, timeout, lane busy, HTTP 5xx,
    408 or 429, no usable payload); never an answer error, never a plain
    ``LocalLLMError`` or another HTTP 4xx (configuration or request problem).
    Decided by the exception type; the status code is read from the
    transport error's fixed message."""
    if not isinstance(exc, llm.LocalLLMTransportError):
        return False
    m = _HTTP_STATUS.search(str(exc))
    if m is None:
        return True
    status = int(m.group(1))
    return status >= 500 or status in (408, 429)


def sampling_params(sampling: str, thinking: bool) -> dict:
    """Request parameters of a sampling profile (``greedy`` sends only
    ``temperature=0``, as every call did before #767)."""
    if sampling == "qwen":
        return dict(QWEN_THINKING if thinking else QWEN_NON_THINKING)
    if sampling in DRY_SAMPLING_PROFILES:
        return llm.sampling_profile(DRY_SAMPLING_PROFILES[sampling])
    return dict(GREEDY)


def validate_overrides(
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    code_proposals: str | None = None,
    answer_budget: int | None = None,
) -> None:
    """Per-job overrides must be one of the known modes, ``timeout_s`` an
    int of seconds in [30, 900], ``parallel_docs`` an int in [1, 3],
    ``model`` / ``reasoning_effort`` valid per ``llm.model_override_error``,
    ``code_proposals`` "on" / "off" (#814) and ``answer_budget`` an int in
    [``ANSWER_BUDGET_MIN``, ``ANSWER_BUDGET_MAX``] (ValueError otherwise).
    ``sampling`` may also name a dry-only profile (``OVERRIDE_SAMPLING_MODES``)."""
    if answer_budget is not None and (
        isinstance(answer_budget, bool)
        or not isinstance(answer_budget, int)
        or not ANSWER_BUDGET_MIN <= answer_budget <= ANSWER_BUDGET_MAX
    ):
        raise ValueError(
            f"answer_budget must be an int of tokens, {ANSWER_BUDGET_MIN} <= answer_budget <= "
            f"{ANSWER_BUDGET_MAX}, or null, got {answer_budget!r}"
        )
    if code_proposals is not None and code_proposals not in CODE_PROPOSAL_MODES:
        raise ValueError(
            f"code_proposals must be one of {CODE_PROPOSAL_MODES} or null, got {code_proposals!r}"
        )
    if err := llm.model_override_error(model, reasoning_effort):
        raise ValueError(err)
    if parallel_docs is not None and (
        isinstance(parallel_docs, bool)
        or not isinstance(parallel_docs, int)
        or not PARALLEL_DOCS_MIN <= parallel_docs <= PARALLEL_DOCS_MAX
    ):
        raise ValueError(
            f"parallel_docs must be an int, {PARALLEL_DOCS_MIN} <= parallel_docs <= "
            f"{PARALLEL_DOCS_MAX}, or null, got {parallel_docs!r}"
        )
    if reasoning_marker is not None and reasoning_marker not in REASONING_MARKER_MODES:
        raise ValueError(
            f"reasoning_marker must be one of {REASONING_MARKER_MODES} or null, "
            f"got {reasoning_marker!r}"
        )
    if thinking is not None and thinking not in THINKING_MODES:
        raise ValueError(f"thinking must be one of {THINKING_MODES} or null, got {thinking!r}")
    if sampling is not None and sampling not in OVERRIDE_SAMPLING_MODES:
        raise ValueError(
            f"sampling must be one of {OVERRIDE_SAMPLING_MODES} or null, got {sampling!r}"
        )
    if timeout_s is not None and (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, int)
        or not TIMEOUT_MIN_S <= timeout_s <= TIMEOUT_MAX_S
    ):
        raise ValueError(
            f"timeout_s must be an int of seconds, {TIMEOUT_MIN_S} <= timeout_s <= "
            f"{TIMEOUT_MAX_S}, or null, got {timeout_s!r}"
        )


def refuse_overrides_on_write(
    *,
    write: bool,
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    parallel_docs: int | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    code_proposals: str | None = None,
    answer_budget: int | None = None,
) -> None:
    """Overrides are for the dry-run A/B only: a write path never takes them."""
    validate_overrides(
        thinking,
        sampling,
        timeout_s,
        reasoning_marker,
        parallel_docs,
        model,
        reasoning_effort,
        code_proposals,
        answer_budget,
    )
    values = (thinking, sampling, timeout_s, reasoning_marker, parallel_docs, model,
              reasoning_effort, code_proposals, answer_budget)  # fmt: skip
    if write and any(v is not None for v in values):
        raise ValueError(
            "thinking/sampling/timeout_s/reasoning_marker/parallel_docs/model/reasoning_effort/"
            "code_proposals/answer_budget overrides are allowed only on a dry run; a write "
            "always uses the "
            "configured LLM_EXTRACT_THINKING / LLM_EXTRACT_SAMPLING / LLM_EXTRACT_TIMEOUT_S / "
            "LLM_EXTRACT_REASONING_MARKER / LLM_EXTRACT_PARALLEL_DOCS / LOCAL_LLM_MODEL / "
            "LLM_LAB_CODE_PROPOSALS / LLM_EXTRACT_ANSWER_BUDGET"
        )


def parallel_docs(override: int | None = None) -> int:
    """Documents extracted at once (#773): the per-job override (dry run only)
    over ``LLM_EXTRACT_PARALLEL_DOCS``, always within [1, 3]. Each document
    holds one LM Studio slot while it runs."""
    from oncofiles import config

    validate_overrides(parallel_docs=override)
    n = override if override is not None else config.LLM_EXTRACT_PARALLEL_DOCS
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 1
    return max(PARALLEL_DOCS_MIN, min(PARALLEL_DOCS_MAX, n))


@dataclass(frozen=True)
class CallSettings:
    thinking: bool
    sampling: str
    max_tokens: int
    timeout_s: float
    # Passed explicitly to every llm.chat call of this job (#770): never env
    # or module state, so concurrent classify / re-OCR calls are unaffected.
    reasoning_marker: bool = False
    # Dry-run scorecard overrides only (None = LOCAL_LLM_MODEL / llm.chat's
    # default effort); sent per call only when set, so the default request
    # body stays byte-identical.
    model: str | None = None
    reasoning_effort: str | None = None
    # #814: the lab extractor's model-proposed code step (off by default; the
    # extraction requests themselves never change with it)
    code_proposals: bool = False
    # #1137 v21: the clinical extractor's imaging crop for this job only (the
    # extraction scorecard's dry-run override); None = the deployed default
    # ``llm_extract_clinical.IMAGING_CROP_DEFAULT``
    imaging_crop: bool | None = None

    @property
    def params(self) -> dict:
        return sampling_params(self.sampling, self.thinking)

    @property
    def overrides(self) -> dict:
        """``llm.chat`` kwargs of the per-job model / effort overrides (only those set)."""
        out = {"model": self.model, "reasoning_effort": self.reasoning_effort}
        return {k: v for k, v in out.items() if v is not None}

    def report(self) -> dict:
        """Effective settings for a job report (numbers and modes only);
        ``code_proposals`` only while on (#814), so a report with the step off
        is unchanged."""
        out = {"thinking": "on" if self.thinking else "off", "sampling": self.sampling,
               "max_tokens": self.max_tokens, "timeout_s": self.timeout_s,
               "reasoning_marker": "on" if self.reasoning_marker else "off",
               **self.params, **self.overrides}  # fmt: skip
        if self.code_proposals:
            out["code_proposals"] = "on"
        return out


def settings(
    thinking: str | None = None,
    sampling: str | None = None,
    timeout_s: int | None = None,
    reasoning_marker: str | None = None,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    code_proposals: str | None = None,
    answer_budget: int | None = None,
) -> CallSettings:
    """Effective call settings: per-job overrides over the env defaults.

    Thinking ON keeps the full ``llm.REASONING_BUDGET`` (LM Studio counts the
    reasoning into ``max_tokens``, #689); thinking OFF gets the bounded answer
    budget ``LLM_EXTRACT_ANSWER_BUDGET`` so a repetition loop ends early.
    ``timeout_s``
    overrides ``LLM_EXTRACT_TIMEOUT_S``; ``reasoning_marker`` overrides
    ``LLM_EXTRACT_REASONING_MARKER`` (#770/#773; default on, it only takes
    effect with thinking OFF). The global ``LLM_REASONING_MARKER`` is never
    read here: it stays the default of every other ``llm.chat`` caller.
    Defaults (no env, no override) = the configuration of scorecard rows
    132/133: thinking off, qwen sampling, marker on, 300 s timeout.
    ``model`` / ``reasoning_effort``: the extraction scorecard's dry-run
    overrides (never a write: ``refuse_overrides_on_write``). ``code_proposals``
    ("on" / "off", #814) overrides ``LLM_LAB_CODE_PROPOSALS`` for a dry run.
    ``answer_budget`` (the extraction scorecard's dry-run override, bounded by
    ``validate_overrides``) replaces ``LLM_EXTRACT_ANSWER_BUDGET`` for the
    job; it is the thinking-OFF budget, so with thinking effectively on it
    raises ValueError instead of being silently ignored. A dry-only
    ``sampling`` profile comes only from the override, never from the env."""
    from oncofiles import config
    from oncofiles.curated import llm_code_proposals

    validate_overrides(thinking, sampling, timeout_s, reasoning_marker, model=model,
                       reasoning_effort=reasoning_effort,
                       code_proposals=code_proposals,
                       answer_budget=answer_budget)  # fmt: skip
    on = (thinking or config.LLM_EXTRACT_THINKING) == "on"
    mode = sampling or config.LLM_EXTRACT_SAMPLING
    if sampling is None and mode not in SAMPLING_MODES:
        mode = "qwen"  # an unknown env value (a dry-only profile too) = the default
    if answer_budget is not None and on:
        raise ValueError("answer_budget applies only with thinking off")
    budget = llm.REASONING_BUDGET if on else config.LLM_EXTRACT_ANSWER_BUDGET
    if answer_budget is not None:
        budget = answer_budget
    timeout = timeout_s if timeout_s is not None else config.LLM_EXTRACT_TIMEOUT_S
    marker = (
        reasoning_marker == "on"
        if reasoning_marker is not None
        else bool(config.LLM_EXTRACT_REASONING_MARKER)
    )
    return CallSettings(on, mode, int(budget), float(timeout), reasoning_marker=marker,
                        model=model, reasoning_effort=reasoning_effort,
                        code_proposals=llm_code_proposals.enabled(code_proposals))  # fmt: skip


@dataclass
class PageResult:
    page_number: int
    candidates: list[dict] = field(default_factory=list)
    dropped: Counter = field(default_factory=Counter)  # reason -> count
    error: str | None = None
    seconds: float = 0.0
    finish_reason: str | None = None
    error_kind: str | None = None
    error_class: str | None = None
    # the error was the local model being unavailable (``model_unavailable``)
    unavailable: bool = False
    refusal_retries: int = 0  # calls asked once more after a bare refusal (``_ask``)
    structured_output: str | None = None  # accepted | rejected (HTTP 400) | off
    answer: dict | None = None  # answer_shape() of the lab extractor: masked, in memory only
    answer_source: str | None = None  # content | reasoning
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reasoning_tokens: int | None = None
    thinking: str | None = None  # on | off (effective)
    sampling: str | None = None  # greedy | qwen (effective)
    reasoning_marker: bool | None = None  # marker setting of the call (#770)
    # page split (#773): counts only
    split: bool = False
    split_trigger: str | None = None  # truncated | proactive
    split_mode: str | None = None  # lines (#773) | density (#826)
    split_chunk_count: int = 0  # chunks the page was cut into (called or not)
    split_first_call: dict | None = None  # the truncated whole-page call
    split_chunks: list[dict] = field(default_factory=list)  # one per chunk CALLED
    split_duplicates_removed: int = 0
    # masked answer shape of each chunk called (#1353), only with a ``shape``
    # callback; in memory, never part of diagnostics(): the caller decides
    split_answers: list[dict | None] = field(default_factory=list)
    # context-loss check of the split (#773): candidates and those without a date
    items: int = 0
    date_null_items: int = 0

    def diagnostics(self) -> dict:
        """Counts and codes only — never page or answer text."""
        out = {"finish_reason": self.finish_reason, "structured_output": self.structured_output,
               "answer_source": self.answer_source, "seconds": round(self.seconds, 1),
               "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
               "reasoning_tokens": self.reasoning_tokens, "thinking": self.thinking,
               "sampling": self.sampling,
               "reasoning_marker": self.reasoning_marker}  # fmt: skip
        if self.error:
            out.update(error_kind=self.error_kind, error_class=self.error_class)
            if self.unavailable:
                out["model_unavailable"] = True
        if self.refusal_retries:
            out["refusal_retries"] = self.refusal_retries
        if self.answer:
            out["answer"] = self.answer
        out["split"] = self.split
        out.update(items=self.items, date_null_items=self.date_null_items)
        if self.split:
            out.update(split_trigger=self.split_trigger, split_mode=self.split_mode,
                       chunk_count=self.split_chunk_count,
                       chunks_called=len(self.split_chunks), first_call=self.split_first_call,
                       chunks=list(self.split_chunks),
                       duplicates_removed=self.split_duplicates_removed)  # fmt: skip
        return out

    @property
    def truncated(self) -> bool:
        return self.finish_reason == "length" or "truncated" in (self.error or "")

    @property
    def assessed(self) -> bool:
        """False for a truncated, empty or unparseable answer: the page was
        NOT read, which is never the same as "the model found nothing"."""
        return self.error is None and not self.truncated


# The model server's memory guard refuses a request for seconds at a time and
# the gateway passes that on as an HTTP 400 without a reason (#1654). A
# background read waits this long, holding no slot, and asks ONCE more; a second
# refusal, a timeout or any other error is not asked again.
REFUSAL_RETRY_DELAY_S = 20.0


def _ask(call: Callable[..., str], res: PageResult, info: dict, *args, **kwargs) -> str:
    try:
        return call(*args, info=info, **kwargs)
    except llm.LocalLLMBareRefusalError:
        res.refusal_retries += 1
        logger.info("llm call refused without a reason, one retry in %.0f s", REFUSAL_RETRY_DELAY_S)
        time.sleep(REFUSAL_RETRY_DELAY_S)
        info.clear()
        return call(*args, info=info, **kwargs)


def call_and_parse(
    res: PageResult,
    *,
    system: str,
    user: str,
    response_format: dict | None,
    parse_content: Callable[[str], Any],
    parse_reasoning: Callable[[str], Any],
    cfg: CallSettings,
    chat: Callable[..., str] | None = None,
    shape: Callable[[str, str], dict] | None = None,
    label: str = "llm extract",
    caller: str | None = None,
) -> Any:
    """Blocking. One model call for one page; returns the parsed answer, or
    ``None`` with ``res.error`` / ``error_kind`` / ``error_class`` set (the
    page is then NOT assessed). Fills the per-page diagnostics of ``res``.

    ``parse_content`` reads the ``content`` channel; ``parse_reasoning`` is the
    caller's STRICT validator for an answer found only in ``reasoning_content``
    (``res.answer_source = "reasoning"``: never machine-trusted downstream).
    ``shape(raw, field)`` optionally records the masked answer shape."""
    call = chat or llm.chat
    res.thinking = "on" if cfg.thinking else "off"
    res.sampling = cfg.sampling
    res.reasoning_marker = cfg.reasoning_marker
    # reasoning_marker is always explicit here (#770): this job's setting, never
    # read from shared state by the concurrent classify / re-OCR calls.
    if caller is None:  # #1044 log code; the code proposal step passes its own (#814)
        caller = "extract_clinical" if label.startswith("clinical") else "extract_lab"
    kwargs = {"max_tokens": cfg.max_tokens, "thinking": cfg.thinking,
              "timeout": cfg.timeout_s, "reasoning_marker": cfg.reasoning_marker,
              **cfg.params, **cfg.overrides, "caller": caller}  # fmt: skip
    info: dict = {}
    t0 = time.monotonic()
    try:
        try:
            if response_format is not None:
                answer = _ask(
                    call, res, info, system, user, response_format=response_format, **kwargs
                )
                res.structured_output = "accepted"
            else:
                answer = _ask(call, res, info, system, user, **kwargs)
                res.structured_output = "off"
        except llm.LocalLLMError as exc:
            if response_format is None or "HTTP 400" not in str(exc) or "truncated" in str(exc):
                raise
            # this server/model rejects structured output: strict instructions only
            res.structured_output = "rejected"
            info.clear()
            answer = _ask(call, res, info, system, user, **kwargs)
        _counts(res, info)
        res.finish_reason = info.get("finish_reason")
        raw, field_used = info.get("raw_content", answer or ""), "content"
        if (
            not llm.strip_think(answer or "").strip()
            and (info.get("reasoning_content") or "").strip()
        ):
            # LM Studio may put the whole answer in reasoning_content (#714 prod run)
            raw, field_used = info["reasoning_content"], "reasoning_content"
        if shape is not None:
            res.answer = shape(raw or "", field_used)
        if res.finish_reason == "length":
            raise llm.LocalLLMAnswerError("local LLM answer truncated: finish_reason=length")
        if field_used == "reasoning_content":
            parsed = parse_reasoning(raw)
            res.answer_source = "reasoning"
        else:
            parsed = parse_content(answer)
            res.answer_source = "content"
    except Exception as exc:  # any failure leaves the page "not assessed"
        _counts(res, info)
        res.finish_reason = res.finish_reason or info.get("finish_reason")
        res.error = str(exc)[:200]
        res.error_kind = error_kind(exc)
        res.unavailable = model_unavailable(exc)
        res.error_class = type(exc.__cause__ or exc).__name__
        if shape is not None and res.answer is None:
            raw = info.get("raw_content") or info.get("reasoning_content")
            if raw:
                res.answer = shape(raw, "content")
        res.seconds = time.monotonic() - t0
        # Kind/class/finish only — never the answer or page text.
        logger.warning(
            "%s: page %s not assessed (%s, %s, finish=%s)",
            label, res.page_number, res.error_kind, res.error_class, res.finish_reason,
        )  # fmt: skip
        return None
    res.seconds = time.monotonic() - t0
    return parsed


# ── page split (#773) ────────────────────────────────────────────────────

SPLIT_CHUNKS = 2  # one split level only: never recurse (bounded cost)
MAX_CALLS_PER_PAGE = 1 + SPLIT_CHUNKS  # whole page + 2 chunks, each <= the timeout
_HEADING_MAX_CHARS = 60
_PREFERRED_WINDOW = (0.3, 0.7)  # a preferred cut lies in this share of the text


def _is_heading(line: str) -> bool:
    """A generic section-heading line (no layout rules): a short line that is
    a markdown heading, ends with a colon, or is written in capitals."""
    s = line.strip()
    if not s or len(s) > _HEADING_MAX_CHARS:
        return False
    if s.startswith("#") or s.endswith(":"):
        return True
    letters = [c for c in s if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters)


def split_page_text(text: str) -> tuple[str, str] | None:
    """Split a page into 2 chunks at a line boundary near the middle (by
    characters), never inside a line. Prefers a cut after a blank line or
    before a heading line within the middle 30-70 % of the text, else the
    line boundary closest to the middle. ``chunk1 + "\\n" + chunk2 == text``.
    ``None`` when the page has fewer than 2 lines with content."""
    text = text or ""
    lines = text.split("\n")
    starts, pos = [], 0
    for line in lines:
        starts.append(pos)
        pos += len(line) + 1
    filled = [bool(line.strip()) for line in lines]
    cuts = [i for i in range(1, len(lines)) if any(filled[:i]) and any(filled[i:])]
    if not cuts:
        return None
    total = len(text)
    mid = total / 2
    lo, hi = _PREFERRED_WINDOW[0] * total, _PREFERRED_WINDOW[1] * total
    preferred = [
        i for i in cuts
        if lo <= starts[i] <= hi and (not filled[i - 1] or _is_heading(lines[i]))
    ]  # fmt: skip
    best = min(preferred or cuts, key=lambda i: (abs(starts[i] - mid), i))
    return "\n".join(lines[:best]), "\n".join(lines[best:])


# ── density split (#826) ─────────────────────────────────────────────────
# A dense lab page prints 40+ results on a few long ";"-separated lines: its
# answer never fits the answer budget, and half of such a page does not
# either. The density split cuts by RESULT COUNT instead: a long line is cut
# at its separators (never inside a segment, never inside brackets), and a
# chunk holds at most DENSE_SEGMENTS_PER_CHUNK result-like segments. Generic
# text shapes only (separators, brackets, digits, dates): no lab layout.

DENSE_SEGMENTS_PER_CHUNK = 12  # result-like segments per chunk (~1.5k answer tokens)
DENSE_PROACTIVE_SEGMENTS = 24  # more on a page: split before the first call
DENSE_MAX_CHUNKS = 8  # bounded cost; a denser page gets larger chunks
MAX_CALLS_PER_PAGE_DENSE = 1 + DENSE_MAX_CHUNKS  # truncated whole page + chunks
_CONTEXT_MAX_LINES = 8  # the first 3 and the last 5 when a page has more
_CONTEXT_MAX_CHARS = 200  # a longer line is no header line
_PREFIX_MAX_CHARS = 80

_OPENERS, _CLOSERS = "([{", ")]}"
_PRINTED_DATE = re.compile(
    r"(?<![\d.])\d{1,2}\.\s?\d{1,2}\.(?:\s?\d{4})?(?![\d,])|\d{4}-\d{2}-\d{2}"
)
_PRINTED_TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?!\d)")
# a day/month/year slash date ("21/11/2031", #1158): a dated Context line of
# the clinical imaging parts only (``by_lines``); the lab split is unchanged
_SLASH_DATE = re.compile(r"(?<![\d/])\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})(?![\d/])")
_LETTER = re.compile(r"[^\W\d_]")
_LABEL_COLON = re.compile(r"(?<!\d):|:(?!\d)")  # not the colon of a time ("07:40")
_COMMA_BEFORE_LABEL = re.compile(r",\s+(?=[^\W\d_])")


@dataclass(frozen=True)
class DensitySplit:
    """Opt-in settings of the density split for one extractor. ``by_lines``
    (#1104, the clinical imaging requests) counts text lines instead of
    result-like segments: an imaging finding ("Slezina bez zmeny.") holds no
    digit, so the segment count never sees how long its answer will be."""

    per_chunk: int = DENSE_SEGMENTS_PER_CHUNK
    proactive_over: int = DENSE_PROACTIVE_SEGMENTS
    max_chunks: int = DENSE_MAX_CHUNKS
    by_lines: bool = False
    # by lines only (#1353, the exercise extractor's turn lines): the Context
    # of a part is the last ``tail_context`` lines before it, verbatim, instead
    # of the earlier dated / heading lines. 0 = the rule above, unchanged.
    tail_context: int = 0


def text_line(line: str) -> bool:
    """A line that may hold an imaging item (``DensitySplit.by_lines``): it
    has letters and is not a heading (a heading, e.g. "CT staging <date>:",
    goes into the Context of the parts after it)."""
    s = line.strip()
    return bool(_LETTER.search(s)) and not _is_heading(s)


def count_text_lines(text: str) -> int:
    return sum(text_line(line) for line in (text or "").split("\n"))


@dataclass(frozen=True)
class DenseChunk:
    text: str  # verbatim pieces of the page, cut only at separators
    context: tuple[str, ...]  # earlier date / heading lines and label prefixes
    lines: int
    segments: int  # result-like segments in ``text``
    # Context diagnostics, counts only (#1426): context lines holding two or
    # more printed dates (a multi-day table header), date / heading lines left
    # out for being longer than ``_CONTEXT_MAX_CHARS`` (and how many of those
    # held two or more dates), lines cut by ``_CONTEXT_MAX_LINES``.
    context_multi_date: int = 0
    context_dropped_long: int = 0
    context_dropped_long_multi_date: int = 0
    context_cut: int = 0
    # earlier lines printing a date that were left out because they also hold
    # a result-like segment (a sampling line with a sample number) and their
    # label prefix prints no date
    context_dropped_dated_result: int = 0
    # such lines whose dated piece (``dated_head``) went into Context instead
    context_dated_head: int = 0


def prints_date(line: str) -> bool:
    return bool(_PRINTED_DATE.search(line))


def result_like(segment: str) -> bool:
    """A segment that may hold a result: a letter and a digit once printed
    dates and times are left out (so "Odber: 5.3.2027 07:40" is not one)."""
    s = _PRINTED_TIME.sub(" ", _PRINTED_DATE.sub(" ", segment))
    return bool(_LETTER.search(s)) and any(c.isdigit() for c in s)


def _depths(line: str) -> list[int]:
    """Bracket depth at every character; all zero when the line's brackets
    do not balance (OCR), so an unclosed bracket never hides every separator."""
    depth, out = 0, []
    for ch in line:
        if ch in _CLOSERS:
            depth -= 1
        if depth < 0:
            return [0] * len(line)
        out.append(depth)
        if ch in _OPENERS:
            depth += 1
    return out if depth == 0 else [0] * len(line)


def segment_spans(line: str, *, commas: bool = True) -> list[tuple[int, int]]:
    """``(start, end)`` of the separator-delimited segments of one line; a
    segment keeps its trailing separator, so the spans tile the line. Cuts
    after ";" outside brackets; with ``commas`` a line without one is cut
    after ", " in front of a letter (a decimal comma has no space after it)."""
    depths = _depths(line)
    cuts = [i + 1 for i, ch in enumerate(line) if ch == ";" and depths[i] == 0]
    if not cuts and commas:
        cuts = [m.end() for m in _COMMA_BEFORE_LABEL.finditer(line) if depths[m.start()] == 0]
    bounds = [0, *[c for c in cuts if 0 < c < len(line)], len(line)]
    return [(a, b) for a, b in zip(bounds, bounds[1:], strict=False) if a < b] or [(0, 0)]


def count_result_segments(text: str, *, commas: bool = True) -> int:
    """Result-like segments of a text. ``commas=False`` counts a line without
    ";" as one segment: the conservative count of the proactive trigger, so
    prose with many commas and numbers is not taken for a dense page."""
    return sum(
        result_like(line[a:b])
        for line in (text or "").split("\n")
        for a, b in segment_spans(line, commas=commas)
    )


def _label_prefix(line: str, first_end: int) -> str | None:
    """The leading label of a line: its text before the first colon of the
    first segment ("Biochémia", "labor. 9.9.2027"), when short and not itself
    a result."""
    m = _LABEL_COLON.search(line[: min(first_end, _PREFIX_MAX_CHARS + 1)])
    prefix = line[: m.start()].strip() if m else ""
    return prefix if prefix and not result_like(prefix) else None


def _wrapped_tail(lines: list[str], unit: tuple) -> bool:
    """The rest of a result wrapped onto the next line ("KREA S 71,3" / ".. 69,7;"):
    it opens a line, holds a number but no letter and no date, and the line
    before did not end its segment. It stays with that result."""
    li, a, b, _ = unit
    text = lines[li][a:b]
    if a or not li or lines[li - 1].rstrip().endswith((";", ":")):
        return False
    has_digit = any(c.isdigit() for c in text)
    return has_digit and not _LETTER.search(text) and not _PRINTED_DATE.search(text)


def split_by_density(
    text: str,
    per_chunk: int = DENSE_SEGMENTS_PER_CHUNK,
    max_chunks: int = DENSE_MAX_CHUNKS,
    *,
    by_lines: bool = False,
    tail_context: int = 0,
) -> list[DenseChunk] | None:
    """Cut a page into chunks of at most ``per_chunk`` result-like segments,
    only at line boundaries and at separators inside a line. ``None`` when the
    page holds no more than ``per_chunk`` such segments (nothing to gain).
    A page needing more than ``max_chunks`` chunks gets ``max_chunks`` larger
    ones (bounded cost; such a chunk may truncate → page not assessed).

    Text between two results (headings, date lines) goes with the results
    after it. Every chunk carries ``context``: the earlier lines of the page
    that hold a date or are a heading and no result, the label prefix of an
    earlier result line when that prefix prints a date, and, for a chunk that
    starts inside a line, that line's own label prefix.

    ``by_lines`` (#1104): whole lines are the units and ``text_line`` decides
    which count (a line is never cut); every earlier line that prints a date
    or is a heading (also one that is itself a unit, e.g. "CT staging:
    <date>") goes into the Context of the parts after it. With
    ``tail_context`` (by lines only) the Context of a part is instead the
    last ``tail_context`` non-empty lines before it, verbatim (a transcript's
    previous turns: an exercise named in one turn and dosed in the next)."""
    lines = (text or "").split("\n")
    if by_lines:
        spans = [[(0, len(line))] for line in lines]
        is_unit = text_line
    else:
        spans = [segment_spans(line) for line in lines]
        is_unit = result_like
    units = [(li, a, b, is_unit(lines[li][a:b])) for li, ss in enumerate(spans) for a, b in ss]
    total = sum(u[3] for u in units)
    if per_chunk < 1 or total <= per_chunk:
        return None
    if math.ceil(total / per_chunk) > max_chunks:
        per_chunk = math.ceil(total / max(1, max_chunks))
    groups: list[list[tuple]] = []
    cur: list[tuple] = []
    count, last_result = 0, -1
    for unit in units:
        if unit[3] and count == per_chunk:
            groups.append(cur[: last_result + 1])
            cur, count = cur[last_result + 1 :], 0
        cur.append(unit)
        if unit[3]:
            count, last_result = count + 1, len(cur) - 1
        elif not by_lines and last_result == len(cur) - 2 >= 0 and _wrapped_tail(lines, unit):
            last_result += 1
    groups.append(cur)

    has_result = [False] * len(lines)
    for li, _a, _b, is_result in units:
        has_result[li] = has_result[li] or is_result
    prefixes = [_label_prefix(line, ss[0][1]) for line, ss in zip(lines, spans, strict=True)]
    out: list[DenseChunk] = []
    for group in groups:
        by_line: dict[int, list[tuple]] = {}
        for unit in group:
            by_line.setdefault(unit[0], []).append(unit)
        pieces = [lines[li][us[0][1] : us[-1][2]].strip() for li, us in by_line.items()]
        first_line, first_start = group[0][0], group[0][1]
        context = []
        if by_lines and tail_context > 0:
            before = [line.strip() for line in lines[:first_line] if line.strip()]
            out.append(
                DenseChunk(
                    text="\n".join(pieces).strip("\n"),
                    context=tuple(before[-tail_context:]),
                    lines=len(by_line),
                    segments=sum(u[3] for u in group),
                )
            )
            continue
        dropped_long = dropped_long_multi = dropped_dated_result = dated_heads = 0
        for j in range(first_line):
            line = lines[j].strip()
            if not line:
                continue
            if not has_result[j] or by_lines:  # by lines: a dated block heading is a unit
                if (
                    _PRINTED_DATE.search(line)
                    or _is_heading(line)
                    or (by_lines and _SLASH_DATE.search(line))
                ):
                    if len(line) <= _CONTEXT_MAX_CHARS:
                        context.append(line)
                    else:
                        dropped_long += 1
                        dropped_long_multi += _multi_date(line)
            elif prefixes[j] and _PRINTED_DATE.search(prefixes[j]):
                context.append(prefixes[j] + ":")
            elif head := dated_head(line):
                context.append(head)  # #1426: the date of a sampling line
                dated_heads += 1
            elif _PRINTED_DATE.search(line):
                dropped_dated_result += 1
        if first_start > 0 and prefixes[first_line]:
            context.append(prefixes[first_line] + ":")
        cut = max(0, len(context) - _CONTEXT_MAX_LINES)
        if len(context) > _CONTEXT_MAX_LINES:
            context = context[:3] + context[-(_CONTEXT_MAX_LINES - 3) :]
        out.append(
            DenseChunk(
                text="\n".join(pieces).strip("\n"),
                context=tuple(context),
                lines=len(by_line),
                segments=sum(u[3] for u in group),
                context_multi_date=sum(_multi_date(c) for c in context),
                context_dropped_long=dropped_long,
                context_dropped_long_multi_date=dropped_long_multi,
                context_cut=cut,
                context_dropped_dated_result=dropped_dated_result,
                context_dated_head=dated_heads,
            )
        )
    return out


def heading_context(lines: list[str]) -> tuple[str, ...]:
    """The date and heading lines among ``lines`` that hold no result, at most
    ``_CONTEXT_MAX_LINES`` (the first 3 and the last 5), as a chunk's Context."""
    out = []
    for raw in lines:
        line = raw.strip()
        if not line or len(line) > _CONTEXT_MAX_CHARS:
            continue
        if any(result_like(raw[a:b]) for a, b in segment_spans(raw)):
            continue
        if _PRINTED_DATE.search(line) or _is_heading(line):
            out.append(line)
    if len(out) > _CONTEXT_MAX_LINES:
        out = out[:3] + out[-(_CONTEXT_MAX_LINES - 3) :]
    return tuple(out)


_DATED_HEAD_MAX_WORDS = 4  # label words kept in front of the date


def dated_head(line: str) -> str | None:
    """The dated piece of a line that also holds a result-like segment
    (#1426: "Odobraté 3.5.2027 07:40 vzorka 4417", whose sample number made
    the whole line a result line, so later chunks lost the page's date): the
    LAST printed date with a clock time right after it, and up to
    ``_DATED_HEAD_MAX_WORDS`` words before it that hold no digit. Generic
    shapes only (dates, times, digits), no label words. None when the line
    prints no date or the piece would be result-like or too long."""
    matches = list(_PRINTED_DATE.finditer(line))
    if not matches:
        return None
    last = matches[-1]
    end = last.end()
    clock = re.match(r"\s*,?\s*(\d{1,2}:\d{2}(?::\d{2})?)(?!\d)", line[end:])
    if clock:
        end += clock.end()
    words = line[: last.start()].split()
    kept: list[str] = []
    for word in reversed(words):
        if len(kept) == _DATED_HEAD_MAX_WORDS or any(c.isdigit() for c in word):
            break
        kept.insert(0, word)
    head = " ".join([*kept, line[last.start() : end].strip()]).strip()
    probe = " ".join([*kept, last.group(0)])  # the clock time is no result
    if not head or len(head) > _CONTEXT_MAX_CHARS or result_like(probe):
        return None
    return head


def _multi_date(line: str) -> bool:
    """Two or more distinct printed dates on one line (a multi-day header)."""
    return len({m.group(0).replace(" ", "") for m in _PRINTED_DATE.finditer(line)}) >= 2


def dense_chunk_user(page_number: int, index: int, count: int, chunk: DenseChunk) -> str:
    """The user message of one density chunk. Context lines are marked as
    such: they only date the results under "Text:"."""
    head = f"Page {page_number}, part {index} of {count}:\n"
    if not chunk.context:
        return head + chunk.text
    return head + "Context:\n" + "\n".join(chunk.context) + "\nText:\n" + chunk.text


@dataclass
class AnswerPart:
    """The parsed answer of one call, with the channel it came from (an item
    from the reasoning channel stays unverified, chunk by chunk)."""

    parsed: Any
    answer_source: str | None


def context_diag(chunk: DenseChunk) -> dict:
    """Counts only (#1426): what the chunk's Context carried and left out."""
    return {
        "context_lines": len(chunk.context),
        "context_multi_date": chunk.context_multi_date,
        "context_dropped_long": chunk.context_dropped_long,
        "context_dropped_long_multi_date": chunk.context_dropped_long_multi_date,
        "context_cut": chunk.context_cut,
        "context_dropped_dated_result": chunk.context_dropped_dated_result,
        "context_dated_head": chunk.context_dated_head,
    }


def _call_diag(r: PageResult, lines: int | None = None, segments: int | None = None) -> dict:
    out = {"finish_reason": r.finish_reason, "prompt_tokens": r.prompt_tokens,
           "completion_tokens": r.completion_tokens, "reasoning_tokens": r.reasoning_tokens,
           "seconds": round(r.seconds, 1)}  # fmt: skip
    if lines is not None:
        out.update(lines=lines, answer_source=r.answer_source)
    if segments is not None:
        out["segments"] = segments  # result-like segments in the chunk (#826)
    if r.error:
        out["error_kind"] = r.error_kind
    return out


def _sum(values) -> int | None:
    nums = [v for v in values if v is not None]
    return sum(nums) if nums else None


def call_page(
    res: PageResult,
    *,
    text: str,
    system: str,
    response_format: dict | None,
    parse_content: Callable[[str], Any],
    parse_reasoning: Callable[[str], Any],
    cfg: CallSettings,
    chat: Callable[..., str] | None = None,
    shape: Callable[[str, str], dict] | None = None,
    label: str = "llm extract",
    split_lines: int | None = None,
    density: DensitySplit | None = None,
    context: tuple[str, ...] | None = None,
    caller: str | None = None,
) -> list[AnswerPart] | None:
    """Blocking. The page's answer as a list of parts (1, or one per chunk
    after a split), or ``None`` when the page is NOT assessed (``res.error``
    set).

    One call for the whole page. Only when that answer is truncated
    (``finish=length``) is the page text split ONCE into 2 line-boundary
    chunks (``split_page_text``), each chunk called once with the same
    settings. A chunk that is not assessed (truncated, empty, unparseable,
    timeout) leaves the whole page not assessed: there is no second split
    level, so a page costs at most ``MAX_CALLS_PER_PAGE`` calls of at most
    ``cfg.timeout_s`` each. With ``split_lines`` (default
    ``LLM_EXTRACT_SPLIT_LINES``, 0 = off) > 0, a page of more lines is split
    before the first call (2 calls).

    With ``density`` (#826, opt-in per extractor; ``None`` = exactly the
    behaviour above) a page holding more than ``density.proactive_over``
    result-like segments (";" lists and lines only, not comma lists) is sent
    as density chunks right away (no whole-page call), and a truncated page
    that ``split_by_density`` can cut is retried as density chunks instead of
    the 2 line chunks. Still one split level: a chunk that is not assessed
    leaves the page not assessed, so a page costs at most
    ``1 + density.max_chunks`` calls.

    With ``context`` (#1137, the imaging request of an oncology page; ``None``
    = exactly the behaviour above) ``text`` is a crop of the page, not the
    whole page: the user message says so and carries these page lines as
    "Context:" before "Text:", and every density chunk carries them in front
    of its own Context lines.

    ``caller`` (#1353) is the ``llm.CALLERS`` code of every call of the page;
    ``None`` keeps ``call_and_parse``'s label rule (the lab / clinical codes).

    The caller verifies every item against the FULL page text and calls
    ``dedupe_split`` on its candidates."""
    from oncofiles import config

    limit = config.LLM_EXTRACT_SPLIT_LINES if split_lines is None else split_lines
    common = {"system": system, "response_format": response_format,
              "parse_content": parse_content, "parse_reasoning": parse_reasoning,
              "cfg": cfg, "chat": chat, "shape": shape}  # fmt: skip
    if caller is not None:
        common["caller"] = caller
    user = f"Page {res.page_number}:\n"
    if context is not None:  # a crop of the page (#1137)
        user = f"Page {res.page_number}, imaging lines only:\n"
        if context:
            user += "Context:\n" + "\n".join(context) + "\nText:\n"

    def dense_requests() -> list[_ChunkRequest] | None:
        chunks = split_by_density(
            text, density.per_chunk, density.max_chunks, by_lines=density.by_lines,
            tail_context=density.tail_context,
        )  # fmt: skip
        if chunks is None:
            return None
        if context:
            chunks = [
                replace(c, context=tuple(dict.fromkeys((*context, *c.context)))) for c in chunks
            ]
        return [
            _ChunkRequest(
                dense_chunk_user(res.page_number, i, len(chunks), c),
                c.lines,
                c.segments,
                context_diag(c),
            )
            for i, c in enumerate(chunks, 1)
        ]

    def line_requests() -> list[_ChunkRequest] | None:
        chunks = split_page_text(text)
        if chunks is None:
            return None
        return [_ChunkRequest(user + c, len(c.split("\n"))) for c in chunks]

    def dense_count() -> int:
        if density.by_lines:
            return count_text_lines(text)
        return count_result_segments(text, commas=False)

    if density is not None and dense_count() > density.proactive_over:
        requests = dense_requests()
        if requests is not None:
            return _call_chunks(res, requests, "proactive", "density", None, label, common)
    if limit > 0 and len(text.split("\n")) > limit:
        requests = line_requests()
        if requests is not None:
            return _call_chunks(res, requests, "proactive", "lines", None, label, common)
    parsed = call_and_parse(res, user=user + text, label=label, **common)
    if parsed is not None:
        return [AnswerPart(parsed, res.answer_source)]
    if not res.truncated:
        return None  # timeout, HTTP, unparseable: a split would not help
    first = _call_diag(res)
    if density is not None:
        requests = dense_requests()
        if requests is not None:
            return _call_chunks(res, requests, "truncated", "density", first, label, common)
    requests = line_requests()
    if requests is None:
        return None  # a single line cannot be split: stays not assessed
    return _call_chunks(res, requests, "truncated", "lines", first, label, common)


@dataclass(frozen=True)
class _ChunkRequest:
    user: str  # the whole user message of the chunk call
    lines: int
    segments: int | None = None  # density chunks only
    context: dict | None = None  # density chunks only: ``context_diag`` counts


def _call_chunks(
    res: PageResult,
    chunks: list[_ChunkRequest],
    trigger: str,
    mode: str,
    first: dict | None,
    label: str,
    common: dict,
) -> list[AnswerPart] | None:
    cfg: CallSettings = common["cfg"]
    parts: list[AnswerPart] = []
    called: list[PageResult] = []
    failed: PageResult | None = None
    for i, chunk in enumerate(chunks, 1):
        cr = PageResult(page_number=res.page_number)
        parsed = call_and_parse(
            cr, user=chunk.user, label=f"{label} (chunk {i}/{len(chunks)})", **common
        )
        called.append(cr)
        res.split_answers.append(cr.answer)
        diag = _call_diag(cr, lines=chunk.lines, segments=chunk.segments)
        if chunk.context is not None:
            diag.update(chunk.context)
        res.split_chunks.append(diag)
        if parsed is None:
            failed = cr  # the page stays not assessed: the next chunk is not called
            break
        parts.append(AnswerPart(parsed, cr.answer_source))
    res.split, res.split_trigger, res.split_first_call = True, trigger, first
    res.split_mode, res.split_chunk_count = mode, len(chunks)
    res.thinking = "on" if cfg.thinking else "off"
    res.sampling, res.reasoning_marker = cfg.sampling, cfg.reasoning_marker
    calls = ([res] if first is not None else []) + called
    res.seconds = sum(r.seconds for r in calls)
    res.refusal_retries = sum(r.refusal_retries for r in calls)
    res.prompt_tokens = _sum(r.prompt_tokens for r in calls)
    res.completion_tokens = _sum(r.completion_tokens for r in calls)
    res.reasoning_tokens = _sum(r.reasoning_tokens for r in calls)
    res.structured_output = called[0].structured_output
    if failed is not None:
        res.finish_reason = failed.finish_reason
        res.error = f"split chunk {len(called)}/{len(chunks)} not assessed: {failed.error}"[:200]
        res.error_kind, res.error_class = failed.error_kind, failed.error_class
        res.unavailable = failed.unavailable
        res.answer, res.answer_source = failed.answer, None
        logger.warning(
            "%s: page %s split (%s, %s), chunk %s/%s not assessed (%s, finish=%s)",
            label, res.page_number, trigger, mode, len(called), len(chunks), failed.error_kind,
            failed.finish_reason,
        )  # fmt: skip
        return None
    res.finish_reason = called[-1].finish_reason
    res.error = res.error_kind = res.error_class = None
    res.unavailable = False
    res.answer = called[0].answer
    sources = {p.answer_source for p in parts}
    res.answer_source = "reasoning" if "reasoning" in sources else "content"
    logger.info(
        "%s: page %s assessed after split (%s, %s, %s chunks)",
        label, res.page_number, trigger, mode, len(chunks),
    )  # fmt: skip
    return parts


def _is_date_field(key: str) -> bool:
    return key == "date_as_printed" or key.endswith("_date_as_printed")


def date_is_null(cand: dict) -> bool:
    """True when none of the item's printed date fields holds a value (lab
    ``date_as_printed``; clinical ``date_as_printed`` / ``start_…`` /
    ``end_…``). An item without any date field counts as null."""
    return not any(v for k, v in cand.items() if _is_date_field(k))


def finish_candidates(res: PageResult) -> None:
    """After an extractor has collected a page's candidates: drop exact
    duplicates of a split page, then count items and items without a date
    (the split's context-loss check, #773). Counts only."""
    dedupe_split(res)
    res.items = len(res.candidates)
    res.date_null_items = sum(date_is_null(c) for c in res.candidates)


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


DATE_NULL_KEYS = tuple(
    f"{k}_{n}" for n in ("split", "unsplit") for k in ("items", "date_null_items", "date_null_rate")
)


def date_null_totals(page_results: list[PageResult]) -> dict:
    """Report totals: items without a date / items, for split vs unsplit
    pages (assessed pages only; a page not assessed has no items). Counts and
    rates only."""
    out: dict = {}
    for name, flag in (("split", True), ("unsplit", False)):
        pages = [p for p in page_results if p.assessed and p.split is flag]
        items = sum(p.items for p in pages)
        null = sum(p.date_null_items for p in pages)
        out.update({f"items_{name}": items, f"date_null_items_{name}": null,
                    f"date_null_rate_{name}": _rate(null, items)})  # fmt: skip
    return out


def dedupe_split(res: PageResult) -> None:
    """Drop exact duplicate candidates of a split page: the same item (same
    kind, same evidence, same fields) returned twice, e.g. by both chunks for
    a repeated line. Two different items quoting one printed line (two values
    on one row) are both kept. An unsplit page is left exactly as before."""
    if not res.split:
        return
    seen: set[str] = set()
    kept: list[dict] = []
    for cand in res.candidates:
        key = json.dumps(cand, sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            res.split_duplicates_removed += 1
            continue
        seen.add(key)
        kept.append(cand)
    res.candidates = kept


def _counts(res: PageResult, info: dict) -> None:
    for key in ("prompt_tokens", "completion_tokens", "reasoning_tokens"):
        value = info.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            setattr(res, key, value)


def warnings(page_results: list[PageResult]) -> list[dict]:
    """Report warnings of a document: a fallback or a cut-off answer must be
    visible, never a silent pass. Counts of pages only."""
    counts = {
        "answer_from_reasoning_channel": sum(p.answer_source == "reasoning" for p in page_results),
        "truncated": sum(p.truncated for p in page_results),
        "page_errors": sum(p.error is not None and not p.truncated for p in page_results),
        # pages sent as chunks (#773, #826); each chunk call is in page_diagnostics
        "split_pages": sum(p.split for p in page_results),
    }
    return [{"warning": k, "pages": n} for k, n in counts.items() if n]


def merge_warnings(reports: list[dict]) -> list[dict]:
    """Sum the per-document ``warnings`` of a job report."""
    total: Counter = Counter()
    for r in reports:
        for w in r.get("warnings") or []:
            total[w["warning"]] += int(w.get("pages") or 0)
    return [{"warning": k, "pages": n} for k, n in total.items() if n]
