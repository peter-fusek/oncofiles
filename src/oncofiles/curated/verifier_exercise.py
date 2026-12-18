"""Generic verifier of exercise items read from a visit transcript (#1353 phase 2).

``curated.llm_extract_exercise`` asks the LOCAL model which exercises a
therapist prescribed in a recorded visit; this module decides what of the
answer is kept. No layout knowledge, no exercise knowledge: only "is it said
in the transcript, where, and is every number inside the quote".

The transcript is read turn by turn (``parse_turns``): a speaker / timestamp
line (``curated.transcript.parse_marker``, also a time followed by a speaker
the person renamed in the app, ``00:01:15 Jana``) opens a turn, the lines
after it are its words. The model sees one line per turn (``[hh:mm:ss]
Speaker N: words`` or ``[hh:mm:ss] Jana: words``, ``model_text``); quotes are
checked against the spoken words only (``PageIndex.speech``), so a quote that
copies a time or a speaker label still matches once those are removed
(``clean_quote``). Every word is kept; no time is ever invented.

An item is DROPPED (counted per reason, never stored) when:

* its evidence is not on the page (``verifier.evidence_match``) or cannot be
  located in the turns (``evidence_not_on_page`` / ``evidence_not_located``);
  evidence of up to ``MAX_EVIDENCE_PIECES`` verbatim pieces joined by " ... "
  (``split_pieces``) is accepted only when every piece is on the page, the
  pieces are said in that order and all lie within ``MAX_PIECE_TURNS`` turns
  of the first piece's turn (else ``evidence_not_on_page``), each piece holds
  at least ``MIN_PIECE_CHARS`` characters (``evidence_piece_too_short``) and
  the offset is exactly the first piece's turn; numbers, the dose phrase and
  the name inside the evidence are then read from the pieces only (never
  across a "..."). A paraphrase is never accepted;
* its ``offset`` is not the time of a speaker line (``offset_not_a_turn``),
  is after the turn where the evidence starts (``offset_after_evidence``) or
  more than ``OFFSET_MAX_LEAD_S`` before it (``offset_too_early``);
* its name is neither inside the evidence nor said within ``NAME_NEAR_S``
  before the offset up to the end of the evidence (``name_not_spoken``).

A FIELD is dropped (the item stays, the field becomes empty, a reason
``<field>:<code>`` is counted) when:

* a dose number (sets, reps, reps per side, steps, hold / transition / rest
  seconds, times per week) is not a whole number token of the evidence
  (``not_in_evidence``), or is outside the store's bounds (``out_of_range``);
* an instruction / mistake quote is not on the page (``not_on_page``);
* the frequency or the dose phrase is not on the page / in the evidence;
* the position, the equipment or the side is not said near the item
  (``not_spoken``);
* a text is too long for the store (``too_long``).

``body_region`` is set ONLY when the region the model heard is said near the
item and matches exactly one ``body_region`` label (sk / en, folded); it is
never guessed. Everything kept is ``unverified``: speech to text is never a
printed record (the store adds ``spoken_transcript``).

Pure functions, no I/O.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

from oncofiles import exercises, vocab
from oncofiles.curated import transcript
from oncofiles.curated.verifier import evidence_match, ws

VERIFIER_VERSION = 4  # 4: an unnamed exercise with a generic proposal (#1353 v5)
# 3: evidence of verbatim pieces joined by " ... " (#1353)
# 2: renamed speakers open a turn
# The offset names the turn where the evidence starts, or one shortly before
# it (the turn that introduced the exercise).
OFFSET_MAX_LEAD_S = 120
# The name may be said this long before the offset (an exercise is named,
# then explained).
NAME_NEAR_S = 60
# Evidence of several verbatim pieces joined by " ... " (v3): at most this
# many pieces, each at least this long, all within this many turns of the
# first piece's turn.
MAX_EVIDENCE_PIECES = 4
MIN_PIECE_CHARS = 12
MAX_PIECE_TURNS = 12

INT_FIELDS = tuple(exercises.INT_BOUNDS)  # sets, reps, reps_per_side, steps
SECONDS_FIELDS = tuple(exercises.SECONDS_BOUNDS)  # hold_s, transition_s, rest_s
NUMBER_FIELDS = (*INT_FIELDS, *SECONDS_FIELDS, "frequency_per_week")
QUOTE_FIELDS = ("instructions", "mistakes")
SPOKEN_TEXT_FIELDS = ("position", "equipment")

ITEM_DROP_REASONS = (
    "evidence_not_on_page",
    "evidence_not_located",
    "evidence_too_long",
    "evidence_too_many_pieces",
    "evidence_piece_too_short",
    "offset_not_a_turn",
    "offset_after_evidence",
    "offset_too_early",
    "name_not_spoken",
    "name_too_long",
)

# Side words (folded, matched as word prefixes): data, not layout. "both" is
# also said by naming a left AND a right side.
SIDE_WORDS: dict[str, tuple[str, ...]] = {
    "left": ("lav", "vlavo", "dolava", "left"),
    "right": ("prav", "vpravo", "doprava", "right"),
    "both": ("obe", "oboch", "kazdu stranu", "kazdej strane", "both", "each side"),
    "alternating": ("strieda", "altern"),
}

# A renamed speaker's label in a quote: one to four capitalised words and a
# colon right after a bracketed time (the model's view), or alone after a
# full time (the stored line).
_LABEL_WORDS = r"[^\W\d_a-z][\w.'-]*(?:[^\S\n]+[^\W\d_a-z][\w.'-]*){0,3}"
_MARKER_IN_QUOTE = re.compile(
    rf"\[\s*\d{{1,2}}:\d{{2}}(?::\d{{2}})?\s*\]\s*(?:(?i:speaker)\s+\d{{1,3}}\s*:|{_LABEL_WORDS}:)?"
    rf"|\d{{1,2}}:\d{{2}}:\d{{2}}[^\S\n]+{_LABEL_WORDS}[^\S\n]*(?=\n|$)"
    r"|(?i:speaker)\s+\d{1,3}\s+\d{1,2}:\d{2}(?::\d{2})?"
    r"|\d{1,2}:\d{2}(?::\d{2})?\s+(?i:speaker)\s+\d{1,3}"
    r"|(?<!\w)(?i:speaker)\s+\d{1,3}\s*:",
)
_SPEAKER_PREFIX = re.compile(r"Speaker\s+(\d{1,3})\s*:\s*", re.I)
_NUMBER = re.compile(r"(?<![\d.,])\d+(?:[.,]\d+)?(?![\d])")
_PIECE_SEPARATOR = re.compile(r"\s*(?:\.{3,}|\u2026)\s*")
_OFFSET = re.compile(r"^\s*\[?\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*\]?\s*$")


# ── the transcript, turn by turn ─────────────────────────────────────────


@dataclass(frozen=True)
class Turn:
    seconds: int | None  # None: lines before the first marker (a title)
    speaker: int | None
    text: str  # the spoken words, whitespace-normalised (``verifier.ws``)
    label: str | None = None  # a renamed speaker ("Jana"), never with ``speaker``


def parse_turns(page_text: str) -> list[Turn]:
    """The turns of one page; turns without words are left out. A renamed
    speaker's line (``00:01:15 Jana``) opens a turn only when its time does
    not go back (else it is spoken words of the turn before)."""
    turns: list[Turn] = []
    cur: tuple[int | None, int | None, str | None, list[str]] | None = None
    last_s = -1
    for line in (page_text or "").split("\n"):
        marker = transcript.parse_marker(line, named=True)
        if marker is not None and marker.label is not None and marker.seconds < last_s:
            marker = None
        if marker is not None:
            if cur is not None:
                turns.append(Turn(cur[0], cur[1], ws(" ".join(cur[3])), cur[2]))
            speaker, rest = marker.speaker, marker.rest
            labelled = _SPEAKER_PREFIX.match(rest) if speaker is None else None
            if labelled:  # "[00:01:15] Speaker 2: words" (``model_text``'s own shape)
                speaker, rest = int(labelled.group(1)), rest[labelled.end() :]
            cur = (marker.seconds, speaker, marker.label, [rest] if rest else [])
            last_s = max(last_s, marker.seconds)
            continue
        if cur is None:
            cur = (None, None, None, [])
        if line.strip():
            cur[3].append(line)
    if cur is not None:
        turns.append(Turn(cur[0], cur[1], ws(" ".join(cur[3])), cur[2]))
    return [t for t in turns if t.text]


def hms(seconds: int) -> str:
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def model_text(turns: list[Turn]) -> str:
    """What the model reads: one line per turn, ``[hh:mm:ss] Speaker N: words``
    or ``[hh:mm:ss] Jana: words`` for a renamed speaker (a line before the
    first marker as it is). A density split then never separates a time from
    its words, whatever line shape the app exported."""
    lines = []
    for t in turns:
        if t.seconds is None:
            lines.append(t.text)
        elif t.speaker is not None:
            lines.append(f"[{hms(t.seconds)}] Speaker {t.speaker}: {t.text}")
        elif t.label is not None:
            lines.append(f"[{hms(t.seconds)}] {t.label}: {t.text}")
        else:
            lines.append(f"[{hms(t.seconds)}] {t.text}")
    return "\n".join(lines)


def parse_offset(value: Any) -> int | None:
    """``hh:mm:ss`` / ``mm:ss`` (optionally in brackets) → seconds, else None."""
    if not isinstance(value, str):
        return None
    m = _OFFSET.match(value)
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(":")]
    if len(parts) == 2:
        parts = [0, *parts]
    h, mi, s = parts
    if mi >= 60 or s >= 60:
        return None
    return h * 3600 + mi * 60 + s


def clean_quote(text: Any) -> str:
    """A quote without the times and speaker labels the model may have copied."""
    if not isinstance(text, str):
        return ""
    return ws(_MARKER_IN_QUOTE.sub(" ", text))


def _bounded_positions(needle: str, hay: str) -> list[int]:
    """Start positions of ``needle`` in ``hay`` that cut no word or number."""
    out, start = [], 0
    while needle and (i := hay.find(needle, start)) != -1:
        start = i + 1
        j = i + len(needle)
        if needle[0].isalnum() and i > 0 and hay[i - 1].isalnum():
            continue
        if needle[-1].isalnum() and j < len(hay) and hay[j].isalnum():
            continue
        out.append(i)
    return out


def _words(text: str) -> str:
    """Folded text with a space at both ends, for whole-word containment."""
    return f" {exercises.fold(text)} "


class PageIndex:
    """One page of a transcript: its turns, the spoken words and where each
    turn starts in them."""

    def __init__(self, page_text: str):
        self.turns = parse_turns(page_text)
        self.speech = "\n".join(t.text for t in self.turns)
        self.flat = " ".join(t.text for t in self.turns)
        self.starts: list[int] = []
        pos = 0
        for t in self.turns:
            self.starts.append(pos)
            pos += len(t.text) + 1
        self.times = frozenset(t.seconds for t in self.turns if t.seconds is not None)

    def on_page(self, quote: str) -> bool:
        return bool(quote) and evidence_match(quote, self.speech) is not None

    def _turn_at(self, pos: int) -> int:
        i = 0
        for k, start in enumerate(self.starts):
            if start <= pos:
                i = k
        return i

    def locate(self, quote: str) -> list[tuple[int, int]]:
        """(first turn, last turn) of every place the quote is said."""
        return [
            (self._turn_at(i), self._turn_at(i + len(quote) - 1))
            for i in _bounded_positions(quote, self.flat)
        ]

    def start_time(self, turn: int) -> int | None:
        """The time of a turn: its own, else the nearest earlier one."""
        for k in range(turn, -1, -1):
            if self.turns[k].seconds is not None:
                return self.turns[k].seconds
        return None

    def window(self, lo_s: int, last_turn: int) -> str:
        """Folded words of the turns from time ``lo_s`` up to ``last_turn``."""
        parts = [
            t.text
            for k, t in enumerate(self.turns)
            if k <= last_turn and (self.start_time(k) or 0) >= lo_s
        ]
        return _words(" ".join(parts))


def split_pieces(evidence: str) -> list[str]:
    """The pieces of an evidence joined by " ... " (or an ellipsis); empty
    pieces (a leading or trailing "...") are left out."""
    return [p for p in (ws(x) for x in _PIECE_SEPARATOR.split(evidence or "")) if p]


def locate_pieces(index: PageIndex, pieces: list[str]) -> tuple[int, int] | None:
    """(first turn of the first piece, last turn of the last piece) when
    every piece is on the page, the pieces are said in this order (each
    after the previous one ends) and all lie within ``MAX_PIECE_TURNS`` turns
    of the first piece's turn; else None. For each place of the first piece
    the earliest later place of every next piece is taken (the tightest
    window from that start)."""
    if not pieces or not all(index.on_page(p) for p in pieces):
        return None
    positions = [_bounded_positions(p, index.flat) for p in pieces]
    for start in positions[0]:
        end = start + len(pieces[0])
        for piece, places in zip(pieces[1:], positions[1:], strict=True):
            nxt = next((i for i in places if i >= end), None)
            if nxt is None:
                break
            end = nxt + len(piece)
        else:
            first, last = index._turn_at(start), index._turn_at(end - 1)
            if last - first <= MAX_PIECE_TURNS:
                return first, last
    return None


@dataclass(frozen=True)
class SpokenEvidence:
    evidence: str  # the cleaned quote; pieces joined by " ... "
    pieces: list[str]  # one passage, or the verbatim pieces
    places: list[tuple[int, int]]  # (first turn, last turn) of each place it is said


def spoken_evidence(index: PageIndex, evidence: str) -> tuple[SpokenEvidence | None, str | None]:
    """Where a cleaned quote (``clean_quote``) is said: one verbatim passage
    of the spoken words, or up to ``MAX_EVIDENCE_PIECES`` verbatim pieces of
    nearby turns joined by " ... " (``split_pieces`` / ``locate_pieces``).
    ``(None, reason)`` when it is not: ``evidence_not_on_page`` (a paraphrase
    included), ``evidence_not_located``, ``evidence_too_many_pieces`` or
    ``evidence_piece_too_short``. Shared by the exercise verifier and the
    clinical verifier's transcript path (#1473)."""
    if index.on_page(evidence):
        places = index.locate(evidence)
        if not places:
            return None, "evidence_not_located"
        return SpokenEvidence(evidence, [evidence], places), None
    pieces = split_pieces(evidence)
    if len(pieces) < 2:
        return None, "evidence_not_on_page"
    if len(pieces) > MAX_EVIDENCE_PIECES:
        return None, "evidence_too_many_pieces"
    if any(len(p) < MIN_PIECE_CHARS for p in pieces):
        return None, "evidence_piece_too_short"
    span = locate_pieces(index, pieces)
    if span is None:
        return None, "evidence_not_on_page"
    return SpokenEvidence(" ... ".join(pieces), pieces, [span]), None


# ── the field rules ──────────────────────────────────────────────────────


def _numbers(text: str) -> set[float]:
    return {float(t.replace(",", ".")) for t in _NUMBER.findall(text or "")}


def _region_keys() -> dict[str, set[str]]:
    """Folded spellings of every ``body_region`` label (sk and en): the whole
    label, without its bracketed part, the bracketed part, and each part of a
    label joined by "a" / "and" / a comma."""
    out: dict[str, set[str]] = {}
    for code in exercises.BODY_REGIONS:
        keys: set[str] = set()
        for lang in ("sk", "en"):
            label = vocab.label("body_region", code, lang) or ""
            plain = re.sub(r"\([^)]*\)", " ", label)
            keys |= {exercises.fold(label), exercises.fold(plain)}
            keys |= {exercises.fold(m) for m in re.findall(r"\(([^)]*)\)", label)}
            keys |= {exercises.fold(p) for p in re.split(r",| a | and ", plain)}
        keys.discard("")
        out[code] = keys
    return out


def body_region_of(spoken: Any) -> str | None:
    """The ONE body region whose label is said in ``spoken`` (whole folded
    words); None for none or several. Never a guess."""
    if not isinstance(spoken, str) or not spoken.strip():
        return None
    said = _words(spoken)
    hits = {code for code, keys in _region_keys().items() if any(f" {k} " in said for k in keys)}
    return hits.pop() if len(hits) == 1 else None


def side_spoken(side: str, near: str) -> bool:
    """The side is said near the item (``near``: ``_words`` text)."""

    def said(code: str) -> bool:
        return any(f" {w}" in near for w in SIDE_WORDS[code])

    if side == "both":
        return said("both") or (said("left") and said("right"))
    return side in SIDE_WORDS and said(side)


def _check_field(name: str, value: Any) -> tuple[Any, str | None]:
    """The store's own checks of one field (``exercises.check_fields``)."""
    try:
        return exercises.check_fields({name: value})[name], None
    except exercises.ExerciseError as exc:
        return None, exc.code


@dataclass
class Verdict:
    item: dict | None
    dropped: Counter  # reason -> count (item reasons and "<field>:<code>")


def verify_item(cand: dict, *, index: PageIndex) -> Verdict:
    """Keep or drop one candidate (see the module docstring). The kept item
    holds only the store's fields plus ``evidence_pieces`` (1 for one
    passage), ``dose_as_spoken``,
    ``exercise_name_proposed``, ``page_number``, ``answer_source`` and
    ``dropped_fields``."""
    dropped: Counter = Counter()
    evidence = clean_quote(cand.get("evidence"))
    if len(evidence) > exercises.MAX_EVIDENCE:
        return Verdict(None, Counter({"evidence_too_long": 1}))
    offset = cand.get("offset_s")
    spoken, why = spoken_evidence(index, evidence)
    if spoken is None:
        return Verdict(None, Counter({why: 1}))
    evidence, pieces, places = spoken.evidence, spoken.pieces, spoken.places
    if offset not in index.times:
        return Verdict(None, Counter({"offset_not_a_turn": 1}))
    ok: list[tuple[int, int]] = []
    why = "offset_after_evidence"
    for first, last in places:
        start = index.start_time(first)
        if start is None or offset > start:
            continue
        # one passage: the offset may name the turn that introduced it;
        # pieces: the offset is the first piece's own turn.
        lead = OFFSET_MAX_LEAD_S if len(pieces) == 1 else 0
        if start - offset > lead:
            why = "offset_too_early"
            continue
        ok.append((first, last))
    if not ok:
        return Verdict(None, Counter({why: 1}))
    _first, last = ok[0]
    near = index.window(max(0, offset - NAME_NEAR_S), last)
    raw_name = cand.get("name_as_spoken")
    name_unspoken = False
    if raw_name:
        name, code = _check_field("name_as_spoken", raw_name)
        if code or not name:
            return Verdict(None, Counter({"name_too_long": 1}))
        folded = exercises.fold(name)
        if not folded or (
            not any(f" {folded} " in _words(p) for p in pieces) and f" {folded} " not in near
        ):
            return Verdict(None, Counter({"name_not_spoken": 1}))
    else:
        # v5: shown or dosed but never named: kept only with a generic
        # proposal, always unverified (``exercises.NAME_NOT_SPOKEN``)
        proposed_name, code = _check_field("name_as_spoken", cand.get("exercise_name_proposed"))
        if code or not proposed_name:
            return Verdict(None, Counter({"unnamed_without_proposal": 1}))
        name, name_unspoken = None, True

    item: dict = {"name_as_spoken": name, "evidence": evidence, "source_offset_s": float(offset)}
    item["name_unspoken"] = name_unspoken
    item["evidence_pieces"] = len(pieces)
    numbers = set().union(*(_numbers(p) for p in pieces))
    for field in NUMBER_FIELDS:
        value = cand.get(field)
        if value is None:
            item[field] = None
            continue
        if float(value) not in numbers:
            dropped[f"{field}:not_in_evidence"] += 1
            item[field] = None
            continue
        item[field], code = _check_field(field, value)
        if code:
            dropped[f"{field}:{code}"] += 1
    for field in QUOTE_FIELDS:
        kept = []
        for quote in cand.get(field) or []:
            q = clean_quote(quote)
            if not index.on_page(q):
                dropped[f"{field}:not_on_page"] += 1
            elif len(q) > exercises.MAX_QUOTE:
                dropped[f"{field}:too_long"] += 1
            else:
                kept.append(q)
        if len(kept) > exercises.MAX_QUOTES:
            dropped[f"{field}:too_many"] += len(kept) - exercises.MAX_QUOTES
            kept = kept[: exercises.MAX_QUOTES]
        item[field] = kept
    for field in SPOKEN_TEXT_FIELDS:
        value = clean_quote(cand.get(field)) or None
        if value is not None and f" {exercises.fold(value)} " not in near:
            dropped[f"{field}:not_spoken"] += 1
            value = None
        item[field], code = _check_field(field, value)
        if code:
            dropped[f"{field}:{code}"] += 1
    frequency = clean_quote(cand.get("frequency_spoken")) or None
    if frequency is not None and not index.on_page(frequency):
        dropped["frequency_text:not_on_page"] += 1
        frequency = None
    item["frequency_text"], code = _check_field("frequency_text", frequency)
    if code:
        dropped[f"frequency_text:{code}"] += 1
    dose = clean_quote(cand.get("dose_as_spoken")) or None
    if dose is not None and not any(_bounded_positions(dose, p) for p in pieces):
        dropped["dose_as_spoken:not_in_evidence"] += 1
        dose = None
    item["dose_as_spoken"] = dose[: exercises.MAX_TEXT] if dose else None
    side = cand.get("side")
    if side is not None and not (side in exercises.SIDES and side_spoken(side, near)):
        dropped["side:not_spoken"] += 1
        side = None
    item["side"] = side
    region_said = clean_quote(cand.get("body_region_spoken")) or None
    region = None
    if region_said is not None:
        if f" {exercises.fold(region_said)} " not in near:
            dropped["body_region:not_spoken"] += 1
        else:
            region = body_region_of(region_said)
            if region is None:
                dropped["body_region:no_single_label"] += 1
    item["body_region"] = region
    proposed, code = _check_field("name_as_spoken", cand.get("exercise_name_proposed"))
    item["exercise_name_proposed"] = None if code else proposed
    item["page_number"] = cand.get("page_number")
    item["answer_source"] = cand.get("answer_source")
    item["dropped_fields"] = sorted(dropped)
    if name_unspoken and not (
        item["instructions"] or item.get("position") or item.get("equipment")
    ):
        # an unnamed item must show a demonstration that was said: a cue
        # quoted on the page, or a position / equipment spoken near it.
        # Chatter with a number in it never becomes an exercise.
        return Verdict(None, Counter({"unnamed_without_demonstration": 1}))
    return Verdict(item, dropped)
