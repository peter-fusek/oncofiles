"""Answer budgets, timeouts and the truncation guard of the OCR and
classification calls (#1589).

Every value is a runtime env read at CALL time (no restart-only constant) and
every default is "unset = today's request": while a name is unset (or ``0``,
empty, not a positive number) the caller adds no keyword to its ``llm.chat``
call, so the request body and the client timeout are byte for byte the ones
sent before this module existed (locked by the existing request locks and
``tests/test_1589_ocr_truncation_budgets.py``).

``LOCAL_LLM_OCR_ANSWER_BUDGET`` (tokens)
    ``max_tokens`` of every OCR transcription call: ingest (``ocr_ingest`` /
    ``holding_extract`` and its near-empty retry, turned and script re-reads)
    and re-OCR / re-read passes, halves, probes and retries. Unset: ingest
    sends ``llm.REASONING_BUDGET``, re-OCR ``reocr.REOCR_BUDGET``. The
    orientation question and the video frame description keep their own small
    budgets.
``LOCAL_LLM_OCR_TIMEOUT_S`` (seconds)
    The per-call timeout of the same calls. Unset: ``LOCAL_LLM_TIMEOUT_S``.
``CURATED_CLASSIFY_ANSWER_BUDGET`` (tokens), ``CURATED_CLASSIFY_TIMEOUT_S``
    The first classification call. Unset: ``llm.REASONING_BUDGET`` and
    ``LOCAL_LLM_TIMEOUT_S``.
``LOCAL_LLM_GATEWAY_TIMEOUT_S`` (seconds)
    The request limit of the gateway in front of the model. Unset = no
    ceiling = today. Used by the classification retry rule below.
``LOCAL_LLM_OCR_TRUNCATION_GUARD`` (only the exact value ``true``)
    Default off. On: an ingest transcription cut at ``finish_reason=length``
    is not kept as page text (``extract._vision_pages``).

The ``LOCAL_LLM_`` names reach the re-OCR child through its env allowlist
prefix (``reocr_child.ENV_ALLOW_PREFIXES``); the child makes no classification
call, so the two ``CURATED_CLASSIFY_`` names are not passed to it.

**Classification retry rule** (``classify.propose``): a first answer that ran
out of its budget is asked ONCE more with twice the budget and twice the
timeout, as before. With ``LOCAL_LLM_GATEWAY_TIMEOUT_S`` set, a retry whose
doubled timeout would exceed the ceiling is DROPPED (the first error stands,
the document goes to review as a per-document answer failure): a request the
gateway cuts before the model can spend the doubled budget ends as a
transport error, which the runner reads as "local model unavailable" and
aborts the whole run. The budget is never doubled without its time.

**OCR cache key** (``extract.ingest_config``): a set OCR answer budget and a
switched-on guard are part of the key, each only when set, so the key is
unchanged while both are unset. A finished answer does not depend on
``max_tokens``, but a reading kept although it was cut does, and a reading
cached before the guard was switched on may be a cut one. The timeout never
changes a finished answer and is not in the key. The recorded OCR prompt
version stays as it is (no prompt or page-preparation change). The classification proposal
cache (``classify.cache_version``) is unchanged: only complete, parsed answers
are cached and those do not depend on the budget.

Codes and numbers only; this module never sees document text.
"""

from __future__ import annotations

import os

OCR_ANSWER_BUDGET_ENV = "LOCAL_LLM_OCR_ANSWER_BUDGET"
OCR_TIMEOUT_ENV = "LOCAL_LLM_OCR_TIMEOUT_S"
OCR_TRUNCATION_GUARD_ENV = "LOCAL_LLM_OCR_TRUNCATION_GUARD"
CLASSIFY_ANSWER_BUDGET_ENV = "CURATED_CLASSIFY_ANSWER_BUDGET"
CLASSIFY_TIMEOUT_ENV = "CURATED_CLASSIFY_TIMEOUT_S"
GATEWAY_TIMEOUT_ENV = "LOCAL_LLM_GATEWAY_TIMEOUT_S"

# The Extraction.error code of a document whose transcription was cut while
# the guard is on (the runner's note "extraction failed: <code> …" maps to the
# review code ``extraction_failed``).
TRUNCATED_CODE = "ocr_answer_truncated"


def _positive_int(name: str) -> int | None:
    try:
        value = int(os.environ.get(name, "").strip() or 0)
    except ValueError:
        return None
    return value if value > 0 else None


def _positive_float(name: str) -> float | None:
    try:
        value = float(os.environ.get(name, "").strip() or 0)
    except ValueError:
        return None
    # NaN and infinity are not a timeout
    return value if 0 < value < float("inf") else None


def ocr_answer_budget() -> int | None:
    return _positive_int(OCR_ANSWER_BUDGET_ENV)


def ocr_timeout_s() -> float | None:
    return _positive_float(OCR_TIMEOUT_ENV)


def classify_answer_budget() -> int | None:
    return _positive_int(CLASSIFY_ANSWER_BUDGET_ENV)


def classify_timeout_s() -> float | None:
    return _positive_float(CLASSIFY_TIMEOUT_ENV)


def gateway_timeout_s() -> float | None:
    return _positive_float(GATEWAY_TIMEOUT_ENV)


def truncation_guard_on() -> bool:
    return os.environ.get(OCR_TRUNCATION_GUARD_ENV, "") == "true"


def _kwargs(budget: int | None, timeout: float | None) -> dict:
    out: dict = {}
    if budget is not None:
        out["max_tokens"] = budget
    if timeout is not None:
        out["timeout"] = timeout
    return out


def ocr_kwargs() -> dict:
    """Keywords an OCR transcription call adds to ``llm.chat``: empty while
    both OCR settings are unset."""
    return _kwargs(ocr_answer_budget(), ocr_timeout_s())


def classify_kwargs() -> dict:
    """Keywords of the first classification call: empty while unset."""
    return _kwargs(classify_answer_budget(), classify_timeout_s())


def retry_within_gateway(retry_timeout_s: float) -> bool:
    """May a retry with this timeout be sent? Always without a ceiling."""
    ceiling = gateway_timeout_s()
    return ceiling is None or retry_timeout_s <= ceiling


def cache_config() -> dict:
    """What the OCR cache key gains: nothing while unset."""
    out: dict = {}
    if (budget := ocr_answer_budget()) is not None:
        out["answer_budget"] = budget
    if truncation_guard_on():
        out["truncation_guard"] = True
    return out
