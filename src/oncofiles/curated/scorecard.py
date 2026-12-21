"""Extraction scorecard (#773): one dry run over a fixed page set, counts only.

Every extraction change (prompt, ``fact_codes`` data, sampling, split,
parallelism) is measured on the same documents before it ships. The job in
``tools/curated.py`` runs the existing extractors and verifiers
(``_clinical_work`` + ``_clinical_entry`` / ``_lab_shadow_work`` +
``_lab_shadow_entry``); this module only turns their per-document reports
into a scorecard and compares two scorecards.

Everything here is pure and keeps **numbers and codes only**: a card is built
from an allow-list of keys, every string is a short code (``[a-z0-9_:.-]``),
and nothing from a page, an answer or an evidence passage is ever copied —
not even the masked answer shape of the page diagnostics. The one exception
is a lab card's ``unmapped_labels`` (#814), the label review list of
``llm_extract.unmapped_labels`` (digit-masked, at most 60 characters, never a
value), re-checked by ``review_labels`` and kept on the in-memory card only:
``persisted`` stores no card.

Metrics (per page, per document and in total):

* stability: % ``finish=stop``, timeouts, truncations, pages not assessed,
  % pages with ``reasoning_tokens`` > ``REASONING_TOKENS_MAX`` (≈0 expected
  with thinking off);
* speed: p50 / p95 seconds and completion tokens per page (nearest rank);
  per call (#1137): model calls, the largest single-call prompt (p95),
  completion tokens per second per call and per card (p50 / p95), and
  completion tokens wasted on whole-page calls cut at ``finish=length``
  before a split. Added fields only: no existing total changed meaning, so
  ``SCORECARD_VERSION`` stays (a baseline without them shows ``None``);
* trust: items machine / unverified / dropped per kind, unverified and drop
  reason codes, % machine;
* lab agreement against the stored rule facts, one bucket per fact as
  ``llm_extract.bucket_facts`` decides (#826): agree / value_mismatch /
  date_mismatch / rule_only / llm_only / llm_no_value / llm_uncoded
  (+ ``parser_crosscheck`` on transcription pages).
  ``comparable`` = agree + value_mismatch (same code and day on both sides);
  ``pct_agree`` = agree / comparable;
* dates (context-loss check of the page split, #773): items without a
  printed date / items, on split vs unsplit pages (``date_null_rate_*``).

Versions (#826): the numbers depend on the extractor prompts and on what the
verifiers and the comparison buckets mean, so every scorecard carries
``versions`` (``VERSION_FIELDS``) and is compared only with a baseline of the
very same versions. Otherwise ``compare`` returns no delta and no regression
flag, only ``baseline_comparable: false`` and ``definition_changed``.
"""

from __future__ import annotations

import math
import re

# v2 (#826): the lab totals sum every exclusive bucket of ``bucket_facts``
# (date_mismatch, llm_no_value, llm_uncoded added); ``versions`` stored.
SCORECARD_VERSION = "scorecard-v2"
# what must be equal on both sides before two scorecards are compared
VERSION_FIELDS = (
    "scorecard_version", "extractor_version", "verifier_version",
    "clinical_extractor_version", "clinical_verifier_version",
)  # fmt: skip
# where a row written before ``versions`` existed kept the same facts
_LEGACY_EXTRACTORS = {
    "extractor_version": "lab", "verifier_version": "lab_verifier",
    "clinical_extractor_version": "clinical", "clinical_verifier_version": "clinical_verifier",
}  # fmt: skip
# Per-job model overrides of a dry run (scorecard model override): recorded
# only when a job overrode them (absent = the configured LOCAL_LLM_MODEL and
# the default reasoning effort), so earlier baselines stay comparable; a
# differing value (also absent vs set) is another definition.
# per-job overrides recorded in ``versions`` only when set (another definition);
# ``reasoning_marker`` since #1059; ``code_proposals`` (#814) while the lab
# model-proposed code step is on (env or override); ``sampling`` and
# ``answer_budget`` (the sampling arms) only when the job overrode them, so
# baselines recorded before stay comparable with a job that sets neither
OVERRIDE_FIELDS = ("model", "reasoning_effort", "reasoning_marker", "code_proposals",
                   "sampling", "answer_budget")  # fmt: skip
REASONING_TOKENS_MAX = 50
LAB_KIND = "lab"

_CODE = re.compile(r"[A-Za-z0-9_:.\-]{1,64}")
_PAGE_NUMBERS = ("seconds", "prompt_tokens", "completion_tokens", "reasoning_tokens", "items",
                 "date_null_items")  # fmt: skip
_PAGE_CODES = ("finish_reason", "error_kind", "answer_source", "profile")
# a page key: "<page>", or "<page>:<profile>" for its second request (#1104 v14)
_PAGE_KEY = re.compile(r"\d+(?::[a-z]+)?")
_LAB_COUNTS = (
    "rule_facts", "llm_facts", "agree", "agree_machine", "value_mismatch", "date_mismatch",
    "rule_only", "llm_only", "llm_no_value", "llm_uncoded", "parser_crosscheck",
)  # fmt: skip
# Added diagnostics, no bucket changes meaning (SCORECARD_VERSION unchanged):
# #1363 date_mismatch by the LLM fact's own date (sum = date_mismatch; equal
# to ``llm_extract.DATE_MISMATCH_KEYS``), #1364 value-shift counts of the
# value_mismatch pairs (``llm_extract.VALUE_SHIFT_KEYS``; present only on the
# in-memory cards of the shadow path, zero elsewhere).
_LAB_DATE_SPLIT = (
    "date_mismatch_no_date", "date_mismatch_document_date", "date_mismatch_report_role",
    "date_mismatch_unparsed", "date_mismatch_unverified_date", "date_mismatch_printed",
)  # fmt: skip
_LAB_VALUE_SHIFT = ("value_shift_suspects", "value_shift_none", "value_shift_ambiguous")
_LAB_DIAG_COUNTS = (*_LAB_DATE_SPLIT, *_LAB_VALUE_SHIFT)
# "<LLM code>-><rule code>" of a value-shift suspect
_SHIFT_PAIR = re.compile(r"[A-Za-z0-9_:.\-]{1,64}->[A-Za-z0-9_:.\-]{1,64}")
# higher is better / lower is better: a move the wrong way is a regression
_HIGHER_IS_BETTER = ("stability.pct_stop", "trust.pct_machine", "lab.pct_agree")
_LOWER_IS_BETTER = (
    "stability.timeouts", "stability.truncations", "stability.page_errors",
    "stability.pages_not_assessed", "stability.pct_reasoning_over_max",
)  # fmt: skip


def _code(value) -> str | None:
    """A short code (finish reason, error kind, reason, category) or None."""
    if isinstance(value, str) and _CODE.fullmatch(value):
        return value
    return None


def _num(value):
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _error_code(err) -> str | None:
    """``"no page text"`` → ``no_page_text``; an exception class stays as is."""
    if not err:
        return None
    return _code(str(err).replace(" ", "_")) or "error"


def _code_counts(d) -> dict[str, int]:
    """A {code: count} map; anything that is not a code and an int is dropped."""
    out: dict[str, int] = {}
    for k, v in (d or {}).items() if isinstance(d, dict) else ():
        if _code(k) and isinstance(v, int) and not isinstance(v, bool):
            out[k] = out.get(k, 0) + v
    return dict(sorted(out.items()))


def _rate_per_s(tokens, seconds) -> float | None:
    """Completion tokens per second of a call or a card; None without both
    numbers or with zero seconds (a mocked or instant call)."""
    tokens, seconds = _num(tokens), _num(seconds)
    if tokens is None or not seconds or seconds <= 0:
        return None
    return round(tokens / seconds, 2)


def _calls_of(diag: dict) -> list[dict]:
    """The model calls behind one page card (#1137): the card's numbers are
    SUMS over these. A split page (#773/#826) lists the truncated whole-page
    call (``first_call``, when there was one) and every chunk it called; an
    unsplit page is its own single call."""
    if diag.get("split") is not True:
        return [diag]
    first = diag.get("first_call")
    chunks = diag.get("chunks")
    calls = [first] if isinstance(first, dict) else []
    calls += [c for c in chunks if isinstance(c, dict)] if isinstance(chunks, list) else []
    return calls


def page_card(diag: dict) -> dict:
    """finish / error kind / seconds / tokens of one page — never its text.

    Per-call telemetry (#1137), counts only: ``calls`` (model calls behind
    the card), ``max_call_prompt_tokens`` (the largest single request; the
    card's ``prompt_tokens`` is a sum), ``completion_tokens_per_s`` of the
    card and of each call (``call_completion_tokens_per_s``, decode speed:
    prefill vs decode), and ``wasted_truncated_tokens`` (completion tokens of
    the whole-page call that ended ``finish=length`` before the split)."""
    diag = diag if isinstance(diag, dict) else {}
    out = {k: _num(diag.get(k)) for k in _PAGE_NUMBERS}
    out.update({k: _code(diag.get(k)) for k in _PAGE_CODES})
    out["split"] = diag.get("split") is True
    calls = _calls_of(diag)
    prompts = [p for p in (_num(c.get("prompt_tokens")) for c in calls) if p is not None]
    first = diag.get("first_call") if out["split"] else None
    wasted = 0
    if isinstance(first, dict) and first.get("finish_reason") == "length":
        wasted = int(_num(first.get("completion_tokens")) or 0)
    out.update(
        calls=len(calls),
        max_call_prompt_tokens=max(prompts) if prompts else None,
        completion_tokens_per_s=_rate_per_s(out["completion_tokens"], out["seconds"]),
        call_completion_tokens_per_s=[
            r for r in (_rate_per_s(c.get("completion_tokens"), c.get("seconds")) for c in calls)
            if r is not None
        ],
        wasted_truncated_tokens=wasted,
    )  # fmt: skip
    return out


def _pages(entry: dict) -> dict[str, dict]:
    diags = entry.get("page_diagnostics") or {}
    return {str(n): page_card(d) for n, d in diags.items() if _PAGE_KEY.fullmatch(str(n))}


def _base(entry: dict, kind: str) -> dict:
    return {
        "document_id": _num(entry.get("document_id")),
        "extractor": kind,
        "category": _code(entry.get("category")),
        "result": _code(entry.get("result")),
        "error": _error_code(entry.get("error")),
        "reason": _code(entry.get("reason")),  # e.g. raw_genotype_excluded (#815)
        "pages": _num(entry.get("pages")) or 0,
        "pages_not_assessed": len(entry.get("pages_not_assessed") or []),
        "page": _pages(entry),
        "seconds": _num(entry.get("seconds")),
    }


def clinical_card(entry: dict) -> dict:
    """A clinical (#726) document entry → counts per kind, reasons, pages."""
    card = _base(entry, "clinical")
    items: dict[str, dict[str, int]] = {}
    for kind, c in (entry.get("counts") or {}).items():
        if _code(kind) and isinstance(c, dict):
            items[kind] = {"machine": int(c.get("machine") or 0),
                           "unverified": int(c.get("unverified") or 0), "dropped": 0}  # fmt: skip
    drops = _code_counts(entry.get("dropped"))
    for key, n in drops.items():  # "<kind>:<why>"
        kind = key.split(":", 1)[0]
        items.setdefault(kind, {"machine": 0, "unverified": 0, "dropped": 0})["dropped"] += n
    card.update(items=items, unverified_reasons=_code_counts(entry.get("unverified_reasons")),
                dropped_reasons=drops, imaging=imaging_card(entry.get("imaging")))  # fmt: skip
    return card


_DIGEST = re.compile(r"[0-9a-f]{12}")


def imaging_card(summary) -> dict:
    """The imaging counts of one clinical document (#1104,
    ``llm_extract_clinical.imaging_summary``): integers, code counts and
    examination digests only."""
    s = summary if isinstance(summary, dict) else {}
    return {
        "lesions": int(_num(s.get("lesions")) or 0),
        "lesions_with_prior": int(_num(s.get("lesions_with_prior")) or 0),
        "lesions_dated_by": _code_counts(s.get("lesions_dated_by")),
        "contexts": _code_counts(s.get("contexts")),
        "examinations": sorted(
            {d for d in s.get("examinations") or [] if isinstance(d, str) and _DIGEST.fullmatch(d)}
        ),
    }


def _imaging_totals(cards: list[dict], drops: dict[str, int]) -> dict:
    """Lesion metrics of the clinical cards (#1104): lesions dated by their
    examination, previous sizes kept on the lesion (and how many items a
    model still listed as a lesion of their own, dropped), items per context,
    and the examinations the page set names: ``examination_mentions`` counts
    one per document, ``quotes_collapsible`` how many of them are repeats of
    an examination another document already names (they collapse to one)."""
    imgs = [c.get("imaging") or {} for c in cards if c.get("extractor") == "clinical"]
    dated: dict[str, int] = {}
    contexts: dict[str, int] = {}
    for i in imgs:
        for k, v in (i.get("lesions_dated_by") or {}).items():
            dated[k] = dated.get(k, 0) + v
        for k, v in (i.get("contexts") or {}).items():
            contexts[k] = contexts.get(k, 0) + v
    lesions = sum(i.get("lesions") or 0 for i in imgs)
    mentions = sum(len(i.get("examinations") or []) for i in imgs)
    distinct = len({d for i in imgs for d in i.get("examinations") or []})
    return {
        "lesions": lesions,
        "lesions_with_prior": sum(i.get("lesions_with_prior") or 0 for i in imgs),
        "previous_size_as_lesion_dropped": drops.get("lesions:previous_size_as_lesion", 0),
        "lesions_dated_by": dict(sorted(dated.items())),
        "pct_lesions_dated_by_examination": _pct(dated.get("examination", 0), lesions),
        "pct_lesions_dated_by_document": _pct(dated.get("document", 0), lesions),
        "contexts": dict(sorted(contexts.items())),
        "examinations": distinct,
        "examination_mentions": mentions,
        "quotes_collapsible": mentions - distinct,
    }


def shift_pairs(value) -> dict[str, int]:
    """``{"<code>-><code>": n}`` (#1364): only well-formed code pairs with a
    positive count, sorted. Never a value."""
    if not isinstance(value, dict):
        return {}
    out: dict[str, int] = {}
    for k, n in value.items():
        if isinstance(k, str) and _SHIFT_PAIR.fullmatch(k) and _num(n) and n > 0:
            out[k] = int(n)
    return dict(sorted(out.items()))


def value_shift_pairs(cards: list[dict]) -> dict[str, int]:
    """Sum of the lab cards' ``value_shift_pairs`` (#1364); in memory only."""
    out: dict[str, int] = {}
    for c in cards:
        for k, n in shift_pairs(c.get("value_shift_pairs")).items():
            out[k] = out.get(k, 0) + n
    return dict(sorted(out.items()))


def lab_card(entry: dict) -> dict:
    """A lab shadow (#714) document entry → counts, reasons, agreement, pages."""
    card = _base(entry, "lab")
    drops = _code_counts(entry.get("dropped"))
    card["items"] = {
        LAB_KIND: {
            "machine": int(_num(entry.get("llm_machine")) or 0),
            "unverified": int(_num(entry.get("llm_unverified")) or 0),
            "dropped": sum(drops.values()),
        }
    } if entry.get("result") == "compared" else {}  # fmt: skip
    card["unverified_reasons"] = _code_counts(entry.get("unverified_reasons"))
    card["dropped_reasons"] = drops
    card["lab"] = {k: int(_num(entry.get(k)) or 0) for k in (*_LAB_COUNTS, *_LAB_DIAG_COUNTS)}
    if "value_shift_pairs" in entry:  # #1364, in memory only: code pairs and counts
        card["value_shift_pairs"] = shift_pairs(entry.get("value_shift_pairs"))
    if "unmapped_labels" in entry:  # in memory only: ``persisted`` drops the cards
        card["unmapped_labels"] = review_labels(entry.get("unmapped_labels"))
        card["unmapped_labels_omitted"] = int(_num(entry.get("unmapped_labels_omitted")) or 0)
    for key in ("unverified_items_masked", "value_mismatch_masked"):  # in memory only
        if key in entry:
            card[key] = masked_items(entry.get(key))
            card[f"{key}_omitted"] = int(_num(entry.get(f"{key}_omitted")) or 0)
    if "unverified_items_masked_omitted_by_reason" in entry:  # reason codes and counts
        card["unverified_items_masked_omitted_by_reason"] = _code_counts(
            entry.get("unverified_items_masked_omitted_by_reason")
        )
    if isinstance(entry.get("code_proposals"), dict):  # #814: counts and codes only
        card["code_proposals"] = proposal_counts(entry["code_proposals"])
    if "code_proposal_list" in entry:  # in memory only, like unmapped_labels
        card["code_proposal_list"] = proposal_list(entry.get("code_proposal_list"))
        card["code_proposal_list_omitted"] = int(_num(entry.get("code_proposal_list_omitted")) or 0)
    return card


_MASKED_TEXT_FIELDS = ("evidence_masked", "rule_evidence_masked", "llm_evidence_masked",
                       "rule_unit", "llm_unit", "day_shape")  # fmt: skip
_UNMASKED_DIGIT = re.compile(r"[0-8]")


def masked_items(items) -> list[dict]:
    """The masked evidence diagnostics of a lab entry re-checked: dicts only,
    and an item whose masked text holds a digit other than the mask's ``9``
    (an unmasked value) is dropped. In memory only, like the label list."""
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        texts = [it.get(k) for k in _MASKED_TEXT_FIELDS if it.get(k) is not None]
        if any(not isinstance(t, str) or _UNMASKED_DIGIT.search(t) for t in texts):
            continue
        out.append(dict(it))
    return out


def proposal_counts(block: dict) -> dict:
    """The ``code_proposals`` counts of a lab entry (#814) re-checked: whole
    numbers, reason codes and the call's finish / error codes only."""
    out = {k: int(_num(block.get(k)) or 0) for k in ("facts", "labels", "labels_asked",
                                                     "accepted")}  # fmt: skip
    out["rejected"] = _code_counts(block.get("rejected"))
    call = block.get("call") if isinstance(block.get("call"), dict) else {}
    if call:
        out["call"] = {k: _code(call.get(k)) for k in ("finish_reason", "error_kind")}
        out["call"].update({k: _num(call.get(k)) for k in _PAGE_NUMBERS[:4]})
    if _code(block.get("skipped")):
        out["skipped"] = block["skipped"]
    return out


def proposal_list(items) -> list[dict]:
    """The #814 promotion list re-checked: a label of at most 60 characters
    whose digits are all masked, a code (or null), ``accepted`` or a reason
    code, a count and a short masked unit. Anything else is dropped."""
    out: list[dict] = []
    for it in items if isinstance(items, list) else ():
        if not isinstance(it, dict):
            continue
        masked = it.get("label_masked") is True
        code, result = it.get("proposed_code"), _code(it.get("result"))
        if not _review_text(it.get("label"), 60, masked=masked) or result is None:
            continue
        if code is not None and _code(code) is None:
            continue
        item = {"label": it["label"], "label_masked": masked, "proposed_code": code,
                "result": result, "count": int(_num(it.get("count")) or 0)}  # fmt: skip
        if _review_text(it.get("unit"), 20, masked=True):
            item["unit"] = it["unit"]
        out.append(item)
    return out


_REVIEW_REASONS = ("label_unmapped", "label_fuzzy")
_UNMASKED_DIGIT = re.compile(r"[0-8]")


def _review_text(value, limit: int, *, masked: bool) -> bool:
    """A non-empty string of at most ``limit`` characters whose only digits
    are masking nines (and those only when ``masked``)."""
    if not isinstance(value, str) or not value or len(value) > limit:
        return False
    if _UNMASKED_DIGIT.search(value):
        return False
    return masked or "9" not in value


def review_labels(items) -> list[dict]:
    """The label review list (#814) re-checked: a reason code, a label of at
    most 60 characters whose digits are all masked, a count, the fuzzy code
    and a short masked unit. Anything else is dropped."""
    out: list[dict] = []
    for it in items if isinstance(items, list) else ():
        if not isinstance(it, dict) or it.get("reason") not in _REVIEW_REASONS:
            continue
        masked = it.get("label_masked") is True
        if not _review_text(it.get("label"), 60, masked=masked):
            continue
        item = {"reason": it["reason"], "label": it["label"], "label_masked": masked,
                "count": int(_num(it.get("count")) or 0)}  # fmt: skip
        if _code(it.get("near_code")):
            item["near_code"] = it["near_code"]
        if _review_text(it.get("unit"), 20, masked=True):
            item["unit"] = it["unit"]
        out.append(item)
    return out


def percentile(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile (q in (0, 1]); None for no values."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    return vals[max(0, math.ceil(q * len(vals)) - 1)]


def _pct(part: int, whole: int) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def _dates(pages: list[dict]) -> dict:
    """Items without a date / items, split vs unsplit pages (#773). Pages not
    assessed carry no items, so they never dilute either rate."""
    out: dict = {}
    for name, flag in (("split", True), ("unsplit", False)):
        sel = [p for p in pages if bool(p.get("split")) is flag]
        items = sum(p.get("items") or 0 for p in sel)
        null = sum(p.get("date_null_items") or 0 for p in sel)
        out.update({f"pages_{name}": len(sel), f"items_{name}": items,
                    f"date_null_items_{name}": null,
                    f"date_null_rate_{name}": _rate(null, items)})  # fmt: skip
    return out


def _profile_totals(pages: list[dict]) -> dict[str, dict]:
    """Per request profile (#1104 v14: oncology, imaging, general): model
    calls, prompt-token headroom and speed. A page card without a profile
    (a lab card, an older report) is left out."""
    out: dict[str, dict] = {}
    for profile in sorted({p["profile"] for p in pages if p.get("profile")}):
        mine = [p for p in pages if p.get("profile") == profile]
        prompts = [p["prompt_tokens"] for p in mine if p.get("prompt_tokens") is not None]
        seconds = [p["seconds"] for p in mine if p.get("seconds") is not None]
        call_prompts = [
            p["max_call_prompt_tokens"] for p in mine if p.get("max_call_prompt_tokens") is not None
        ]
        out[profile] = {
            "calls": len(mine),  # page cards (requests) of this profile
            "model_calls": sum(p.get("calls") or 0 for p in mine),  # #1137
            "prompt_tokens_max": max(prompts) if prompts else None,
            "max_call_prompt_tokens_p95": percentile(call_prompts, 0.95),
            "wasted_truncated_tokens": sum(p.get("wasted_truncated_tokens") or 0 for p in mine),
            "seconds_p95": percentile(seconds, 0.95),
            "truncations": sum(
                1 for p in mine if p["finish_reason"] == "length" or p["error_kind"] == "truncated"
            ),
        }
    return out


def totals(cards: list[dict], *, requested: int = 0, missing: int = 0) -> dict:
    """Sums over the document cards — counts, percentages and codes only."""
    pages = [p for c in cards for p in (c.get("page") or {}).values()]
    n = len(pages)
    stop = sum(1 for p in pages if p["finish_reason"] == "stop")
    over = sum(1 for p in pages if (p["reasoning_tokens"] or 0) > REASONING_TOKENS_MAX)
    seconds = [p["seconds"] for p in pages if p["seconds"] is not None]
    tokens = [p["completion_tokens"] for p in pages if p["completion_tokens"] is not None]
    prompts = [p["prompt_tokens"] for p in pages if p.get("prompt_tokens") is not None]
    call_prompts = [
        p["max_call_prompt_tokens"] for p in pages if p.get("max_call_prompt_tokens") is not None
    ]
    call_rates = [r for p in pages for r in p.get("call_completion_tokens_per_s") or ()]
    card_rates = [
        p["completion_tokens_per_s"] for p in pages if p.get("completion_tokens_per_s") is not None
    ]
    by_kind: dict[str, dict[str, int]] = {}
    reasons: dict[str, int] = {}
    drops: dict[str, int] = {}
    for c in cards:
        for kind, k in (c.get("items") or {}).items():
            tot = by_kind.setdefault(kind, {"machine": 0, "unverified": 0, "dropped": 0})
            for key in tot:
                tot[key] += k.get(key, 0)
        for r, v in (c.get("unverified_reasons") or {}).items():
            reasons[r] = reasons.get(r, 0) + v
        for r, v in (c.get("dropped_reasons") or {}).items():
            drops[r] = drops.get(r, 0) + v
    machine = sum(k["machine"] for k in by_kind.values())
    unverified = sum(k["unverified"] for k in by_kind.values())
    labs = [
        c["lab"] for c in cards if c.get("extractor") == "lab" and c.get("result") == "compared"
    ]
    lab = {k: sum(x.get(k, 0) for x in labs) for k in (*_LAB_COUNTS, *_LAB_DIAG_COUNTS)}
    lab["documents"] = len(labs)
    lab["comparable"] = lab["agree"] + lab["value_mismatch"]
    lab["pct_agree"] = _pct(lab["agree"], lab["comparable"])
    results: dict[str, int] = {}
    for c in cards:
        key = c.get("result") or "unknown"
        results[key] = results.get(key, 0) + 1
    return {
        "documents": {
            "requested": requested,
            "missing": missing,
            "processed": len(cards),
            "results": dict(sorted(results.items())),
        },  # fmt: skip
        "stability": {
            "pages": n,
            "finish_stop": stop,
            "pct_stop": _pct(stop, n),
            "timeouts": sum(1 for p in pages if p["error_kind"] == "timeout"),
            "truncations": sum(
                1 for p in pages if p["finish_reason"] == "length" or p["error_kind"] == "truncated"
            ),
            "page_errors": sum(1 for p in pages if p["error_kind"] is not None),
            "pages_not_assessed": sum(c.get("pages_not_assessed") or 0 for c in cards),
            "pages_reasoning_over_max": over,
            "pct_reasoning_over_max": _pct(over, n),
            "reasoning_tokens_max": REASONING_TOKENS_MAX,
            "answers_from_reasoning": sum(1 for p in pages if p["answer_source"] == "reasoning"),
        },
        "speed": {
            "seconds_p50": percentile(seconds, 0.5),
            "seconds_p95": percentile(seconds, 0.95),
            "seconds_total": round(sum(seconds), 1),
            "completion_tokens_p50": percentile(tokens, 0.5),
            "completion_tokens_p95": percentile(tokens, 0.95),
            # headroom against the context window (a longer prompt, a dense page)
            "prompt_tokens_p95": percentile(prompts, 0.95),
            "prompt_tokens_max": max(prompts) if prompts else None,
            # per-call telemetry (#1137): a page card's tokens and seconds are
            # sums over its calls; these say how many calls and how big each was
            "calls": sum(p.get("calls") or 0 for p in pages),
            "max_call_prompt_tokens_p95": percentile(call_prompts, 0.95),
            "max_call_prompt_tokens_max": max(call_prompts) if call_prompts else None,
            "completion_tokens_per_s_p50": percentile(call_rates, 0.5),
            "completion_tokens_per_s_p95": percentile(call_rates, 0.95),
            "card_completion_tokens_per_s_p50": percentile(card_rates, 0.5),
            "card_completion_tokens_per_s_p95": percentile(card_rates, 0.95),
            "wasted_truncated_tokens": sum(p.get("wasted_truncated_tokens") or 0 for p in pages),
        },
        "profiles": _profile_totals(pages),
        "trust": {
            "items": machine + unverified,
            "machine": machine,
            "unverified": unverified,
            "dropped": sum(k["dropped"] for k in by_kind.values()),
            "pct_machine": _pct(machine, machine + unverified),
            "by_kind": dict(sorted(by_kind.items())),
            "unverified_reasons": dict(sorted(reasons.items())),
            "dropped_reasons": dict(sorted(drops.items())),
        },
        "lab": lab,
        "dates": _dates(pages),
        "imaging": _imaging_totals(cards, drops),
    }


def flatten(tot: dict, prefix: str = "") -> dict[str, float | None]:
    """``{"stability": {"pct_stop": 100}}`` → ``{"stability.pct_stop": 100}``."""
    out: dict[str, float | None] = {}
    for k, v in (tot or {}).items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, f"{key}."))
        elif v is None or _num(v) is not None:
            out[key] = v
    return out


def delta(previous: dict | None, current: dict) -> dict | None:
    """Metric by metric: previous, current and change (None when either side
    has no value). ``regressions`` lists the metrics that moved the wrong way
    (stability, % machine, lab agreement): the #773 ship rule."""
    if not previous:
        return None
    prev, cur = flatten(previous), flatten(current)
    metrics = {}
    for key in sorted(set(prev) | set(cur)):
        a, b = prev.get(key), cur.get(key)
        if key.startswith(("trust.unverified_reasons.", "trust.dropped_reasons.")):
            a, b = a or 0, b or 0  # a reason absent on one side counts 0
        change = round(b - a, 3) if a is not None and b is not None else None
        metrics[key] = {"previous": a, "current": b, "change": change}
    regressions = [
        k for k in _HIGHER_IS_BETTER if (metrics.get(k) or {}).get("change") not in (None, 0)
        and metrics[k]["change"] < 0
    ] + [
        k for k in _LOWER_IS_BETTER if (metrics.get(k) or {}).get("change") not in (None, 0)
        and metrics[k]["change"] > 0
    ]  # fmt: skip
    return {"metrics": metrics, "regressions": regressions}


def _version(value) -> str | int | None:
    """A version as stored: a short code or a whole number, else None."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return _code(value)


def versions(
    *, extractor, verifier, clinical_extractor, clinical_verifier, model=None,
    reasoning_effort=None, reasoning_marker=None, code_proposals=None, sampling=None,
    answer_budget=None,
) -> dict[str, str | int | None]:  # fmt: skip
    """The versions a scorecard's numbers were produced under: this module's,
    the lab extractor + generic verifier (``extractor_version``,
    ``verifier_version``) and the clinical pair; plus ``model`` /
    ``reasoning_effort`` / ``reasoning_marker`` (#1059) only when the job
    overrode them, and ``code_proposals`` (#814) only while that step is on;
    ``sampling`` / ``answer_budget`` likewise only when overridden (strings)."""
    out = {
        "scorecard_version": SCORECARD_VERSION,
        "extractor_version": _version(extractor),
        "verifier_version": _version(verifier),
        "clinical_extractor_version": _version(clinical_extractor),
        "clinical_verifier_version": _version(clinical_verifier),
    }
    for key, value in (("model", model), ("reasoning_effort", reasoning_effort),
                       ("reasoning_marker", reasoning_marker),
                       ("code_proposals", code_proposals), ("sampling", sampling),
                       ("answer_budget", answer_budget)):  # fmt: skip
        if value is not None:
            out[key] = str(value)[:200]
    return out


def versions_of(report: dict | None) -> dict[str, str | int | None]:
    """The versions of a stored scorecard report. A row written before
    ``versions`` existed is read from its ``scorecard`` / ``extractors``
    keys; what it never recorded is None (and so never equal to a version)."""
    report = report if isinstance(report, dict) else {}
    stored = report.get("versions")
    if isinstance(stored, dict):
        out = {k: _version(stored.get(k)) for k in VERSION_FIELDS}
        out.update({k: str(stored[k])[:200] for k in OVERRIDE_FIELDS
                    if isinstance(stored.get(k), str)})  # fmt: skip
        return out
    legacy = report.get("extractors")
    legacy = legacy if isinstance(legacy, dict) else {}
    out = {k: _version(legacy.get(src)) for k, src in _LEGACY_EXTRACTORS.items()}
    return {"scorecard_version": _version(report.get("scorecard")), **out}


def definition_changed(baseline: dict, current: dict) -> dict[str, list]:
    """``{field: [baseline, current]}`` for every version that differs. A
    version missing on either side differs: an unknown definition is never
    assumed to be the current one."""
    out = {}
    for k in VERSION_FIELDS:
        old, new = baseline.get(k), current.get(k)
        if old is None or new is None or old != new:
            out[k] = [old, new]
    for k in OVERRIDE_FIELDS:  # absent on both sides = the configured default
        if baseline.get(k) != current.get(k):
            out[k] = [baseline.get(k), current.get(k)]
    return out


def compare(baseline_report: dict | None, current_versions: dict, current_totals: dict) -> dict:
    """The comparison block of a scorecard report.

    No baseline: ``baseline_comparable`` and ``delta`` are None. A baseline
    of other (or unrecorded) versions: ``baseline_comparable`` False,
    ``definition_changed`` names them, and there is NO delta and NO
    regression list — numbers under two definitions are not a trend (#826:
    verifier 1 vs 2, the exclusive buckets). Only equal versions give the
    metric-by-metric ``delta`` with its ``regressions``."""
    if not baseline_report:
        return {"baseline_comparable": None, "definition_changed": {}, "delta": None}
    changed = definition_changed(versions_of(baseline_report), current_versions)
    if changed:
        return {"baseline_comparable": False, "definition_changed": changed, "delta": None}
    return {
        "baseline_comparable": True,
        "definition_changed": {},
        "delta": delta(baseline_report.get("totals"), current_totals),
    }


def persisted(report: dict) -> dict:
    """What goes into ``curated_runs.report_json``: label, settings, versions
    and the aggregated totals. No per-document card, no value, no text."""
    keys = ("scorecard", "label", "settings", "extractors", "versions", "totals", "dry_run")
    return {k: report[k] for k in keys if k in report}
