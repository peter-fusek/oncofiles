"""Model-proposed codes for lab labels the vocabulary does not map (#814, #1137).

A lab item whose printed label matches no ``fact_codes`` alias is
``label_unmapped`` (or ``label_fuzzy`` with a one-typo ``near_code``): today it
stays uncoded until a maintainer adds an alias. Maintainer direction
2026-12-04: let the local model propose instead of waiting for hand-written
rules, under the design rule "the model proposes, a generic deterministic
check decides trust".

* ONE extra local model call per document (never per page), only for the
  distinct ``(label, unit)`` pairs of its ``label_unmapped`` / ``label_fuzzy``
  facts. The model gets the printed label and unit (never a value, a date or
  evidence) and, per label, a compact candidate list from the LAB side of the
  vocabulary: code, sk/en names, canonical unit, plausible range. Candidates
  are narrowed generically: the printed unit must convert to the code's
  canonical unit (``fact_codes.unit_conversions``) or both are unitless, then
  ranked by word overlap of the label with the code's names and aliases.
* The model picks one code or "none" per label (strict JSON, thinking off with
  the per-call reasoning marker, the shared ``llm_extract_call`` path, caller
  code ``extract_lab_code`` on the ``extract_lab`` task / lane).
* ``check`` accepts a proposal only when the code exists on the lab side, was
  one of that label's candidates, the printed unit converts to its canonical
  unit (or both are unitless), and the converted value lies inside
  ``plausible_low`` / ``plausible_high`` when those are set. Anything else is
  rejected with a reason code (``REJECT_REASONS``).
* An accepted fact is coded but ALWAYS ``unverified`` with
  ``code_proposed_by_model`` and metadata ``{proposed_code, proposal_source:
  "model"}``. It is never machine; no alias is ever written: the report's
  review list ``(label masked, proposed code, accepted | reason)`` is for a
  maintainer to promote real aliases (data), in-memory only.

Off by default (``LLM_LAB_CODE_PROPOSALS``, only the exact value ``true``);
a dry run may override it per job. With the step off nothing here runs and
every extraction request and verdict is byte for byte what it was.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import replace

from oncofiles.curated import llm
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated.facts_rules import Vocabulary, _unit_key, norm_label, plausible_range

PROPOSAL_REASON = "code_proposed_by_model"
PROPOSAL_SOURCE = "model"
CALLER = "extract_lab_code"
TRIGGER_REASONS = ("label_unmapped", "label_fuzzy")
# outcomes of one proposal for one fact
ACCEPTED = "accepted"
REJECT_REASONS = (
    "model_none",  # the model picked no candidate
    "no_answer",  # the model's answer had no entry for this label
    "no_candidates",  # no code of a compatible unit: nothing was asked
    "over_limit",  # past MAX_LABELS: nothing was asked
    "code_unknown",  # not a lab code of the vocabulary
    "not_a_candidate",  # a real code, but not one offered for this label
    "unit_unconvertible",  # the printed unit does not convert to the code's unit
    "implausible",  # the converted value is outside the code's plausible range
    "call_failed",  # the model call failed: nothing changed
)
MAX_LABELS = 25  # distinct (label, unit) pairs asked per document
MAX_CANDIDATES = 12  # codes offered per label
REVIEW_CHARS = 60
REVIEW_UNIT_CHARS = 20
REVIEW_TOP = 50

_WORD = re.compile(r"[^\W_]+")
_DIGIT = re.compile(r"\d")
_STEM = 4  # a shared prefix of this length counts as the same word (declension)


def enabled(override: str | None = None) -> bool:
    """Is the step on? A per-job ``"on"`` / ``"off"`` (dry runs only) over
    ``LLM_LAB_CODE_PROPOSALS`` (only the exact value ``true`` is on)."""
    from oncofiles import config

    if override is not None:
        return override == "on"
    return bool(config.LLM_LAB_CODE_PROPOSALS)


def _fold(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)
    ).lower()


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(_fold(text)) if len(w) >= 2}


def _row_words(row: dict) -> set[str]:
    texts = [row.get("code") or "", row.get("name_sk") or "", row.get("name_en") or "",
             *(row.get("aliases") or [])]  # fmt: skip
    out: set[str] = set()
    for t in texts:
        out |= _words(norm_label(str(t))) | _words(str(t).replace("_", " "))
    return out


def _overlap(label_words: set[str], row_words: set[str]) -> int:
    """Label words found among the row's words, exactly or by a shared
    ``_STEM``-letter prefix (Slovak declension: "kreatinínu" ~ "kreatinín")."""
    hits = 0
    for w in label_words:
        if w in row_words or (
            len(w) >= _STEM and any(len(r) >= _STEM and r[:_STEM] == w[:_STEM] for r in row_words)
        ):
            hits += 1
    return hits


def unit_factor(row: dict, unit: str | None) -> float | None:
    """The factor from the printed ``unit`` to the row's canonical unit: 1.0
    when they are the same (or both unitless), the ``unit_conversions`` factor
    when listed, else None (not convertible). A printed unit never converts to
    a unitless code, nor a missing unit to a code with a unit."""
    uk, ck = _unit_key(unit), _unit_key(row.get("unit_canonical"))
    if uk == ck:
        return 1.0
    if not uk or not ck:
        return None
    conv = {_unit_key(k): f for k, f in (row.get("unit_conversions") or {}).items()}
    try:
        return float(conv[uk]) if uk in conv else None
    except (TypeError, ValueError):
        return None


def candidates(vocab: Vocabulary, label: str, unit: str | None,
               limit: int = MAX_CANDIDATES) -> list[dict]:  # fmt: skip
    """The lab codes offered for one printed label: every code of the lab
    side whose canonical unit the printed unit converts to (or both
    unitless), ranked by word overlap with the label, then by code. Generic:
    vocabulary data only, no layout and no per-test rule."""
    words = _words(norm_label(label)) | _words(label)
    ranked = []
    for code, row in vocab.by_code.items():  # never the biomarker / gene side
        if unit_factor(row, unit) is None:
            continue
        ranked.append((-_overlap(words, _row_words(row)), code, row))
    ranked.sort(key=lambda t: (t[0], t[1]))
    return [row for _, _, row in ranked[:limit]]


def _candidate_json(row: dict) -> dict:
    out = {"code": row["code"], "name_sk": row.get("name_sk") or None,
           "name_en": row.get("name_en") or None,
           "unit": row.get("unit_canonical") or None}  # fmt: skip
    if (bounds := plausible_range(row)) is not None:
        lo, hi = bounds
        out["plausible"] = [None if lo == float("-inf") else lo,
                            None if hi == float("inf") else hi]  # fmt: skip
    return out


_RULES = """You map printed laboratory test names to codes of a fixed list.

You get labels, each with an "id", the test name as printed ("label"), the unit printed \
next to its value ("unit", or null) and its "candidates": codes with their Slovak and \
English names, canonical unit and plausible range.

Answer with ONLY a JSON object {"proposals": [{"id": 1, "code": "..."}]}, one entry per \
label id:
- "code" is exactly one code from THAT label's candidates, or "none".
- Pick a code only when it is the same test: the same analyte, specimen and kind of \
result (an absolute count is not a percentage, serum is not urine).
- When unsure, or when no candidate is the same test, answer "none". Never invent a code.

Example (invented codes):
{"labels": [{"id": 1, "label": "S-Faktor Alfa", "unit": "mmol/l", "candidates": \
[{"code": "FAKTOR_A", "name_sk": "Faktor alfa", "name_en": "Factor alpha", \
"unit": "mmol/l"}, {"code": "FAKTOR_B", "name_sk": "Faktor beta", "name_en": \
"Factor beta", "unit": "mmol/l"}]}, {"id": 2, "label": "Q-Index Z", "unit": null, \
"candidates": [{"code": "INDEX_Y", "name_sk": "Index Y", "name_en": "Index Y", \
"unit": null}]}]}
Answer:
{"proposals": [{"id": 1, "code": "FAKTOR_A"}, {"id": 2, "code": "none"}]}
"""
SYSTEM_PROMPT = _RULES


def _decoded(text: str) -> list:
    body = llm.strip_think(text or "")
    blobs = [m.group(1) for m in re.finditer(r"```(?:json)?\s*(.*?)```", body, re.S)] + [body]
    decoder = json.JSONDecoder()
    out = []
    for blob in blobs:
        i = 0
        while i < len(blob):
            if blob[i] != "{":
                i += 1
                continue
            try:
                obj, i = decoder.raw_decode(blob, i)
            except ValueError:
                i += 1
                continue
            out.append(obj)
    return out


def _valid(obj) -> bool:
    if not isinstance(obj, dict) or set(obj) != {"proposals"}:
        return False
    items = obj["proposals"]
    return isinstance(items, list) and all(
        isinstance(it, dict) and set(it) == {"id", "code"}
        and isinstance(it["id"], int) and not isinstance(it["id"], bool)
        and isinstance(it["code"], str)
        for it in items
    )  # fmt: skip


def parse_answer(text: str) -> dict[int, str | None]:
    """``{label id: code or None}`` from the model's content channel: the
    first decodable object holding a ``proposals`` list; malformed entries
    are skipped. Raises ``AnswerError`` like the extractor's parser."""
    if not llm.strip_think(text or "").strip():
        raise xcall.AnswerError("empty", "local LLM answer is empty")
    for obj in _decoded(text):
        if isinstance(obj, dict) and isinstance(obj.get("proposals"), list):
            return _proposals(obj["proposals"])
    raise xcall.AnswerError("schema_shape", "local LLM answer has no proposals list")


def parse_reasoning(text: str) -> dict[int, str | None]:
    """The reasoning channel is accepted only as exactly one object that is
    valid as a whole (the extractor's strict rule, #714)."""
    found = _decoded(text)
    if len(found) != 1 or not _valid(found[0]):
        raise xcall.AnswerError("reasoning_ambiguous", "reasoning channel: no single valid object")
    return _proposals(found[0]["proposals"])


def _proposals(items: list) -> dict[int, str | None]:
    out: dict[int, str | None] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        pid, code = it.get("id"), it.get("code")
        if isinstance(pid, bool) or not isinstance(pid, int) or not isinstance(code, str):
            continue
        code = code.strip()
        out.setdefault(pid, None if not code or code.lower() == "none" else code)
    return out


def _key(fact: dict) -> tuple[str, str]:
    return (re.sub(r"\s+", " ", str(fact.get("label") or "")).strip(),
            re.sub(r"\s+", " ", str(fact.get("unit") or "")).strip())  # fmt: skip


def _needs_proposal(fact: dict) -> bool:
    reasons = (fact.get("metadata") or {}).get("unverified_reasons") or ()
    return any(r in reasons for r in TRIGGER_REASONS) and bool(_key(fact)[0])


def check(
    vocab: Vocabulary, code: str | None, offered: set[str], fact: dict
) -> tuple[str, float | None]:  # noqa: E501
    """(``accepted`` | reject reason, canonical value) of one proposal for one
    fact: the code exists on the lab side and was offered, the printed unit
    converts to its canonical unit (or both are unitless), and a numeric value
    converted to it is inside the plausible range when one is set."""
    if code is None:
        return "model_none", None
    row = vocab.by_code.get(code)
    if row is None:
        return "code_unknown", None
    if code not in offered:
        return "not_a_candidate", None
    factor = unit_factor(row, fact.get("unit"))
    if factor is None:
        return "unit_unconvertible", None
    value = fact.get("value_num")
    if value is None:
        return ACCEPTED, None
    canonical = round(float(value) * factor, 6) if factor != 1.0 else float(value)
    bounds = plausible_range(row)
    if bounds is not None and not bounds[0] <= canonical <= bounds[1]:
        return "implausible", None
    return ACCEPTED, canonical


def apply(fact: dict, row: dict, canonical: float | None) -> None:
    """Code an accepted fact in place: always ``unverified`` with
    ``code_proposed_by_model``; the vocabulary reasons of the old lookup
    (``verifier.VOCAB_REASONS``) are replaced, every other reason stays."""
    from oncofiles.curated.verifier import VOCAB_REASONS

    meta = fact.setdefault("metadata", {})
    reasons = [r for r in (meta.get("unverified_reasons") or []) if r not in VOCAB_REASONS]
    meta["unverified_reasons"] = [*reasons, PROPOSAL_REASON]
    meta["proposed_code"] = row["code"]
    meta["proposal_source"] = PROPOSAL_SOURCE
    fact["code"] = row["code"]
    fact["category"] = row.get("category") or fact.get("category") or "lab"
    fact["value_canonical"] = canonical
    fact["unit_canonical"] = row.get("unit_canonical") if canonical is not None else None
    fact["verification"] = "unverified"


def _masked(text: str, limit: int) -> tuple[str, bool] | None:
    if not text or len(text) > limit:
        return None
    masked = _DIGIT.sub("9", text)
    return masked, masked != text


def review_list(outcomes: list[tuple[str, str, str | None, str]]) -> tuple[list[dict], int]:
    """(list, omitted) of ``(label, unit, proposed code, result)`` outcomes,
    one entry per distinct tuple with its count: the label and unit
    whitespace-normalised with every digit masked as ``9`` (``label_masked``),
    at most ``REVIEW_CHARS`` / ``REVIEW_UNIT_CHARS`` characters (a longer label
    is omitted, a longer unit dropped), the ``REVIEW_TOP`` most frequent.
    Never a value, a date or evidence. In-memory report only."""
    seen: Counter = Counter()
    omitted = 0
    for label, unit, code, result in outcomes:
        lab = _masked(label, REVIEW_CHARS)
        if lab is None:
            omitted += 1
            continue
        u = _masked(unit, REVIEW_UNIT_CHARS)
        seen[(lab[0], lab[1], u[0] if u else "", code or "", result)] += 1
    ranked = sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))
    omitted += sum(n for _, n in ranked[REVIEW_TOP:])
    out = []
    for (label, masked, unit, code, result), n in ranked[:REVIEW_TOP]:
        item: dict = {"label": label, "label_masked": masked, "proposed_code": code or None,
                      "result": result, "count": n}  # fmt: skip
        if unit:
            item["unit"] = unit
        out.append(item)
    return out, omitted


def propose(
    facts: list[dict],
    *,
    vocab: Vocabulary,
    cfg: xcall.CallSettings,
    chat: Callable[..., str] | None = None,
) -> dict:
    """Blocking. Ask the model once for the document's unmapped labels and
    code the facts whose proposal passes ``check`` (in place). Returns the
    report block: counts, the call's diagnostics (codes and numbers only) and
    the review ``list`` (in-memory only; the caller decides where it goes)."""
    from oncofiles import cloud_guard, config

    if not cloud_guard.local_only_job():
        raise cloud_guard.CloudForbiddenError("code proposals must run inside local_only()")
    todo = [f for f in facts if _needs_proposal(f)]
    report: dict = {"enabled": True, "facts": len(todo), "labels": 0, "labels_asked": 0,
                    "accepted": 0, "rejected": {}, "call": None, "list": [],
                    "list_omitted": 0}  # fmt: skip
    if not todo:
        return report
    keys = list(dict.fromkeys(_key(f) for f in todo))
    report["labels"] = len(keys)
    offered: dict[tuple[str, str], list[dict]] = {}
    for key in keys[:MAX_LABELS]:
        offered[key] = candidates(vocab, key[0], key[1] or None)
    asked = [k for k in keys[:MAX_LABELS] if offered[k]]
    report["labels_asked"] = len(asked)
    answers: dict[tuple[str, str], str | None] = {}
    unanswered: set[tuple[str, str]] = set()
    call_failed = False
    if asked:
        ids = {n: k for n, k in enumerate(asked, 1)}
        user = json.dumps({"labels": [
            {"id": n, "label": k[0], "unit": k[1] or None,
             "candidates": [_candidate_json(r) for r in offered[k]]}
            for n, k in ids.items()
        ]}, ensure_ascii=False)  # fmt: skip
        # thinking off with the reasoning marker, the bounded answer budget
        pcfg = replace(cfg, thinking=False, reasoning_marker=True,
                       max_tokens=int(config.LLM_EXTRACT_ANSWER_BUDGET))  # fmt: skip
        res = xcall.PageResult(page_number=0)
        parsed = xcall.call_and_parse(
            res, system=SYSTEM_PROMPT, user=user, response_format=None,
            parse_content=parse_answer, parse_reasoning=parse_reasoning, cfg=pcfg, chat=chat,
            label="llm code proposal", caller=CALLER,
        )  # fmt: skip
        report["call"] = {k: v for k, v in res.diagnostics().items()
                          if k not in ("split", "items", "date_null_items")}  # fmt: skip
        if parsed is None:
            call_failed = True
        else:
            answers = {k: parsed[n] for n, k in ids.items() if n in parsed}
            unanswered = {k for n, k in ids.items() if n not in parsed}
    rejected: Counter = Counter()
    outcomes: list[tuple[str, str, str | None, str]] = []
    for f in todo:
        key = _key(f)
        code: str | None = None
        if key not in offered:
            result = "over_limit"
        elif not offered[key]:
            result = "no_candidates"
        elif call_failed:
            result = "call_failed"
        elif key in unanswered:
            result = "no_answer"
        else:
            code = answers.get(key)
            result, canonical = check(vocab, code, {r["code"] for r in offered[key]}, f)
            if result == ACCEPTED:
                apply(f, vocab.by_code[code], canonical)
        if result == ACCEPTED:
            report["accepted"] += 1
        else:
            rejected[result] += 1
        outcomes.append((key[0], key[1], code, result))
    report["rejected"] = dict(sorted(rejected.items()))
    report["list"], report["list_omitted"] = review_list(outcomes)
    return report


def counts(report: dict | None) -> dict | None:
    """The report block without the review list: counts and codes only, safe
    for a persisted job report."""
    if not report:
        return None
    return {k: v for k, v in report.items() if k not in ("list", "list_omitted")}
