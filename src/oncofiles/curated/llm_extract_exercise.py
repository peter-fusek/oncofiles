"""Exercise programs from visit transcripts with the LOCAL model (#1353 phase 2).

A recorded physiotherapy / rehabilitation visit (DocumentType ``Transcript``,
``curated.transcript``) holds the therapist's spoken instructions: which
exercise, the dose (sets, repetitions per side, hold and transition seconds,
steps), how often, the cues and the mistakes to avoid. The LOCAL model reads
the transcript in parts of whole turns and lists, as said, each prescribed
exercise with a verbatim evidence passage and the time of the turn where it
starts; ``curated.verifier_exercise`` (generic, no exercise knowledge) keeps
or drops each item and field. Oncofiles reports what the therapist said; it
never recommends exercises or doses, and the prompt says so.

* The model reads one line per turn (``verifier_exercise.model_text``),
  whatever shape the app exported: a marker alone on its line with the words
  on the next lines (``00:01:15 Speaker 2`` or a renamed speaker,
  ``00:01:15 Jana``) or a ``[01:15] words`` line; every word is kept and no
  time is invented. A long transcript is cut BY LINES (``EXERCISE_DENSITY``,
  the #826 density split with line units), so a part never separates a time
  from its words, and each later part carries the previous turns as Context
  (``tail_context``): an exercise is often named in one turn and dosed in the
  next ones. The verifier reads the same turns (``PageIndex``).
  Chatter is in the text the model sees; the prompt says to skip it, and
  nothing of it is stored (an item needs an exercise name said near it).
* The call path is the shared ``curated.llm_extract_call`` (settings,
  reasoning-channel fallback, truncation, diagnostics), caller code
  ``extract_exercise`` (the clinical extractor's model, ``llm.CALLER_TASKS``).
* The worked examples are invented Slovak dialogue (no dates); a test checks
  that every example item verifies. The answer is the JSON object only (v4);
  evidence is one verbatim passage or up to four verbatim pieces of nearby
  turns joined by " ... " (``verifier_exercise.split_pieces``).
* A truncated, empty or unparseable answer leaves the page NOT assessed;
  the write path stores nothing for such a document.
* Everything kept is ``unverified``: speech to text is never a printed record
  (the store adds ``spoken_transcript``); an item from the reasoning channel
  also carries ``llm_reasoning_channel``.

Bump ``EXTRACTOR_VERSION`` on ANY change to the prompt, the schema or the
normalisation: it is stored in ``extracted_by``.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from oncofiles import cloud_guard
from oncofiles.curated import llm
from oncofiles.curated import llm_extract as lx
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import verifier_exercise as vx
from oncofiles.curated.llm_extract import _text
from oncofiles.curated.llm_extract_call import AnswerError, PageResult
from oncofiles.curated.ocr_markers import strip_charts_pages

EXTRACTOR_VERSION = "llm-exercise-v5"  # v5: an exercise shown but never named
# (name_as_spoken null + exercise_name_proposed, kept unverified name_not_spoken)
# v4: JSON only, evidence pieces " ... ", example 7
# v3: speakers not labelled by role, example 6
# v2: renamed speakers, tail context, example 5
EXTRACTOR_FAMILY = "llm-exercise"  # prefix of every version: re-extraction scope
CALLER = "extract_exercise"
METHOD = "stored_sidecar_text"
KIND = "exercises"

TEXT_FIELDS = (
    "name_as_spoken", "exercise_name_proposed", "body_region_spoken", "position", "equipment",
    "dose_as_spoken", "frequency_spoken",
)  # fmt: skip
NUMBER_FIELDS = vx.NUMBER_FIELDS
LIST_FIELDS = ("instructions", "mistakes")
SIDES = ("left", "right", "both", "alternating")
FIELDS = (*TEXT_FIELDS, "side", *NUMBER_FIELDS, *LIST_FIELDS, "evidence", "offset")

# A long visit is read in parts of whole turns (#826 by-lines density split).
EXERCISE_DENSITY = xcall.DensitySplit(
    per_chunk=40, proactive_over=60, max_chunks=8, by_lines=True, tail_context=4
)
# An exercise item must quote where it is said; its name is the name as
# spoken, else (v5) the model's generic proposal for an exercise nobody named.
REQUIRED = ("evidence", "offset")


def _schema() -> dict:
    text = {"type": ["string", "null"]}
    number = {"type": ["number", "null"]}
    props = {f: text for f in TEXT_FIELDS}
    props["side"] = {"type": ["string", "null"], "enum": [*SIDES, None]}
    props |= {f: number for f in NUMBER_FIELDS}
    props |= {f: {"type": "array", "items": {"type": "string"}} for f in LIST_FIELDS}
    props |= {"evidence": {"type": "string"}, "offset": {"type": "string"}}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [KIND],
        "properties": {
            KIND: {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": list(FIELDS),
                    "properties": props,
                },
            }
        },
    }


SCHEMA = _schema()
RESPONSE_FORMAT = {
    "type": "json_schema",
    "json_schema": {"name": "transcript_exercises", "strict": True, "schema": SCHEMA},
}


def _item(**values) -> dict:
    out: dict = dict.fromkeys(FIELDS)
    out.update(instructions=[], mistakes=[])
    out.update(values)
    return out


# ── worked examples: invented Slovak physiotherapy dialogue, no dates ──────

_EX1 = "\n".join(
    [
        "[00:03:10] Speaker 1: Prvé cvičenie je mŕtvy chrobák, ľahnite si na chrbát.",
        "[00:03:16] Speaker 2: Takto?",
        "[00:03:18] Speaker 1: Áno. Ruky hore ku stropu, kolená pokrčené nad bokmi. Pri výdychu "
        "vystriete pravú ruku a ľavú nohu, pri nádychu späť. Spravte to 3-4x na každú stranu.",
        "[00:03:41] Speaker 1: Dávajte pozor, aby sa vám driek nedvíhal od podložky.",
    ]
)
_EX2 = "\n".join(
    [
        "[00:07:02] Speaker 1: Ďalej úkroky do strany s gumou okolo kolien.",
        "[00:07:09] Speaker 1: Pokrčte mierne kolená, chrbát rovno a urobte 10 krokov doprava a "
        "10 krokov doľava, 2 série.",
        "[00:07:25] Speaker 2: A ako rýchlo?",
        "[00:07:27] Speaker 1: Pomaly. Chyby, ktoré vidím najčastejšie: kolená padajú dovnútra a "
        "trup sa kýve zo strany na stranu.",
    ]
)
_EX3 = "\n".join(
    [
        "[00:11:40] Speaker 1: Teraz presun váhy v stoji. Postavte sa na šírku bokov, preneste "
        "váhu na ľavú nohu a vydržte 5 sekúnd, potom na pravú.",
        "[00:11:55] Speaker 1: Prechod medzi stranami 2 sekundy. 10-krát, každý deň.",
        "[00:12:06] Speaker 2: Dobre.",
    ]
)
_EX4 = "\n".join(
    [
        "[00:00:04] Speaker 1: Dobrý deň, ako sa máte?",
        "[00:00:07] Speaker 2: Ide to, cez víkend som bol na chate, 3 dni sme hrabali lístie.",
        "[00:00:15] Speaker 1: To je fajn. Kedy sa vidíme nabudúce, v utorok alebo v stredu?",
    ]
)
# Speech to text as it really comes: an exercise named in one turn, explained
# and dosed over several short turns, misheard words, the patient's chatter
# in between.
_EX5 = "\n".join(
    [
        "[00:14:02] Speaker 1: No a teraz to druhé, ten mostík, čo sme minule nestihli.",
        "[00:14:07] Speaker 2: Ten s tým zadkom hore?",
        "[00:14:09] Speaker 1: Hej hej. Ľahnite si na chrbát, nohy pokrčiť, chodidlá na zem.",
        "[00:14:15] Speaker 2: Takto nejak?",
        "[00:14:16] Speaker 1: Hej. A teraz s výdychom panvu hore, hore, a tam vydržať tak "
        "3 sekundy a dole.",
        "[00:14:24] Speaker 2: A koľko krát to mám?",
        "[00:14:26] Speaker 1: No tak 12 krát, dve série, ráno aj večer by bolo fajn.",
        "[00:14:33] Speaker 2: Mne tam ale niečo v kríži tak ťahá.",
        "[00:14:36] Speaker 1: To je tým, že sa prehýbate v drieku, nechoďte až tak vysoko.",
    ]
)
# Speakers are not labelled by role: the patient is a NAMED speaker who names
# and asks for the exercise; "Speaker 2" demonstrates and doses it, "Speaker 3"
# adds a correction.
_EX6 = "\n".join(
    [
        "[00:21:05] Marek: Môžeme ešte ten bočný plank, čo som doma skúšal?",
        "[00:21:09] Speaker 2: Jasné, bočný plank. Ľahni si na bok, opri sa o lakeť.",
        "[00:21:16] Marek: Takto?",
        "[00:21:18] Speaker 2: Hej, a panvu hore. 10 sekúnd držíme, 5 sekúnd pauza, 3x na obe "
        "strany, dve série.",
        "[00:21:31] Speaker 3: A nepadaj s bokom dole.",
    ]
)

# Evidence of verbatim pieces joined by " ... ": the name, the hold and the
# dose are said in different turns, with the patient's chatter between them.
_EX7 = "\n".join(
    [
        "[00:26:02] Speaker 1: Posledné bude drep pri stene, oprite sa chrbtom o stenu.",
        "[00:26:08] Speaker 2: A nohy kam?",
        "[00:26:10] Speaker 1: Nohy na šírku ramien, kúsok od steny.",
        "[00:26:15] Speaker 2: Včera ma bolelo koleno, keď som išiel po schodoch.",
        "[00:26:20] Speaker 1: To prejde. Pri drepe vydržte dole 20 sekúnd, potom hore.",
        "[00:26:27] Speaker 1: Spravte 5 opakovaní, 3x týždenne.",
    ]
)

EXAMPLES: list[tuple[str, dict]] = [
    (
        _EX1,
        {
            KIND: [
                _item(
                    name_as_spoken="mŕtvy chrobák",
                    exercise_name_proposed="dead bug",
                    position="na chrbát",
                    side="both",
                    dose_as_spoken="3-4x na každú stranu",
                    instructions=[
                        "Ruky hore ku stropu, kolená pokrčené nad bokmi.",
                        "Pri výdychu vystriete pravú ruku a ľavú nohu, pri nádychu späť.",
                    ],
                    mistakes=["Dávajte pozor, aby sa vám driek nedvíhal od podložky."],
                    evidence="Spravte to 3-4x na každú stranu.",
                    offset="00:03:18",
                )
            ]
        },
    ),
    (
        _EX2,
        {
            KIND: [
                _item(
                    name_as_spoken="úkroky do strany",
                    exercise_name_proposed="banded side step",
                    equipment="s gumou okolo kolien",
                    side="both",
                    sets=2,
                    steps=10,
                    instructions=["Pokrčte mierne kolená, chrbát rovno", "Pomaly."],
                    mistakes=[
                        "kolená padajú dovnútra",
                        "trup sa kýve zo strany na stranu",
                    ],
                    evidence="Pokrčte mierne kolená, chrbát rovno a urobte 10 krokov doprava a "
                    "10 krokov doľava, 2 série.",
                    offset="00:07:09",
                )
            ]
        },
    ),
    (
        _EX3,
        {
            KIND: [
                _item(
                    name_as_spoken="presun váhy v stoji",
                    exercise_name_proposed="lateral weight shift hold",
                    position="v stoji",
                    side="both",
                    reps=10,
                    hold_s=5,
                    transition_s=2,
                    frequency_spoken="každý deň",
                    instructions=["Postavte sa na šírku bokov"],
                    evidence="Teraz presun váhy v stoji. Postavte sa na šírku bokov, preneste "
                    "váhu na ľavú nohu a vydržte 5 sekúnd, potom na pravú. Prechod medzi "
                    "stranami 2 sekundy. 10-krát, každý deň.",
                    offset="00:11:40",
                )
            ]
        },
    ),
    (_EX4, {KIND: []}),
    (
        _EX5,
        {
            KIND: [
                _item(
                    name_as_spoken="mostík",
                    exercise_name_proposed="glute bridge",
                    position="na chrbát",
                    reps=12,
                    hold_s=3,
                    dose_as_spoken="12 krát, dve série",
                    frequency_spoken="ráno aj večer",
                    instructions=[
                        "Ľahnite si na chrbát, nohy pokrčiť, chodidlá na zem.",
                        "s výdychom panvu hore",
                    ],
                    mistakes=["prehýbate v drieku, nechoďte až tak vysoko"],
                    evidence="vydržať tak 3 sekundy a dole. A koľko krát to mám? No tak 12 krát, "
                    "dve série",
                    offset="00:14:16",
                )
            ]
        },
    ),
    (
        _EX6,
        {
            KIND: [
                _item(
                    name_as_spoken="bočný plank",
                    exercise_name_proposed="side plank",
                    position="na bok",
                    side="both",
                    hold_s=10,
                    rest_s=5,
                    reps_per_side=3,
                    dose_as_spoken="3x na obe strany, dve série",
                    instructions=["Ľahni si na bok, opri sa o lakeť.", "a panvu hore."],
                    mistakes=["nepadaj s bokom dole"],
                    evidence="10 sekúnd držíme, 5 sekúnd pauza, 3x na obe strany, dve série.",
                    offset="00:21:18",
                )
            ]
        },
    ),
    (
        _EX7,
        {
            KIND: [
                _item(
                    name_as_spoken="drep pri stene",
                    exercise_name_proposed="wall sit",
                    reps=5,
                    hold_s=20,
                    frequency_per_week=3,
                    frequency_spoken="3x týždenne",
                    instructions=[
                        "oprite sa chrbtom o stenu",
                        "Nohy na šírku ramien, kúsok od steny.",
                    ],
                    evidence="Posledné bude drep pri stene, oprite sa chrbtom o stenu. ... vydržte "
                    "dole 20 sekúnd, potom hore. ... Spravte 5 opakovaní, 3x týždenne.",
                    offset="00:26:02",
                )
            ]
        },
    ),
]

_INSTRUCTIONS = """You copy a physiotherapist's exercise instructions from ONE part of the \
transcript of a recorded visit (speech to text, Slovak, Czech or English). Every line is one \
speaker turn: "[hh:mm:ss] Speaker N: words" or "[hh:mm:ss] Name: words". Speakers are NOT \
labelled by role: the therapist is whoever demonstrates, instructs, counts or doses; the patient \
may be a named speaker who also names or asks for an exercise ("Can we do the bridge now?"). \
An exercise the patient names or asks for counts when a therapist then leads or doses it. \
Speech to text mishears words and splits sentences: an exercise is often named in one \
turn and explained, \
corrected and dosed over the next short turns, with the patient's questions in between. \
Collect such turns from the whole conversation around it into ONE item; a loosely or wrongly \
heard name still counts.

Answer with JSON only: the answer is ONLY the JSON object {"exercises": [...]}, with no text, \
analysis, reasoning steps or markdown before or after it. One item per exercise the therapist \
prescribes, each with every field below (null or [] when not said):
- name_as_spoken: the exercise's name as said, copied verbatim; null when nobody names it.
- exercise_name_proposed: a short generic English name of the exercise (e.g. "dead bug"); \
required when name_as_spoken is null.
- body_region_spoken: the body region as said ("koleno", "lopatky"), copied, or null.
- position, equipment: as said, copied, or null.
- side: "left", "right", "both" or "alternating", only when a side is said; else null.
- sets, reps, reps_per_side, steps: a whole number only when said as ONE number in digits.
- hold_s, transition_s, rest_s: seconds, only when said in seconds in digits.
- frequency_per_week: a number only when said as a number per week ("3x týždenne").
- dose_as_spoken: the dose phrase copied as said, for a range ("3-4x na každú stranu"), a number \
said as a word, or anything that is not one number.
- frequency_spoken: how often, copied as said ("každý deň"), or null.
- instructions: the therapist's cues, each a verbatim quote.
- mistakes: what to avoid, each a verbatim quote.
- evidence: the spoken words holding every number you used, copied exactly (no time, no speaker \
label): either ONE verbatim passage (it may run over several consecutive turns), or up to 4 \
verbatim pieces of nearby turns, in the order said, joined by " ... "; each piece at least 12 \
characters. Never shorten, reword or summarise a piece.
- offset: the hh:mm:ss of the line where the evidence (its first piece) starts.

Rules:
1. Copy, never compute, convert or translate: never turn minutes into seconds or a range into \
one number, never add a number nobody said.
2. Skip conversation unrelated to exercises (greetings, weekend, scheduling, payment, \
symptoms). Skip an exercise only mentioned that nobody then leads, explains or doses.
3. Never recommend, rank or add an exercise or a dose.
4. Context lines only help: never take an item, a quote or evidence from them.
5. A part without a prescribed exercise gives {"exercises": []}.
6. JSON only: never write an analysis, a list of steps or any text outside the JSON object.
7. An exercise the therapist shows, corrects or doses without ever naming it ("lie on your back, \
feet on the ball, now lift ...") is still ONE item: name_as_spoken null, exercise_name_proposed \
a generic name of what is described.
"""


def _build_prompt() -> str:
    parts = [_INSTRUCTIONS]
    for n, (page, answer) in enumerate(EXAMPLES, 1):
        parts.append(
            f"\nExample {n}. Page:\n{page}\nAnswer:\n{json.dumps(answer, ensure_ascii=False)}\n"
        )
    return "".join(parts)


SYSTEM_PROMPT = _build_prompt()
# Prompt-size guard (as the clinical extractor's, tested): with the answer
# budget and a part of a page this stays well inside a 32k context
# (``llm_extract_clinical.CONTEXT_TOKENS``; v3 raised it for example 6,
# v4 for example 7 and the evidence-pieces rule).
MAX_SYSTEM_PROMPT_CHARS = 10_500


# ── answer parsing and normalisation ─────────────────────────────────────


def parse_answer(text: str) -> dict:
    """The exercise list of a model answer, through the lab extractor's
    shared parser (``llm_extract.parse_answer``, #1353): reasoning blocks,
    ```json fences, text around the JSON, a second JSON value and a bare
    top-level list of items are accepted; a value inside a broken or
    unterminated one is never read (``whole_only``). Raises ``AnswerError``
    (``empty`` | ``json_decode`` | ``schema_shape``) when there is no
    exercise list."""
    return {KIND: lx.parse_answer(text, key=KIND, whole_only=True)}


# Words that stay readable in a masked answer: the schema's keys, the side
# codes and JSON literals. Never a word of the transcript.
KNOWN_WORDS = frozenset(
    w.lower()
    for w in (KIND, "null", "true", "false", *SIDES, *(p for f in FIELDS for p in f.split("_")))
    if w
)


def answer_shape(raw: str, field_used: str) -> dict:
    """The masked shape of a raw answer (``llm_extract.answer_shape``: field,
    length, think tags, fences, top-level value, first ``MASK_CHARS`` masked)
    plus the masked END of a long answer and the number of top-level JSON
    values, so a rejected answer can be read without its words or digits.
    In-memory report only: never logged, never persisted."""
    out = lx.answer_shape(raw, KNOWN_WORDS, field_used=field_used)
    text = raw or ""
    out["json_values"] = sum(1 for _ in lx._json_values(text))
    if len(text) > lx.MASK_CHARS:
        out["masked_tail"] = lx.mask(text[-lx.MASK_CHARS :], KNOWN_WORDS)
    return out


def parse_reasoning_channel(text: str) -> dict:
    """The exercise list from ``reasoning_content``, accepted ONLY when the
    channel holds exactly one complete JSON object of exactly the schema's
    shape (the lab / clinical rule): anything else is ``reasoning_ambiguous``
    and the page is not assessed."""
    body = llm.strip_think(text or "")
    decoder = json.JSONDecoder()
    values, i = [], 0
    while i < len(body):
        if body[i] not in "{[":
            i += 1
            continue
        try:
            obj, i = decoder.raw_decode(body, i)
        except ValueError:
            raise AnswerError("reasoning_ambiguous", "reasoning channel: partial JSON") from None
        values.append(obj)
    if len(values) != 1:
        msg = f"reasoning channel: {len(values)} JSON values, need exactly one"
        raise AnswerError("reasoning_ambiguous", msg)
    obj = values[0]
    if not (isinstance(obj, dict) and set(obj) == {KIND} and isinstance(obj[KIND], list)):
        raise AnswerError("reasoning_ambiguous", "reasoning channel: JSON fails the schema")
    return {KIND: obj[KIND]}


def _number(value) -> float | int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return value if value == value else None
    if isinstance(value, str):
        s = value.strip().replace(",", ".")
        try:
            n = float(s)
        except ValueError:
            return None
        return int(n) if n.is_integer() else n
    return None


def normalize_item(raw) -> tuple[dict | None, str | None]:
    """(candidate, None) or (None, drop reason). Never invents a field."""
    if not isinstance(raw, dict):
        return None, "not_an_object"
    item: dict = {f: _text(raw.get(f)) for f in TEXT_FIELDS}
    side = _text(raw.get("side"))
    item["side"] = side.lower() if side and side.lower() in SIDES else None
    for f in NUMBER_FIELDS:
        item[f] = _number(raw.get(f))
    for f in LIST_FIELDS:
        value = raw.get(f)
        item[f] = [t for t in (_text(v) for v in value) if t] if isinstance(value, list) else []
    item["evidence"] = _text(raw.get("evidence"))
    item["offset_s"] = vx.parse_offset(_text(raw.get("offset")))
    if not item["evidence"]:
        return None, "no_evidence"
    if not item["name_as_spoken"] and not item["exercise_name_proposed"]:
        return None, "missing_required"
    if item["offset_s"] is None:
        return None, "bad_offset"
    return item, None


def _structured_output() -> bool:
    from oncofiles import config

    return config.LLM_CLINICAL_STRUCTURED_OUTPUT


# ── extraction ───────────────────────────────────────────────────────────


@dataclass
class ExercisePageResult(PageResult):
    """A page result with one diagnostics entry per model call (``parts``)."""

    parts: list[dict] = field(default_factory=list)


def extract_page(
    text: str,
    *,
    page_number: int,
    chat: Callable[..., str] | None = None,
    cfg: xcall.CallSettings | None = None,
) -> ExercisePageResult:
    """Blocking. Candidate items of one transcript page (not yet verified).
    ``text`` is the stored page text; the model reads it turn by turn."""
    if not cloud_guard.local_only_job():
        raise cloud_guard.CloudForbiddenError("llm_extract_exercise must run inside local_only()")
    res = ExercisePageResult(page_number=page_number)
    view = vx.model_text(vx.parse_turns(text))
    if not view.strip():
        return res
    parts = xcall.call_page(
        res, text=view, system=SYSTEM_PROMPT,
        response_format=RESPONSE_FORMAT if _structured_output() else None,
        parse_content=parse_answer, parse_reasoning=parse_reasoning_channel,
        cfg=cfg or xcall.settings(), chat=chat, shape=answer_shape, label="exercise extract",
        density=EXERCISE_DENSITY, caller=CALLER,
    )  # fmt: skip
    _note_parts(res, parts, called=True)
    if parts is None:
        return res
    for part in parts:  # 1 part, or several after a split
        for raw in part.parsed[KIND]:
            cand, why = normalize_item(raw)
            if cand is None:
                res.dropped[f"{KIND}:{why}"] += 1
                continue
            cand["page_number"] = page_number
            cand["answer_source"] = part.answer_source
            res.candidates.append(cand)
    xcall.finish_candidates(res)
    return res


def _note_parts(res: PageResult, parts: list | None, called: bool) -> None:
    """Per model call that read text of the page (each split part, else the
    one page call): ``items_returned`` (raw items of its answer; None when
    the call was not assessed), its completion tokens, finish reason, error
    kind and the masked answer shape (``answer``, see ``answer_shape``), so
    an empty or rejected answer shows part by part. Counts, codes and masked
    text only; in the in-memory job report, never logged or persisted."""
    counts = [len(p.parsed[KIND]) for p in parts or []]
    if res.split:
        out = []
        for i, c in enumerate(res.split_chunks):
            part = {
                "items_returned": counts[i] if i < len(counts) else None,
                "completion_tokens": c.get("completion_tokens"),
                "finish": c.get("finish_reason"),
            }  # fmt: skip
            if c.get("error_kind"):
                part["error_kind"] = c["error_kind"]
            if i < len(res.split_answers) and res.split_answers[i]:
                part["answer"] = res.split_answers[i]
            out.append(part)
        res.parts = out
    elif called:
        part = {"items_returned": counts[0] if counts else None,
                "completion_tokens": res.completion_tokens,
                "finish": res.finish_reason}  # fmt: skip
        if res.error_kind:
            part["error_kind"] = res.error_kind
        if res.answer:
            part["answer"] = res.answer
        res.parts = [part]


def _dedupe(items: list[dict]) -> tuple[list[dict], int]:
    """One item per (name, evidence): two parts of a split page may return the
    same exercise from an overlapping Context."""
    seen: set[tuple] = set()
    out: list[dict] = []
    for it in items:
        key = (vx.exercises.fold(it["name_as_spoken"]), it["evidence"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
    return out, len(items) - len(out)


def extract_document(
    pages: list[tuple[int, str]],
    *,
    chat: Callable[..., str] | None = None,
    stop: Callable[[], bool] | None = None,
    cfg: xcall.CallSettings | None = None,
) -> dict:
    """Blocking. Extract + verify every page of one transcript, one model call
    at a time. Returns the kept items and counts; nothing is stored."""
    cfg = cfg or xcall.settings()
    pages = strip_charts_pages(pages)
    results: list[PageResult] = []
    page_diag: dict[str, dict] = {}
    items: list[dict] = []
    dropped: Counter = Counter()
    not_assessed: list[int] = []
    error_kinds: Counter = Counter()
    sources: Counter = Counter()
    errors = truncated = 0
    seconds = 0.0
    for number, text in pages:
        if stop and stop():
            not_assessed.append(number)
            continue
        pr = extract_page(text, page_number=number, chat=chat, cfg=cfg)
        results.append(pr)
        diag = pr.diagnostics()
        diag.pop("answer", None)  # the masked answer shape lives per part only
        page_diag[str(number)] = {**diag, "parts": list(pr.parts)}
        seconds += pr.seconds
        dropped.update(pr.dropped)
        truncated += pr.truncated
        if not pr.assessed:
            if pr.error is not None:
                errors += 1
                error_kinds[pr.error_kind or "other"] += 1
            not_assessed.append(number)
            continue
        if pr.answer_source:
            sources[pr.answer_source] += 1
        index = vx.PageIndex(text)
        for cand in pr.candidates:
            verdict = vx.verify_item(cand, index=index)
            dropped.update(verdict.dropped)
            if verdict.item is not None:
                items.append(verdict.item)
    items, dupes = _dedupe(items)
    if dupes:
        dropped[f"{KIND}:duplicate"] += dupes
    return {
        "items": items, "method": METHOD, "pages": len(pages),
        "pages_used": len(pages) - len(not_assessed), "pages_not_assessed": not_assessed,
        "pages_truncated": truncated, "page_errors": errors,
        "error_kinds": dict(sorted(error_kinds.items())),
        "answer_sources": dict(sorted(sources.items())),
        "page_diagnostics": page_diag, "warnings": xcall.warnings(results),
        "candidates": sum(len(r.candidates) for r in results), "kept": len(items),
        "dropped": dict(sorted(dropped.items())), "seconds": round(seconds, 1),
    }  # fmt: skip
