"""Persisted reports of finished DRY extraction jobs (#1240).

A dry clinical / lab / shadow job keeps its report in the in-memory job
registry, which a deploy drops. When such a job ends, one ``curated_runs``
row with trigger ``TRIGGER`` keeps what an operator needs to read it later:
codes, counts and document ids only. Never a run (``_NOT_RUNS``), never a
preview gate, never a scorecard baseline.

Whitelist on three levels: the top-level keys, the per-document keys, and
every string inside them must look like a code (no spaces, short). Masked
labels, the label review list, page diagnostics (answer shapes) and date
shapes are never kept."""

from __future__ import annotations

import re

TRIGGER = "dry_report"

# job kinds whose finished dry report is persisted (all in ``_NO_WRITE_KINDS``)
KINDS = frozenset({"clinical_preview", "llm_shadow", "lab_preview"})

_TOP_KEYS = (
    "dry_run", "extractor", "verifier", "writer", "dob_known", "write_enabled", "automatic",
    "replace", "settings", "timing", "warnings", "totals", "documents",
)  # fmt: skip

_DATE_NULL_KEYS = tuple(
    f"{k}_{n}" for n in ("split", "unsplit") for k in ("items", "date_null_items", "date_null_rate")
)

DOC_KEYS = frozenset(
    {
        # identity and outcome
        "document_id",
        "category",
        "result",
        "error",
        "reason",
        "profile",
        "method",
        # pages and model calls
        "pages",
        "pages_used",
        "pages_not_assessed",
        "pages_truncated",
        "page_errors",
        "finish_reasons",
        "error_kinds",
        "answer_sources",
        "calls_by_profile",
        "seconds",
        "warnings",
        "dob_known",
        "birth_date_guard",
        "dates_unchecked_no_dob",
        "facts_from_content",
        "facts_from_reasoning",
        *_DATE_NULL_KEYS,
        # clinical
        "counts",
        "unverified_reasons",
        "dropped",
        "imaging",
        "replace",
        "replace_code",
        "replace_would_remove",
        "replace_would_remove_machine",
        "replace_kept_machine",
        # lab (shadow_compare buckets, write plan)
        "rule_facts_stored",
        "rule_facts_by_verification",
        "rule_facts_no_value",
        "rule_facts_on_unassessed_pages",
        "rule_facts",
        "rule_facts_compared_unverified",
        "agree_with_unverified_rule",
        "llm_facts",
        "llm_machine",
        "llm_unverified",
        "agree",
        "agree_machine",
        "parser_crosscheck",
        "crosscheck_pages",
        "value_mismatch",
        "date_mismatch",
        # #1363: date_mismatch by the LLM fact's own date (counts)
        "date_mismatch_no_date",
        "date_mismatch_document_date",
        "date_mismatch_report_role",
        "date_mismatch_unparsed",
        "date_mismatch_unverified_date",
        "date_mismatch_printed",
        "rule_only",
        "llm_only",
        "llm_no_value",
        "llm_uncoded",
        "value_mismatch_codes",
        "date_mismatch_codes",
        "rule_only_codes",
        "llm_only_codes",
        "llm_no_value_codes",
        "agreement_by_code",
        "would_store",
        "rerun",  # codes of machine rows a re-run left out or replaced by another value
        "skipped",
        "code_proposals",
        "printed_duplicates",  # #1495: a transcript's facts a printed value hides
    }  # fmt: skip
)

# a code, a version, a model alias, an ISO time; never a phrase or a label
_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+@\-]{0,79}$")
_MAX_DEPTH = 6
_DROP = object()  # marker: a value that is not kept


def _code(value: object) -> bool:
    return isinstance(value, str) and bool(_CODE_RE.match(value))


def code_or_empty(value: object) -> str:
    """The value when it looks like a code, else an empty string (no free text)."""
    return value if isinstance(value, str) and _code(value) else ""


def codes_only(value: object, depth: int = 0) -> object:
    """Numbers, booleans, None and code-like strings; dicts with code keys and
    lists of those, recursively. Anything else is dropped (``_DROP``)."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return value if _code(value) else _DROP
    if depth >= _MAX_DEPTH:
        return _DROP
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not _code(str(k)):
                continue
            c = codes_only(v, depth + 1)
            if c is not _DROP:
                out[str(k)] = c
        return out
    if isinstance(value, list | tuple):
        return [c for c in (codes_only(v, depth + 1) for v in value) if c is not _DROP]
    return _DROP


def _doc(entry: object) -> dict | None:
    if not isinstance(entry, dict):
        return None
    out = codes_only({k: v for k, v in entry.items() if k in DOC_KEYS})
    return out if isinstance(out, dict) else None


def persisted(kind: str, job: dict) -> dict:
    """What goes into ``curated_runs.report_json`` for a finished dry job."""
    report = job.get("report") if isinstance(job.get("report"), dict) else {}
    out: dict = {"kind": kind, "state": job.get("state")}
    error = job.get("error")
    if _code(error):
        out["error"] = error
    for key in ("started_at", "finished_at"):
        if _code(job.get(key)):
            out[key] = job[key]
    for key in _TOP_KEYS:
        if key not in report:
            continue
        if key == "documents":
            docs = [_doc(d) for d in report.get("documents") or []]
            out["documents"] = [d for d in docs if d is not None]
            continue
        value = codes_only(report[key])
        if value is not _DROP:
            out[key] = value
    return out
