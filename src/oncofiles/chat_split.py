"""Readings said as several numbers ("krvný tlak 128/82"), learned, never hardcoded (#1582).

A person says a blood pressure as ONE name and two numbers. The vocabulary has
only the component codes (``BP_SYS`` / ``BP_DIA``), so the deterministic tidy
(``chat_tidy``) ends ``name_unrecognised`` or ``several_values``. Maintainer
decision (2026-12-21): no composite mapping is written by hand. Instead:

1. **Trusted learned row** (``fact_code_composites``, keyed by the folded name
   as said; source ``user``, or a person confirmed a fact of THIS record
   split by it):
   ``chat_tidy`` splits deterministically, no model call. A split that passes
   the validation again counts one ``uses``. An UNCONFIRMED model row was
   learned during some other save (possibly another record's) and is never
   trusted alone: the model is asked again, and the newest validated proposal
   replaces it (a trusted row is never overwritten).
2. Else, only with the runtime switch ``HEALTH_FACTS_LLM_ASSIST`` (exact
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

**A clear unit (Peter, 2026-12-21).** A coded number said WITHOUT a unit
(a split part or a single value) is, with the same switch, put to the local
model in the same one call per item: per code the unit and whether it is
clear. The tidy then checks it deterministically (``chat_tidy.unit_is_clear``:
the unit is the code's canonical one or converts to it, the value is
plausible in it, and no OTHER unit of the code would also be plausible); only
then the value is kept, flag ``unit_inferred_by_model``, ``unit_source:
inferred`` on the statement (still unverified). Anything else is
``unit_missing``: the assistant asks the person.

**Confirmations (a person only).** ``confirmations`` counts the facts from a
learned split that a PERSON confirmed. Each part's statement carries the row's
``name_key`` and its ``components_json`` at save time (``chat_statements.
composite_key`` / ``composite_components``; a model split that was not learned
carries none). A person's verify of the derived fact (``db.verify_fact`` with a
``fact_labels.review_channel`` of ``person``: the dashboard) or a confirmation
"as is" on the dashboard channel (``chat_store.set_confirmation``) marks that
statement (``composite_confirmed_at``); an unverify or a dismissal clears it.
The row's count is then recomputed as the active statements of ANY record with
that key, those components and a mark (``db.set_composite_confirmation``):
one per statement, which is one per fact, so a repeat never counts twice and
a take-back removes only its own. The row is shared vocabulary, but a
confirmation makes it trusted only for the record it was given in
(``confirmed_here``); for every other record the model is asked again and the
split validated. An assistant's confirmation never counts (a model mapping must never certify
itself; ``verify_fact`` through an assistant also refuses an assistant-entered
fact). A correction changes the value, never the code (``correct_fact`` has no
code), so it neither counts nor takes back. A confirmation for a mapping the
unconfirmed row no longer holds (a newer proposal replaced it) never counts.

**A name the vocabulary does not hold (#1560).** A single lab / vital value
under a name no code matches ("ranná váha", a verb such as "vážil") is, with
the same switch, put to the local model in the same one call per item
(``propose_code``): the name, the value string, the unit and the candidates of
``name_candidates`` (word overlap with the name; with none, the few codes the
said unit converts to). It answers ONE offered code or none. The tidy then
runs every normal rule under that code (``chat_tidy.tidy_with_code``); the
result is kept with ``code_status: proposed`` + flag ``code_by_model``.
Nothing is learned. With the switch off, or no answer, the refusal stands and
its receipt lists the same candidates for the calling assistant.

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
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime

from oncofiles.chat_tidy import Composite, composite_from_codes, name_key
from oncofiles.curated.facts_rules import Vocabulary, plausible_range
from oncofiles.curated.llm_code_proposals import _overlap, _row_words, _words, unit_factor

logger = logging.getLogger(__name__)

# vocab domain ``composite_source``: who proposed a learned composite
SOURCES: tuple[str, ...] = ("llm", "user")
SOURCE_LLM = "llm"
CALLER = "health_facts_split"
SWITCH_ENV = "HEALTH_FACTS_LLM_ASSIST"
LEARN_MAX_WORDS = 4  # a learnable name: at most this many words
LEARN_MAX_CHARS = 40
LEARN_PREFIX_MIN = 4  # a name word may match a vocabulary word by a prefix this long
MAX_CALLS_PER_REQUEST = 5  # model calls in one tool call (at most one per item)
MAX_CALLS_PER_DAY = 100  # model calls a UTC day for one record, previews and saves
MAX_CANDIDATES = 12
MAX_NAME_CANDIDATES = 5  # codes offered for one unrecognised name (#1560)
ANSWER_TOKENS = 300
TIMEOUT_S = 45.0
SLOT_TIMEOUT_S = 20.0

SYSTEM_PROMPT = """You split one health reading a person said into its parts.
The person said ONE name and several numbers joined by a separator. Choose, for
each number in the order said, the one code from the candidate list it is.
Use only codes from the list. If you are not sure, or no candidate fits every
number, answer an empty list.
Answer with JSON only: {"components": [{"code": "<code>"}, ...]}"""

# the same split, when the person said no unit: also the unit of each part
SPLIT_UNITS_PROMPT = """You split one health reading a person said into its parts.
The person said ONE name and several numbers joined by a separator, and no unit.
Choose, for each number in the order said, the one code from the candidate list
it is, and the unit that number is in: one of that code's "units". Say
"clear": true only when anyone would read that number in that unit without
asking; else "clear": false. Use only codes and units from the list. If you are
not sure which code, answer an empty list.
Answer with JSON only:
{"components": [{"code": "<code>", "unit": "<unit>", "clear": true}, ...]}"""

# one value under a name the vocabulary does not hold (#1560)
CODE_PROMPT = """A person said one health value under a name the vocabulary does not
hold. Choose the ONE code from the candidate list that this name means. Use only
a code from the list. If you are not sure, or no candidate is what the name
means, answer an empty list.
Answer with JSON only: {"components": [{"code": "<code>"}]}"""

# the person said a number and no unit: is the unit clear?
UNITS_PROMPT = """A person said a health value without its unit. For each code
given, in the order given, say the unit the value is in: one of that code's
"units". Say "clear": true only when anyone would read that value in that unit
without asking; else "clear": false. Use only units from the list.
Answer with JSON only:
{"components": [{"code": "<code>", "unit": "<unit>", "clear": true}, ...]}"""


def enabled() -> bool:
    """The model steps (split + unit) are on only with ``HEALTH_FACTS_LLM_ASSIST``
    = ``true`` (read at call time, runtime env)."""
    return os.environ.get(SWITCH_ENV, "") == "true"


# record → its running assisted tool call plus its model calls still running
_busy: Counter[str] = Counter()
_running: set[asyncio.Task] = set()  # keeps a call alive after its caller left
_record: ContextVar[str | None] = ContextVar("health_facts_assist_record", default=None)
_used: Counter[str] = Counter()  # record → model calls on ``_used_day``
_used_day = ""


class AssistTurn:
    """The model calls one tool call may still make, and those it made."""

    def __init__(self, left: int) -> None:
        self.left, self.calls = left, 0

    def take(self) -> bool:
        if self.calls >= self.left:
            return False
        self.calls += 1
        return True


@contextmanager
def assist_turn(record: str) -> Iterator[AssistTurn]:
    """#1618: the shared local model serves one assisted tool call per record at
    a time, and ``MAX_CALLS_PER_DAY`` calls a day. Over either limit the turn
    has no calls left, so the items come back as without the model: the
    assistant asks the person. In memory: a restart starts the count again."""
    global _used_day
    day = datetime.now(UTC).date().isoformat()
    if day != _used_day:
        _used.clear()
        _used_day = day
    if _busy[record]:
        logger.info("health_facts_assist: skipped code=busy")
        yield AssistTurn(0)
        return
    left = max(0, MAX_CALLS_PER_DAY - _used[record])
    if not left:
        logger.info("health_facts_assist: skipped code=daily_limit")
    turn = AssistTurn(min(MAX_CALLS_PER_REQUEST, left))
    _busy[record] += 1
    token = _record.set(record)
    try:
        yield turn
    finally:
        _record.reset(token)
        _busy[record] -= 1
        _used[record] += turn.calls


def reset_assist() -> None:
    """Forget the turns and counts (tests)."""
    _busy.clear()
    _used.clear()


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
        said = (_words(str(a)) for a in row.get("said_aliases") or [])
        score = _overlap(words, _row_words(row).union(*said))
        if score > 0:
            ranked.append((-score, code, row))
    ranked.sort(key=lambda t: (t[0], t[1]))
    return [row for _, _, row in ranked[:limit]]


def name_candidates(vocab: Vocabulary, name: str, unit: str | None,
                    limit: int = MAX_NAME_CANDIDATES) -> list[dict]:  # fmt: skip
    """Codes one unrecognised name may mean (#1560): ``candidates`` (word
    overlap with the name, only codes a said unit converts to); when no code
    shares a word and a unit was said, the codes that unit converts to, if
    there are at most ``limit`` of them (a unit many codes share offers
    nothing). Vocabulary data only."""
    found = candidates(vocab, name, unit, limit)
    if found or not unit:
        return found
    rows = [row for _, row in sorted(vocab.by_code.items())
            if unit_factor(row, unit) is not None]  # fmt: skip
    return rows if len(rows) <= limit else []


def candidate_view(row: dict) -> dict:
    """One candidate as a receipt shows it: code, names, canonical unit."""
    return {"code": row["code"], "name_sk": row.get("name_sk") or None,
            "name_en": row.get("name_en") or None,
            "unit": row.get("unit_canonical") or None}  # fmt: skip


def unit_options(row: dict) -> list[str]:
    """The units a value of this code may be in: the canonical unit, then the
    ones ``unit_conversions`` converts from (vocabulary data)."""
    out = [row["unit_canonical"]] if row.get("unit_canonical") else []
    out += [u for u in (row.get("unit_conversions") or {}) if u not in out]
    return out


def _candidate_json(row: dict, *, units: bool = False) -> dict:
    out = {"code": row["code"], "name_sk": row.get("name_sk") or None,
           "name_en": row.get("name_en") or None,
           "unit": row.get("unit_canonical") or None}  # fmt: skip
    if units:
        out["units"] = unit_options(row)
    if (bounds := plausible_range(row)) is not None:
        lo, hi = bounds
        out["plausible"] = [None if lo == float("-inf") else lo,
                            None if hi == float("inf") else hi]  # fmt: skip
    return out


def user_message(name: str, value: str, unit: str | None, cands: list[dict],
                 *, units: bool = False) -> str:  # fmt: skip
    return json.dumps(
        {"name_as_said": name, "value_as_said": value, "unit_as_said": unit or None,
         "candidates": [_candidate_json(r, units=units) for r in cands]},
        ensure_ascii=False,
    )  # fmt: skip


def ask_model(system: str, user: str) -> str:
    """The one local-model call (blocking; run in a worker thread, no DB)."""
    from oncofiles.curated import llm

    return llm.chat(
        system,
        user,
        max_tokens=ANSWER_TOKENS,
        timeout=TIMEOUT_S,
        thinking=False,
        reasoning_marker=True,
        lane="interactive",
        slot_timeout=SLOT_TIMEOUT_S,
        caller=CALLER,
    )


def parse_answer(text: str) -> list[dict] | None:
    """The ordered components of the answer (``{"code", "unit", "clear"}``,
    unit and clear only when given as a string / a boolean), or None when it
    is not the strict shape."""
    from oncofiles.curated import llm

    try:
        obj = llm.parse_json_object(text)
    except Exception:  # noqa: BLE001 - a bad answer is no proposal
        return None
    comps = obj.get("components")
    if not isinstance(comps, list) or not comps:
        return None
    out = []
    for c in comps:
        if not isinstance(c, dict) or not isinstance(c.get("code"), str):
            return None
        part = {"code": c["code"].strip()}
        if isinstance(c.get("unit"), str) and isinstance(c.get("clear"), bool):
            part["unit"], part["clear"] = c["unit"].strip(), c["clear"]
        out.append(part)
    return out


def _clear_units(parts: list[dict], rows: dict[str, dict]) -> dict[str, str]:
    """code → unit the model called clear and that is one of the code's
    units. The deterministic check (plausible here, no other unit plausible)
    is ``chat_tidy.unit_is_clear``, run by the tidy itself."""
    out = {}
    for p in parts:
        row = rows.get(p["code"])
        if row is None or p.get("clear") is not True:
            continue
        if p.get("unit") in unit_options(row):
            out[p["code"]] = p["unit"]
    return out


def model_alias() -> str | None:
    try:
        from oncofiles.curated import llm

        return llm.model_for(CALLER)
    except Exception:  # noqa: BLE001 - the alias is provenance only
        return None


async def _call(system: str, user: str) -> str:
    """The model call in a worker thread. A thread cannot be cancelled, so when
    the caller goes away its record stays busy until the call has ended."""
    record = _record.get()
    task = asyncio.create_task(asyncio.to_thread(ask_model, system, user))
    _running.add(task)
    if record is not None:
        _busy[record] += 1

    def ended(done: asyncio.Task) -> None:
        _running.discard(done)
        if record is not None:
            _busy[record] -= 1
        if not done.cancelled():
            done.exception()  # read here: the caller may be gone

    task.add_done_callback(ended)
    return await asyncio.shield(task)


async def _ask(system: str, user: str) -> list[dict] | None:
    try:
        text = await _call(system, user)
    except Exception as exc:  # noqa: BLE001 - model down = today's refusal
        logger.info("health_facts_assist: model_error type=%s", type(exc).__name__)
        return None
    parts = parse_answer(text)
    if parts is None:
        logger.info("health_facts_assist: answer_invalid")
    return parts


async def propose(
    name: str, value: str, unit: str | None, separator: str, count: int, vocab: Vocabulary,
) -> tuple[Composite | None, dict[str, str]]:  # fmt: skip
    """The model's composite for this reading, checked against the offer
    (every code offered and known, one per number), or None; with no unit
    said, the same ONE call also answers each part's unit (code → unit the
    model called clear). Never raises."""
    cands = candidates(vocab, name, unit)
    if len(cands) < 2:
        logger.info("health_facts_split: no_candidates")
        return None, {}
    want_units = not unit
    parts = await _ask(
        SPLIT_UNITS_PROMPT if want_units else SYSTEM_PROMPT,
        user_message(name, value, unit, cands, units=want_units),
    )
    if parts is None:
        return None, {}
    codes = [p["code"] for p in parts]
    offered = {r["code"]: r for r in cands}
    if len(codes) != count or len(set(codes)) != len(codes) or not set(codes) <= set(offered):
        logger.info("health_facts_split: proposal_refused codes=%d numbers=%d", len(codes), count)
        return None, {}
    units = _clear_units(parts, offered) if want_units else {}
    return composite_from_codes(name, codes, separator, vocab), units


async def propose_code(name: str, value: str, unit: str | None,
                       vocab: Vocabulary) -> dict | None:  # fmt: skip
    """The ONE offered code the model says this name means (#1560), or None
    (no candidates, no answer, several codes, a code not offered). ONE call.
    Never raises; the tidy checks everything else."""
    cands = name_candidates(vocab, name, unit)
    if not cands:
        logger.info("health_facts_code: no_candidates")
        return None
    parts = await _ask(CODE_PROMPT, user_message(name, value, unit, cands))
    if parts is None or len(parts) != 1:
        return None
    row = {r["code"]: r for r in cands}.get(parts[0]["code"])
    if row is None:
        logger.info("health_facts_code: proposal_refused")
    return row


async def infer_units(name: str, value: str, rows: list[dict]) -> dict[str, str]:
    """No unit said for these codes (in order): ONE call, code → unit the
    model called clear (only the codes asked, only their units). Never raises."""
    asked = [r for r in rows if unit_options(r)]
    if not asked:
        return {}
    parts = await _ask(UNITS_PROMPT, user_message(name, value, None, asked, units=True))
    if parts is None:
        return {}
    return _clear_units(parts, {r["code"]: r for r in asked})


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
