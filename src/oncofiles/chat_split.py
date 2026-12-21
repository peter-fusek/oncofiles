"""Readings said as several numbers ("krvný tlak 128/82"), learned, never hardcoded (#1582).

A person says a blood pressure as ONE name and two numbers. The vocabulary has
only the component codes (``BP_SYS`` / ``BP_DIA``), so the deterministic tidy
(``chat_tidy``) ends ``name_unrecognised`` or ``several_values``. Maintainer
decision (2026-12-21): no composite mapping is written by hand. Instead:

1. **Trusted learned row** (``fact_code_composites``, keyed by the folded name
   as said; source ``user``, or a person confirmed a fact from it):
   ``chat_tidy`` splits deterministically, no model call. A split that passes
   the validation again counts one ``uses``. An UNCONFIRMED model row was
   learned during some other save (possibly another record's) and is never
   trusted alone: the model is asked again, and the newest validated proposal
   replaces it (a trusted row is never overwritten).
2. Else, only with the runtime switch ``HEALTH_FACTS_LLM_SPLIT`` (exact
   ``true``, default off): ONE call to the LOCAL model (``curated.llm.chat``,
   caller ``health_facts_split`` on the lab extractor's task, the interactive
   lane, thinking off with the reasoning marker, a short budget and timeout,
   strict JSON). It gets only the name as said, the value string, the unit as
   said and a candidate list of lab / vital codes (code, names, canonical unit,
   plausible range); it answers the ordered component codes.
3. **Deterministic validation** decides trust: every code was offered and is
   known, one code per number, order kept, and every part passes the normal
   tidy (unit rules, plausible range, every number in the person's words).
   Then the parts are kept with ``code_status: proposed`` + flag
   ``split_by_model`` and (on save only) the row is learned (source ``llm``,
   confirmations 0) only when the name is vocabulary itself (``learnable``:
   short, letters only, every word in the components' names or aliases);
   otherwise the split serves this save only (flag ``not_learned``). Each
   part is stored with ``split_of`` = the reading's id, so retracting that id
   retracts exactly its parts.
   Anything else keeps today's refusal; never a guess.

``confirmations`` counts facts from a learned split a person confirmed.
TODO(#1582): not wired to the review path yet, so it is never incremented.

The person's value goes only to the local model (the #925 host check of
``llm.chat`` applies). Logs carry codes and counts only, never a name, a
value or the person's words. No DB call here: the caller loads and writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re

from oncofiles.chat_tidy import Composite, composite_from_codes, name_key
from oncofiles.curated.facts_rules import Vocabulary, plausible_range
from oncofiles.curated.llm_code_proposals import _overlap, _row_words, _words, unit_factor

logger = logging.getLogger(__name__)

# vocab domain ``composite_source``: who proposed a learned composite
SOURCES: tuple[str, ...] = ("llm", "user")
SOURCE_LLM = "llm"
CALLER = "health_facts_split"
SWITCH_ENV = "HEALTH_FACTS_LLM_SPLIT"
LEARN_MAX_WORDS = 4  # a learnable name: at most this many words
LEARN_MAX_CHARS = 40
LEARN_PREFIX_MIN = 4  # a name word may match a vocabulary word by a prefix this long
MAX_CALLS_PER_REQUEST = 3  # distinct names asked of the model in one tool call
MAX_CANDIDATES = 12
ANSWER_TOKENS = 300
TIMEOUT_S = 45.0
SLOT_TIMEOUT_S = 20.0

SYSTEM_PROMPT = """You split one health reading a person said into its parts.
The person said ONE name and several numbers joined by a separator. Choose, for
each number in the order said, the one code from the candidate list it is.
Use only codes from the list. If you are not sure, or no candidate fits every
number, answer an empty list.
Answer with JSON only: {"components": [{"code": "<code>"}, ...]}"""


def enabled() -> bool:
    """The model step is on only with ``HEALTH_FACTS_LLM_SPLIT`` = ``true``
    (read at call time, runtime env)."""
    return os.environ.get(SWITCH_ENV, "") == "true"


def candidates(vocab: Vocabulary, name: str, unit: str | None,
               limit: int = MAX_CANDIDATES) -> list[dict]:  # fmt: skip
    """Lab / vital codes offered for the name: with a said unit only codes it
    converts to (``llm_code_proposals.unit_factor``); without one every code
    of the lab side. Ranked by word overlap with the name, codes without any
    overlap dropped. Vocabulary data only, no per-test rule."""
    words = _words(name)
    ranked = []
    for code, row in vocab.by_code.items():  # never the biomarker / gene side
        if unit and unit_factor(row, unit) is None:
            continue
        score = _overlap(words, _row_words(row))
        if score > 0:
            ranked.append((-score, code, row))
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


def user_message(name: str, value: str, unit: str | None, cands: list[dict]) -> str:
    return json.dumps(
        {"name_as_said": name, "value_as_said": value, "unit_as_said": unit or None,
         "candidates": [_candidate_json(r) for r in cands]},
        ensure_ascii=False,
    )  # fmt: skip


def ask_model(name: str, value: str, unit: str | None, cands: list[dict]) -> str:
    """The one local-model call (blocking; run in a worker thread, no DB)."""
    from oncofiles.curated import llm

    return llm.chat(
        SYSTEM_PROMPT,
        user_message(name, value, unit, cands),
        max_tokens=ANSWER_TOKENS,
        timeout=TIMEOUT_S,
        thinking=False,
        reasoning_marker=True,
        lane="interactive",
        slot_timeout=SLOT_TIMEOUT_S,
        caller=CALLER,
    )


def parse_answer(text: str) -> list[str] | None:
    """The ordered codes of the answer, or None when it is not the strict
    shape (one JSON object with a ``components`` list of ``{"code": str}``)."""
    from oncofiles.curated import llm

    try:
        obj = llm.parse_json_object(text)
    except Exception:  # noqa: BLE001 - a bad answer is no proposal
        return None
    comps = obj.get("components")
    if not isinstance(comps, list) or not comps:
        return None
    codes = []
    for c in comps:
        if not isinstance(c, dict) or not isinstance(c.get("code"), str):
            return None
        codes.append(c["code"].strip())
    return codes


def model_alias() -> str | None:
    try:
        from oncofiles.curated import llm

        return llm.model_for(CALLER)
    except Exception:  # noqa: BLE001 - the alias is provenance only
        return None


async def propose(
    name: str, value: str, unit: str | None, separator: str, count: int, vocab: Vocabulary
) -> Composite | None:
    """The model's composite for this reading, checked against the offer
    (every code offered and known, one per number), or None. Never raises."""
    cands = candidates(vocab, name, unit)
    if len(cands) < 2:
        logger.info("health_facts_split: no_candidates")
        return None
    try:
        text = await asyncio.to_thread(ask_model, name, value, unit, cands)
    except Exception as exc:  # noqa: BLE001 - model down = today's refusal
        logger.info("health_facts_split: model_error type=%s", type(exc).__name__)
        return None
    codes = parse_answer(text)
    offered = {r["code"] for r in cands}
    if codes is None:
        logger.info("health_facts_split: answer_invalid")
        return None
    if len(codes) != count or len(set(codes)) != len(codes) or not set(codes) <= offered:
        logger.info("health_facts_split: proposal_refused codes=%d numbers=%d", len(codes), count)
        return None
    return composite_from_codes(name, codes, separator, vocab)


_LETTERS_AND_SPACES = re.compile(r"[^\W\d_]+(?: [^\W\d_]+)*")


def learnable(c: Composite) -> bool:
    """May ``c`` be stored in the SHARED table (security review of #1582)?
    The name key is the person's free text, and the table is not patient
    data, so only a name that is vocabulary itself is kept: at most
    ``LEARN_MAX_WORDS`` words of letters (no digits), at most
    ``LEARN_MAX_CHARS`` characters, and every word found (whole, or as a word
    prefix of at least ``LEARN_PREFIX_MIN`` letters) among the sk / en names
    and aliases of its component codes ("krvny tlak" in "Krvný tlak
    systolický"). Generic word overlap with vocabulary data, no word list."""
    key = c.name_key
    if not key or len(key) > LEARN_MAX_CHARS or not _LETTERS_AND_SPACES.fullmatch(key):
        return False
    words = key.split()
    if len(words) > LEARN_MAX_WORDS:
        return False
    vocab_words: set[str] = set()
    for row in c.components:
        for text in (row.get("name_sk"), row.get("name_en"), *(row.get("aliases") or [])):
            vocab_words |= set(name_key(str(text or "")).split())
    return all(
        w in vocab_words
        or (len(w) >= LEARN_PREFIX_MIN and any(v.startswith(w) for v in vocab_words))
        for w in words
    )
