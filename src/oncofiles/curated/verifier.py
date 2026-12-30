"""Generic deterministic verifier for model-extracted facts (#714).

The model (``curated.llm_extract``) says what is printed; this module decides
trust. It has NO layout knowledge — no table columns, no lab-specific line
formats. A candidate becomes ``machine`` only when all of these hold:

* its evidence line occurs verbatim on the page (whitespace normalised only);
* the label, the unit and the value's digits occur inside that evidence (the
  value outside the label and outside the printed reference range, so
  "CA 19-9" never yields 19 and a range bound never passes as the value);
* its date is printed on the page (``reread_verify.date_printed``) and is not
  a birth date (README contract / patient context); the model's
  ``date_evidence`` (the printed text it took the date from) is on the page
  and contains that date (#933). Without a date of its own the fact keeps
  the document date as ``occurred_at`` but stays unverified with
  ``date_unknown``, as the rule parser does for a value quoted without its
  own date; so does a ``date_role == "report"`` date on a document that is
  not a lab sheet (a report or visit date is not a draw date). A printed date RANGE
  ("3.5.2027 - 9.5.2027:") dates the fact at the range END
  (``date_source=printed_range``, both ends kept, #726) only when that very
  range is printed on the page; harmless decoration of the model's answer
  (surrounding spaces, a trailing ``:`` ``.`` ``,``, any dash) is tolerated,
  its meaning never (#826);
* the label maps to a code through the DB vocabulary (``fact_codes`` aliases
  via ``facts_rules.Vocabulary``: data, not layout rules);
* the unit converts to the code's canonical unit (``fact_codes`` data) and the
  value is plausible for the code.

Anything else stays ``unverified`` with reason codes. The output has the same
shape as ``facts_rules`` facts, so the two can be compared key by key.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date

from oncofiles.curated import roman_month
from oncofiles.curated.facts_rules import (
    _ABSOLUTE_LABEL,
    _DIFFERENTIAL,
    _UNIT_HINT,
    Vocabulary,
    _flag,
    _num,
    _unit_key,
    _upper_from_text,
    norm_label,
    plausible_range,
)
from oncofiles.curated.reocr import _DATE_TOKEN, _date_key
from oncofiles.curated.reread_verify import date_printed

# v2 (#826): a printed date range is parsed (dated at its end, both ends must
# be printed on the page as that range); trailing ":" "." "," on a date.
# v3 (#833): filler dots between a label and its value ("Glukóza .....5.2")
# count as whitespace when the value is looked up in the evidence, unless
# the run of dots directly follows a digit; a "…" after a digit now blocks
# the value like a "." does. Lab values only: the clinical verifier is not
# changed.
# v4 (#814): generic label normalisation before the vocabulary lookup
# (``label_keys``): a leading accreditation marker "* " is dropped, a
# bracketed abbreviation ("Hemoglobín [HGB]") is tried as its own key and the
# label without it as another, and the dash after a specimen prefix (U-SED,
# S-, P-, B-) is normalised ("U-SED-X" == "U-SED - X" == "USED - X"). Labels
# that are section headers (``is_section_header``) are not tests. The exact
# label is always tried first, so a label that mapped before maps the same.
# Also v4 (maintainer decision 2026-11-17): a date "dd.mm.yy" is read with a
# 4-digit year only when that day and month is printed on the page, or is the
# document date, with a year ending in "yy" (``anchor_two_digit_year``,
# metadata ``year_anchored``); otherwise it stays ``date_unparsed``.
# v5 (#933): every date is tied to its result. ``date_evidence`` (the printed
# text the model took the date from) must be on the page and contain the
# chosen date, else ``date_evidence_mismatch``. A fact with no date of its
# own (document date) gets ``date_unknown`` instead of passing as machine, and
# so does a ``date_role == "report"`` date on a non-lab-sheet document
# (``is_report_category``), as the rule path treats report-quoted values.
# v6 (#812): evidence quoted from a markdown table row is found with table
# syntax ("|", rule lines, "<br>") as whitespace on page and evidence alike,
# inside ONE row only (``evidence_match``, metadata ``evidence_match:
# table_row``); no quote crosses two table rows, and a quote must start and
# end on a word / number boundary ("HGB 135" is not in "HGB 1350"). Every
# other rule (tokens inside the evidence, dates, birth date) is unchanged.
# v7 (#1168): a date printed with a Roman-numeral month ("21.XI.2031",
# "3. IV. 2032", "12.vii.33") reads exactly like its numeric month
# (``roman_month.normalise``) in every date check: the model's date, the page,
# the date evidence, ranges and the two-digit-year anchoring. No other change.
# v8 (#1248): key/value forms. A form prints each field on its own line
# ("Názov: …", "Jednotka: …", "Výsledok: …"), so no single line holds the
# label and the value. A quote made of whole ``Key: value`` lines of ONE block
# (``kv_block``: at most ``KV_BLOCK_MAX_LINES`` consecutive key/value lines,
# no blank or other line between them, no key twice, so never two records) is
# found as ``evidence_match: kv_block``; lines of the block may be left out.
# Like a table row (#812), an exact quote never crosses the break between two
# key/value lines, so every such quote is judged by the block rules. Inside a
# block the value must open a field ("Výsledok: 0,99 ug/l"), so a number of
# another field ("LOINC: 2857-1") never passes as the value, and every number
# of the reference range must be printed on the page (``ref_not_on_page``).
# A date with seconds ("17. 3. 2027 14:11:55") parses like one without. A
# ``LOINC: <code>`` printed in the evidence maps the item to the ``fact_codes``
# row with that LOINC when the label maps to nothing (metadata ``code_source:
# loinc``), and contradicting the label's code is ``loinc_mismatch``. Every
# other rule is unchanged; the clinical verifier is not changed.
# v9 (#1248, #814): national lab item labels. A label of the form
# ``<analyte>_<specimen>[ Qn|Ql[ <method>]]`` ("Xyz_S/P Qn IA") is also looked
# up as ``<analyte>`` alone (``label_keys``, ``_NATIONAL_ITEM``). Specimens are
# a fixed generic list, the method one short upper-case token, so a label with
# an underscore of another shape is looked up exactly as before. A printed
# LOINC no code carries never blocks the label's own mapping (unchanged rule,
# now pinned by tests). Every other rule is unchanged.
# v10 (#1362): power-of-ten units. The shared unit key
# (``facts_rules._unit_key``) reads "x10^9/l", "10*9/l", "10**9/l", "10E 9/l",
# "10⁹/l" and "10¹²/l" (any case, a leading "x" / "×") as the canonical
# "10^N/l", so such a value converts instead of ``unit_unconvertible``. ASCII
# exponent digits need a separator ("109/l" stays its own unit); every other
# unit is unchanged.
# v11 (#1426): multi-day / multi-column tables. When the evidence is one row
# of a table (a markdown row, or a line of whitespace-separated cells) and a
# header line above it in the same table prints two or more dates, each a
# whole cell, side by side, the value must sit in the row cell at the index of the item's
# date in that header (``column_check``), else ``column_mismatch``. Any
# ambiguity (cell counts differ, no such header, a date printed twice, the
# evidence on several lines) adds no reason. Every other rule is unchanged.
# v12 (#1495, maintainer decision 2026-12-18): a transcript value said in
# words. The local model writes the number as digits ("value") and copies the
# words it heard ("value_as_said"); when the digits are not in the evidence but
# those words are (whole words, case-insensitive), the value is kept as a
# number with ``value_as_spoken`` + ``value_source: spoken_words`` in the
# metadata. No number-word list in code: the reading is the model's, and the
# fact keeps ``spoken_transcript`` (never machine). Printed pages unchanged.
# v13: a word result ("negat") under a blood test's label is another specimen's
# qualitative result (a urine strip prints "Leukocyty negat"): the label's code
# is a measured quantity, so the result keeps no code (``qualitative_value``)
# and is never stored as that quantity. Codes of the urine side (U_*) and codes
# without a unit are unchanged. Also ``pair_incomplete`` (``mark_pairs``).
VERIFIER_VERSION = 13

# Document categories that ARE lab sheets: their printed report / issue date
# is the result's date as the lab states it. On every other known category
# (reports, discharges, chemo sheets, imaging, ...) a result quoted with only
# the report or visit date has no draw date of its own (#933, #661).
LAB_SHEET_CATEGORIES = frozenset({"labs"})


def is_report_category(category: str | None) -> bool:
    """A known document category that is not a lab sheet. Unknown (None) is
    not: without a category nothing is assumed about the document."""
    return bool(category) and category not in LAB_SHEET_CATEGORIES


# Facts parsed from LM Studio's ``reasoning_content`` channel (content empty)
# are NEVER machine (infra rule, #714): ``verify`` always adds this reason,
# and any future write path MUST store such facts as unverified with it.
REASONING_CHANNEL_REASON = "llm_reasoning_channel"
REASONING_CHANNEL_NEVER_MACHINE = True


def from_reasoning_channel(fact_or_candidate: dict) -> bool:
    """True for a candidate or fact that came from the reasoning channel."""
    meta = fact_or_candidate.get("metadata") or {}
    source = fact_or_candidate.get("answer_source") or meta.get("answer_source")
    return source == "reasoning"


# Text-only extraction from the STORED sidecar text is not an independent
# source (design rule on #714): when that text is a Cowork-era transcription
# (non-local sidecar → ``cowork_ocr``), or the stored counterpart of a fact
# carries ``cowork_ocr`` / ``ocr_uncertain`` / ``handwritten``, the LLM read
# the same unreliable text the rule parser read. Such facts keep those reasons
# and stay unverified; the LLM text path never upgrades them to machine and
# never removes those reasons. Agreement there is a parser cross-check only.
# Independent confirmation needs a new read of the source (#678 re-read).
# ``spoken_transcript``: the text of a recorded visit (speech to text, a
# curated ``Transcript``), never a printed record; no re-read confirms it.
TEXT_PATH_NEVER_UPGRADES_TRANSCRIPTION_REASONS = True
# ``typed_text``: a typed note (``.md`` / ``.txt``), never printed by a lab or
# a hospital (#1554, behind CURATED_TYPED_TEXT_UNVERIFIED).
TRANSCRIPTION_REASONS = frozenset({"cowork_ocr", "ocr_uncertain", "handwritten",
                                   "spoken_transcript", "typed_text"})  # fmt: skip


def stored_reasons(row: dict) -> list[str]:
    """``unverified_reasons`` of a stored fact row (parsed ``meta`` or ``metadata_json``)."""
    meta = row.get("meta")
    if meta is None:
        try:
            meta = json.loads(row.get("metadata_json") or "{}")
        except ValueError:
            meta = {}
    return list((meta or {}).get("unverified_reasons") or [])


def _match_key(f: dict) -> tuple:
    return (f.get("code"), (f.get("occurred_at") or "")[:10], f.get("value_canonical"))


def inherit_transcription_reasons(facts: list[dict], stored_rows: list[dict]) -> list[dict]:
    """Copy the transcription reasons of a matching stored fact (same code,
    day and value) onto the LLM fact; such a fact becomes unverified. Only
    ever ADDS reasons. Returns ``facts`` (changed in place)."""
    if not TEXT_PATH_NEVER_UPGRADES_TRANSCRIPTION_REASONS:
        return facts
    inherited: dict[tuple, set[str]] = {}
    for r in stored_rows:
        hits = TRANSCRIPTION_REASONS.intersection(stored_reasons(r))
        if hits and r.get("code"):
            inherited.setdefault(_match_key(r), set()).update(hits)
    for f in facts:
        hits = inherited.get(_match_key(f))
        if not hits:
            continue
        meta = f.setdefault("metadata", {})
        reasons = list(meta.get("unverified_reasons") or [])
        reasons += sorted(h for h in hits if h not in reasons)
        meta["unverified_reasons"] = reasons
        meta["inherited_from_stored"] = sorted(hits)
        f["verification"] = "unverified"
    return facts


def reason_for_page(source_reason: str | None, reason_pages, page) -> str | None:
    """The document's source reason for one page: every page when
    ``reason_pages`` is None (the reason covers the whole sidecar), else only
    the listed pages (``handwritten_pages`` of a sidecar)."""
    if source_reason is None or reason_pages is None:
        return source_reason
    try:
        return source_reason if int(page) in {int(p) for p in reason_pages} else None
    except (TypeError, ValueError):
        return source_reason  # an unreadable page number keeps the reason (fail closed)


def transcription_pages(stored_rows: list[dict], source_reason: str | None,
                        pages, reason_pages=None) -> set[int]:  # fmt: skip
    """Pages whose text is a transcription: every page when the sidecar
    itself is (``source_reason``; only ``reason_pages`` when given), else
    pages holding a stored fact with a transcription reason."""
    if source_reason in TRANSCRIPTION_REASONS:
        if reason_pages is not None:
            listed = {int(p) for p in pages if reason_for_page(source_reason, reason_pages, p)}
            return listed | {
                int(r.get("page_number") or 1)
                for r in stored_rows
                if TRANSCRIPTION_REASONS.intersection(stored_reasons(r))
            }
        return {int(p) for p in pages}
    return {
        int(r.get("page_number") or 1)
        for r in stored_rows
        if TRANSCRIPTION_REASONS.intersection(stored_reasons(r))
    }


class NoBirthDateError(RuntimeError):
    """A write of model-extracted facts was attempted without a known DOB."""


def require_dob_for_write(birth_dates) -> None:
    """MUST be called by every future write path for LLM-extracted facts
    (#714 Phase 2b). Without a known birth date the ``birth_date`` guard is
    inactive, so a DOB printed in a header could be stored as a result date:
    the write is refused. The shadow preview (Phase 2a) writes nothing and
    only reports ``birth_date_guard: inactive_no_dob``."""
    if not birth_dates:
        raise NoBirthDateError("no birth date known for this patient: refusing to store facts")


REASONS = (
    "evidence_not_found",  # the evidence line is not on the page
    "label_not_in_evidence",
    "value_not_in_evidence",  # value digits (outside label / ref range) not in the evidence
    "comparator_not_in_evidence",
    "unit_not_in_evidence",
    "date_not_printed",  # the model's date is not printed on this page
    "date_unparsed",
    "date_missing",  # no model date and no document date
    "date_unknown",  # no date of its own, or a report date on a report (#933)
    "date_evidence_mismatch",  # date_evidence not on the page / lacks the date (#933)
    "birth_date",
    "label_unmapped",  # no fact_codes alias matches; review list → add an alias (data)
    "label_fuzzy",  # matched with one typo only
    "unit_unconvertible",  # no conversion to the canonical unit in fact_codes
    "implausible",
    "ocr_uncertain",  # "[?]" in the evidence
    "llm_reasoning_channel",  # parsed from reasoning_content: never machine
    "ref_not_on_page",  # a key/value block's reference range is not printed (#1248)
    "loinc_mismatch",  # the printed LOINC names another code than the label (#1248)
    "qualitative_value",  # a word result under a measured quantity's label (v13)
    "pair_incomplete",  # "a .. b" printed, but not both values returned (v17)
    "column_mismatch",  # a multi-day table: the value is not in its date's column (#1426)
)

_NUMERIC = re.compile(r"-?\d+(?:[.,]\d+)?")
_RANGE = re.compile(r"^\s*(-?\d+(?:[.,]\d+)?)\s*[-–]\s*(-?\d+(?:[.,]\d+)?)\s*$")
_DMY = re.compile(r"^\s*(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})(?:[\s,]+(\d{1,2}):(\d{2}))?\s*$")
# the same with optional seconds after the minutes (lab verifier only, #1248)
_DMY_S = re.compile(
    r"^\s*(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})(?:[\s,]+(\d{1,2}):(\d{2})(?::\d{2})?)?\s*$"
)
_YMD = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})(?:[T\s](\d{2}):(\d{2}))?\s*$")
_HIGH = {"H", "HH", "↑", "▲"}
_LOW = {"L", "LL", "↓", "▼"}


def ws(s: str | None) -> str:
    """Whitespace normalisation (and Unicode NFC) — the only normalisation."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s or "")).strip()


# Evidence quoted from a markdown table (#812). The OCR text of a table row
# is "| HGB | 135 | g/l |" with any padding; a model quotes it as "HGB 135
# g/l", "|HGB|135|" or with other padding. Table syntax carries no meaning, so
# ``table_ws`` treats a cell separator "|", a rule line ("|---|:--|") and a
# "<br>" inside a cell as whitespace, on the page and on the evidence alike.
# Generic: no layout, label or value knowledge. The relaxed match runs only
# inside ONE table row (``table_rows``), so it can never join a label of one
# row with a value of another; a row whose cell wraps onto the next text lines
# (a line that does not end with "|") is one row up to its closing "|".
_RULE_LINE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_BR = re.compile(r"<br\s*/?>", re.I)
_ROW_WRAP_MAX = 4  # continuation lines of one wrapped row, at most
# the line break between two table rows: a quote never crosses it (#812)
_ROW_BREAK = re.compile(r"(?<=\|)[ \t]*\n(?=[ \t]*\|)")


def table_ws(s: str | None) -> str:
    """``ws`` with table syntax as whitespace: "|" separators, "<br>" and
    rule lines (``|---|``) carry no text."""
    lines = [x for x in (s or "").split("\n") if not _RULE_LINE.match(x)]
    return ws(_BR.sub(" ", "\n".join(lines)).replace("|", " "))


def table_rows(page_text: str | None) -> list[str]:
    """Every markdown table row of the page as one ``table_ws`` string. A row
    starts on a line beginning with "|"; when it does not end with "|" its
    cell wrapped, and the next lines (not starting a row of their own) belong
    to it until one ends with "|"."""
    lines = (page_text or "").split("\n")
    rows: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line.startswith("|") or _RULE_LINE.match(line):
            continue
        parts = [line]
        extra = 0
        while not parts[-1].endswith("|") and i < len(lines) and extra < _ROW_WRAP_MAX:
            nxt = lines[i].strip()
            if not nxt or nxt.startswith("|"):
                break
            parts.append(nxt)
            i += 1
            extra += 1
        rows.append(table_ws("\n".join(parts)))
    return rows


def _bounded_in(needle: str, hay: str) -> bool:
    """``needle`` occurs in ``hay`` and neither end cuts a word or a number:
    "HGB 135" is not in "HGB 1350" nor in "HGB 135,5" (#812)."""
    if not needle:
        return False
    start = 0
    while (i := hay.find(needle, start)) != -1:
        j = i + len(needle)
        start = i + 1
        if needle[0].isalnum() and i > 0 and hay[i - 1].isalnum():
            continue
        if needle[0].isdigit() and i > 1 and hay[i - 1] in ".," and hay[i - 2].isdigit():
            continue
        if needle[-1].isalnum() and j < len(hay) and hay[j].isalnum():
            continue
        if (needle[-1].isdigit() and j + 1 < len(hay) and hay[j] in ".,"
                and hay[j + 1].isdigit()):  # fmt: skip
            continue
        return True
    return False


# Key/value forms (#1248). Generic shape only: a line "Key: value" whose key
# starts with a letter, holds no ":" or "|" and is short, with a non-empty
# value. Never a field name, a form or a source.
KV_BLOCK_MAX_LINES = 8
_KV_LINE = re.compile(r"^(?=[^\W\d_])([^:|]{1,40}?)\s*:\s*(\S.*)$")
_SEAL = "\x00"  # a mark no quote can contain


def kv_field(line: str | None) -> tuple[str, str] | None:
    """(key, value) of a ``Key: value`` line, or None."""
    m = _KV_LINE.match(ws(line))
    return (m.group(1).strip(), m.group(2)) if m else None


def _kv_sealed(page_text: str) -> str:
    """``page_text`` with a seal between two key/value lines that only blank
    lines separate: an exact quote never crosses from one field to the next
    (such a quote is judged by ``kv_block``)."""
    out: list[str] = []
    prev_kv = False
    for line in page_text.split("\n"):
        if line.strip():
            is_kv = kv_field(line) is not None
            if prev_kv and is_kv:
                out.append(_SEAL)
            prev_kv = is_kv
        out.append(line)
    return "\n".join(out)


def kv_block(evidence: str | None, page_text: str | None) -> list[str] | None:
    """The page lines an evidence quote is made of, when it is two or more
    whole key/value lines of ONE block, in page order (lines in between may be
    left out), else None. A block is at most ``KV_BLOCK_MAX_LINES``
    consecutive key/value lines: a blank line, any other line or a key seen
    before (a second record) ends it."""
    needle = ws(evidence)
    if not needle:
        return None
    lines = [ws(x) for x in (page_text or "").split("\n")]
    fields = [kv_field(x) if x else None for x in lines]
    for s, first in enumerate(lines):
        if fields[s] is None or not needle.startswith(first):
            continue
        keys: set[str] = set()
        lim = s
        for e in range(s, min(len(lines), s + KV_BLOCK_MAX_LINES)):
            field = fields[e]
            if field is None or field[0].casefold() in keys:
                break
            keys.add(field[0].casefold())
            lim = e
        if hit := _kv_pick(needle, lines, len(first), s, lim, [first]):
            return hit
    return None


def _kv_pick(
    needle: str, lines: list[str], pos: int, last: int, lim: int, chosen: list[str]
) -> list[str] | None:
    """Lines after ``last`` (up to ``lim``) that, joined by single spaces,
    spell the rest of ``needle`` from ``pos``; at least two lines in all."""
    if pos == len(needle):
        return chosen if len(chosen) > 1 else None
    if needle[pos] != " ":
        return None
    for j in range(last + 1, lim + 1):
        if needle.startswith(lines[j], pos + 1):
            hit = _kv_pick(needle, lines, pos + 1 + len(lines[j]), j, lim, [*chosen, lines[j]])
            if hit:
                return hit
    return None


def evidence_match(evidence: str | None, page_text: str | None, *, kv: bool = False) -> str | None:
    """Where the evidence is printed on the page: ``"exact"`` (whitespace
    normalised, as before #812, but never across two table rows),
    ``"table_row"`` (inside one markdown table
    row once table syntax is whitespace on both sides) or None. Both paths
    require the quote to start and end on a word / number boundary.
    ``kv`` (lab verifier, #1248): an exact quote never crosses the break
    between two key/value lines, and ``"kv_block"`` is a quote of whole
    key/value lines of one block (``kv_block``). Off by default: the clinical
    verifier shares this helper and is unchanged."""
    needle = ws(evidence)
    if not needle:
        return None
    page = _kv_sealed(page_text or "") if kv else page_text or ""
    if _bounded_in(needle, ws(_ROW_BREAK.sub(" \x00 ", page))):
        return "exact"
    flat = table_ws(evidence)
    if flat and any(_bounded_in(flat, row) for row in table_rows(page_text)):
        return "table_row"
    if kv and kv_block(evidence, page_text):
        return "kv_block"
    return None


# Multi-day / multi-column tables (#1426). A table prints one column per
# sampling day: a header line holds the dates, each a whole cell, and each row
# holds one value per date. Generic shape only (cells and dates), never a
# layout: cells are "|"-separated on a markdown row, else separated by a tab
# or by two or more spaces, counted the same way on the row and the header.
COLUMN_HEADER_MAX_LINES_UP = 40  # how far above the row its header is looked for
_WS_CELLS = re.compile(r"\t+|\s{2,}")
_NUMERIC_CELL = re.compile(r"^(?:<=|>=|<|>)?\s*-?\d+(?:[.,]\d+)?(?:\s*(?:HH|LL|H|L|[↑↓▲▼*]+))?$")


def _pipe_cells(line: str) -> list[str] | None:
    """The cells of a markdown table row, or None (not a row, or a rule line)."""
    s = line.strip()
    if not s.startswith("|") or _RULE_LINE.match(s):
        return None
    body = s[1:-1] if s.endswith("|") and len(s) > 1 else s[1:]
    return [ws(_BR.sub(" ", c)) for c in body.split("|")]


def _ws_cells(line: str) -> list[str]:
    return [c for c in _WS_CELLS.split(line.strip()) if c]


def _cell_day(cell: str) -> str | None:
    """The ISO day of a cell that is a whole printed date (time allowed)."""
    when = parse_printed_date(undecorate_date(cell), seconds=True)
    return when[:10] if when else None


def _header_days(cells: list[str]) -> list[tuple[int, str]]:
    return [(k, d) for k, c in enumerate(cells) if (d := _cell_day(c))]


def column_check(evidence: str | None, value: str | None, day: str | None,
                 page_text: str | None) -> bool | None:  # fmt: skip
    """Is ``value`` in the column of ``day`` (#1426)? True / False when the
    evidence is ONE row of a table whose header line (above it, in the same
    table) prints two or more distinct dates as whole, adjacent cells and has
    as many cells as the row; None (no opinion) for anything else: not a table row,
    no such header, the evidence on several lines, cell counts that differ, a
    date printed twice in the header. A day that is none of the header's
    dates is False: the row's values belong to its column dates."""
    needle = table_ws(evidence)
    if not needle or not value or not day:
        return None
    lines = (page_text or "").split("\n")
    hits = [i for i, line in enumerate(lines) if _bounded_in(needle, table_ws(line))]
    if len(hits) != 1:
        return None
    row_at = hits[0]
    pipe = _pipe_cells(lines[row_at])
    if pipe is not None:
        cells = pipe
    else:
        cells = _ws_cells(lines[row_at])
        if len(cells) < 3 or sum(bool(_NUMERIC_CELL.match(c)) for c in cells) < 2:
            return None
    if len(_header_days(cells)) >= 2:
        return None  # the evidence is a header line itself
    header: list[str] | None = None
    for j in range(row_at - 1, max(-1, row_at - 1 - COLUMN_HEADER_MAX_LINES_UP), -1):
        line = lines[j]
        if pipe is not None:
            if _RULE_LINE.match(line.strip()) and line.strip():
                continue
            above = _pipe_cells(line)
            if above is None:
                break  # the table ended: its header is not above
        else:
            if line.strip().startswith("|"):
                break
            above = _ws_cells(line)
        if len(_header_days(above)) >= 2:
            header = above
            break
    if header is None or len(header) != len(cells):
        return None
    days = _header_days(header)
    if len({d for _, d in days}) != len(days):
        return None
    if [k for k, _ in days] != list(range(days[0][0], days[0][0] + len(days))):
        return None  # date cells apart ("Odber | 3.5. | Prijaté | 4.5."): no day columns
    column = next((k for k, d in days if d == day[:10]), None)
    if column is None:
        return False
    return bool(_value_pattern(value, ellipsis_blocks=True).search(cells[column]))


# Decoration of a model's date answer that carries no meaning (#826): the
# colon of a header line ("3.5.2027 - 9.5.2027:"), a sentence dot or comma.
_DATE_TRAIL = re.compile(r"[\s:.,]+$")
_DASH = "[-\u2013\u2014]"  # hyphen, en dash, em dash
_DM = r"(\d{1,2})\.\s?(\d{1,2})\."
_RANGE_BODY = rf"{_DM}(?:\s?(\d{{4}}))?\s*{_DASH}\s*{_DM}\s?(\d{{4}})"
_DATE_RANGE = re.compile(rf"^{_RANGE_BODY}$")
_DATE_RANGE_ON_PAGE = re.compile(rf"(?<![\d.]){_RANGE_BODY}(?!\d)")


def undecorate_date(s: str | None) -> str:
    """``s`` without surrounding whitespace and without a trailing ``:``,
    ``.`` or ``,`` — the shape of the answer only, never its digits."""
    return _DATE_TRAIL.sub("", (s or "").strip())


def _range_key(m: re.Match) -> tuple[str, str]:
    """(start, end) of a range match as ``reocr._date_key`` keys — the date
    normalisation of the re-OCR loss guard (#804). A start printed without a
    year keeps that partial form ("3.5."), so only the same form matches."""
    d0, m0, y0, d1, m1, y1 = m.groups()
    return _date_key(f"{d0}.{m0}.{y0 or ''}"), _date_key(f"{d1}.{m1}.{y1}")


def parse_printed_range(s: str | None) -> tuple[str, str, tuple[str, str]] | None:
    """'3.5.2027 - 9.5.2027', '3.5.–9.5.2027' → (start ISO, end ISO, key).

    Both ends are full day.month dates; only the START may lack its year,
    which is then the year of the end printed in the same range. No 2-digit
    years, no day-only start, no swapped or reversed ends: anything else is
    not a range (``None``). ``key`` is what ``range_printed`` looks for."""
    m = _DATE_RANGE.match(roman_month.normalise(undecorate_date(s)))
    if not m:
        return None
    d0, m0, y0, d1, m1, y1 = m.groups()
    try:
        start = date(int(y0 or y1), int(m0), int(d0))
        end = date(int(y1), int(m1), int(d1))
    except ValueError:
        return None
    if start > end:
        return None
    return start.isoformat(), end.isoformat(), _range_key(m)


def range_printed(key: tuple[str, str], page_text: str) -> bool:
    """Is this very range printed on the page: both ends, in this order,
    joined by a dash, the start with or without its year exactly as in
    ``key``? Two dates that merely both occur on the page are not a range."""
    page = roman_month.normalise(page_text)
    return any(_range_key(m) == key for m in _DATE_RANGE_ON_PAGE.finditer(page))


def date_exactly_printed(day: str, page_text: str) -> bool:
    """Is ``day`` (ISO) printed on the page with its full year? Compared by
    ``reocr._date_key`` (#804): no 2-digit year, no bare day.month."""
    y, mo, d = day[:10].split("-")
    key = f"{int(d)}.{int(mo)}.{y}"
    page = roman_month.normalise(page_text)
    return any(_date_key(t.group(0)) == key for t in _DATE_TOKEN.finditer(page))


def date_evidence_holds(
    printed: str | None,
    date_evidence: str | None,
    page_text: str,
    *,
    day: str | None = None,
    range_key: tuple[str, str] | None = None,
) -> bool:
    """Is the model's ``date_evidence`` printed on the page (whitespace
    normalised, as the evidence) and does it contain the chosen date (#933)?
    "Contains" is the date as the model gave it (without the decoration
    ``undecorate_date`` drops), or the same date read by the checks the page
    itself gets: ``range_printed`` for a range (``range_key``),
    ``reread_verify.date_printed`` for a single ``day`` — so "5.3.2027"
    holds in "Odber: 05.03.2027". A missing ``date_evidence`` does not hold:
    the date is not tied to anything printed. Generic: no layout rule, only
    "on the page" and "contains"."""
    evidence = ws(date_evidence)
    chosen = ws(undecorate_date(printed))
    if not evidence or not chosen or evidence not in ws(page_text):
        return False
    if chosen.lower() in evidence.lower():
        return True
    if range_key is not None:
        return range_printed(range_key, evidence)
    return bool(day) and date_printed(day[:10], evidence)


def parse_printed_date(s: str | None, *, seconds: bool = False) -> str | None:
    """'5.3.2027', '05.03.2027 07:40', '2027-03-05' → ISO date[Thh:mm].
    ``seconds`` (lab verifier, #1248): '17. 3. 2027 14:11:55' too (the seconds
    are dropped); off for the clinical verifier, which is unchanged."""
    if not s:
        return None
    s = roman_month.normalise(s)  # #1168: "5.III.2027" is "5.3.2027"
    m = (_DMY_S if seconds else _DMY).match(s)
    if m:
        d, mo, y, h, mi = m.groups()
    elif m := _YMD.match(s):
        y, mo, d, h, mi = m.groups()
    else:
        return None
    try:
        out = date(int(y), int(mo), int(d)).isoformat()
    except ValueError:
        return None
    if h is not None and int(h) < 24 and int(mi) < 60:
        return f"{out}T{int(h):02d}:{mi}"
    return out


_DMY2 = re.compile(r"^\s*(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{2})(?:[\s,]+(\d{1,2}):(\d{2}))?\s*$")
_DMY4_ON_PAGE = re.compile(r"(?<![\d.])(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})(?!\d)")
_YMD_ON_PAGE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")


def anchor_two_digit_year(
    s: str | None, page_text: str, document_date: str | None
) -> tuple[str, str] | None:
    """(ISO date[Thh:mm], anchor) for a 2-digit-year date ``dd.mm.yy[ hh:mm]``,
    or None. The century is never guessed: the same day and month must be
    printed on the page with a 4-digit year ending in ``yy`` (anchor
    ``page``), or be the document's date with such a year (``document``).
    Two anchors with different years (2027 and 2127) → None, so the caller
    keeps ``date_unparsed``. A page anchor wins over the document date only
    when both name the same year."""
    m = _DMY2.match(roman_month.normalise(s))
    if not m:
        return None
    page_text = roman_month.normalise(page_text)
    d, mo, yy, h, mi = (int(g) if g is not None else None for g in m.groups())
    page_years = {
        int(y) for dd, mm, y in _DMY4_ON_PAGE.findall(page_text or "")
        if int(dd) == d and int(mm) == mo and int(y) % 100 == yy
    } | {
        int(y) for y, mm, dd in _YMD_ON_PAGE.findall(page_text or "")
        if int(dd) == d and int(mm) == mo and int(y) % 100 == yy
    }  # fmt: skip
    doc_years = set()
    if dm := _YMD_ON_PAGE.match((document_date or "")[:10]):
        y, mm, dd = (int(g) for g in dm.groups())
        if dd == d and mm == mo and y % 100 == yy:
            doc_years.add(y)
    years = page_years | doc_years
    if len(years) != 1:
        return None
    year = years.pop()
    try:
        out = date(year, mo, d).isoformat()
    except ValueError:
        return None
    if h is not None and h < 24 and mi < 60:
        out = f"{out}T{h:02d}:{mi:02d}"
    return out, "page" if year in page_years else "document"


def _value_pattern(value: str, *, ellipsis_blocks: bool = False) -> re.Pattern:
    """``ellipsis_blocks`` (lab verifier, #833): a "…" right before the number
    blocks like a "."; after ``blank_dot_leaders`` the only "…" left is one
    that follows a digit ("3…4.71"). Off by default: the clinical verifier
    shares this pattern and is unchanged."""
    v = value.strip()
    if _NUMERIC.fullmatch(v):
        whole, _, frac = v.replace(",", ".").partition(".")
        body = re.escape(whole) + (rf"[.,]{frac}0*" if frac else r"(?![.,]\d)")
        before = r"[\d.,…]" if ellipsis_blocks else r"[\d.,]"
        return re.compile(rf"(?<!{before}){body}(?!\d)")
    return re.compile(rf"(?<!\w){re.escape(ws(v))}(?!\w)", re.I)


# A dot leader (#833): two or more "." / "…" (a single "…" counts as one
# leader), optionally one space apart (". . . ."). The whole run must not
# follow a digit: "3...4.71" could be a truncated "3.", so it stays as it is.
# A single "." is never a leader (decimal or date context).
_DOT_LEADER = re.compile(r"(?<![\d.…])(?<![.…] )(?:…|\.(?= ?[.…]))(?: ?[.…])*")


def blank_dot_leaders(text: str, printed: str | None = None) -> str:
    """``text`` with every dot leader replaced by spaces of the same length,
    so the value patterns (which refuse a "." right before a number) see
    "Glukóza          5.2". The leaders are located in ``printed`` — the
    same text before anything was blanked out of it, same length — so a
    digit that was blanked (a label ending in one) still blocks the leader.
    Nothing is added or moved: only "." and "…" become spaces."""
    source = printed if printed is not None and len(printed) == len(text) else text
    for m in _DOT_LEADER.finditer(source):
        text = text[: m.start()] + " " * (m.end() - m.start()) + text[m.end() :]
    return text


def _kv_value(
    field_lines: list[str], value: str, comparator: str | None, label: str, ref: str | None
) -> tuple[bool, bool]:
    """(value found, comparator ok) inside the fields of a key/value block:
    the value (after an optional comparator) must open a field's value and
    end at a space or the field's end, the label and the range blanked out
    first, so "LOINC: 2857-1" never yields 2857 and "Názov: Faktor X7" never
    yields 7 (#1248)."""
    if not value:
        return False, False
    pattern = _value_pattern(value, ellipsis_blocks=True)
    for line in field_lines:
        field = kv_field(line)
        if field is None:
            continue
        text = _blank(field[1], label)
        if ref:
            text = _blank(text, ref)
        text = text.strip()
        lead = re.match(r"(<=|>=|<|>)?\s*", text)
        m = pattern.match(text, lead.end())
        if m and (m.end() == len(text) or text[m.end()].isspace()):
            return True, not comparator or lead.group(1) == comparator
    return False, False


def _blank(text: str, needle: str | None) -> str:
    """``text`` with the first case-insensitive occurrence of ``needle`` blanked."""
    if not needle:
        return text
    i = text.lower().find(ws(needle).lower())
    if i < 0:
        return text
    return text[:i] + " " * len(ws(needle)) + text[i + len(ws(needle)) :]


def _birth_isos(birth_dates) -> set[str]:
    out = set()
    for b in birth_dates or ():
        b = str(b).strip()
        if re.fullmatch(r"\d{8}", b):
            b = f"{b[:4]}-{b[4:6]}-{b[6:]}"
        out.add(b[:10])
    return out


# Label normalisation (#814). Generic shapes of a printed lab label, never a
# layout rule: which characters decorate a label, not where a lab prints it.
_ACCREDITATION_MARK = re.compile(r"^\*+\s*")  # "* S-Cholesterol": accredited method
_BRACKET_ABBR = re.compile(r"\[\s*([^\[\]]{1,12}?)\s*\]")  # "Hemoglobín [HGB]"
_SPECIMEN_PREFIX = re.compile(r"^(U-?SED|[SPB])\s*-\s*", re.I)  # "U-SED - X", "P- PT- INR"
_HYPHEN_SPACING = re.compile(r"\s*-\s*")
_PARENTHESISED = re.compile(r"^\([^()]*\)$")  # "(U-SED)": a section marker alone
# National lab item naming (#1248): "<analyte>_<specimen>[ Qn|Ql[ <method>]]",
# e.g. "Xyz_S/P Qn IA". Specimen codes are generic (serum, plasma, blood,
# urine, secretion, CSF, …), joined by "/"; the method is one short upper-case
# token. Generic: no test names here, the analyte is matched as vocabulary data.
_SPECIMEN = r"(?:S|P|B|U|Sec|Ser|Pl|Bld|Ur|CSF|Csf|Moč)"
_NATIONAL_ITEM = re.compile(
    rf"^(?P<analyte>[^_\s](?:[^_]{{0,38}}[^_\s])?)_{_SPECIMEN}(?:/{_SPECIMEN})*"
    r"(?: (?:Qn|Ql)(?: [A-Z][A-Z0-9]{0,5})?)?$"
)


def strip_marker(label: str | None) -> str:
    """``label`` (whitespace-normalised) without a leading ``*`` marker."""
    return _ACCREDITATION_MARK.sub("", ws(label))


def is_section_header(label: str | None) -> bool:
    """A label that names a section, not a test (#814): empty after the
    ``*`` marker, wholly in parentheses ("(U-SED)") or holding a column
    separator ``|`` ("Moč | Záver"). Such a candidate is not a fact."""
    s = strip_marker(label)
    return not s or "|" in s or bool(_PARENTHESISED.match(s))


def label_keys(label: str | None) -> list[str]:
    """The keys ``label`` is looked up under, in order (#814). First the
    label itself (minus a leading ``*`` marker), then the abbreviation in
    square brackets and the label without it, then each of those with the
    dash after a specimen prefix normalised: ``U-SED-X`` / ``U-SED - X`` →
    ``USED - X`` (the vocabulary's form, never the bare ``X``), ``P- PT- INR``
    → ``PT-INR``. A national lab item label ``<analyte>_<specimen>[ Qn|Ql
    [ <method>]]`` (#1248) also tries ``<analyte>`` alone, right after the
    label itself.
    ``norm_label`` still applies to every key (accents, case, S-/P-/B-)."""
    base = strip_marker(label)
    keys = [base]
    if nm := _NATIONAL_ITEM.match(base):
        keys.append(nm.group("analyte"))
    if m := _BRACKET_ABBR.search(base):
        keys += [m.group(1), ws(_BRACKET_ABBR.sub(" ", base))]
    for key in list(keys):
        if pm := _SPECIMEN_PREFIX.match(key):
            rest = key[pm.end() :]
            if pm.group(1).upper().replace("-", "") == "USED":
                # never the bare rest: "U-SED - Erytrocyty" is no blood count
                keys.append(f"USED - {rest}")
            else:
                keys.append(_HYPHEN_SPACING.sub("-", rest))
    return [k for k in dict.fromkeys(keys) if k]


def lookup(vocab: Vocabulary, label: str, *, normalise: bool = True) -> tuple[dict | None, bool]:
    """(fact_codes row, fuzzy?): an exact match on any key of ``label_keys``
    first, then a one-typo match. ``normalise=False`` is the v3 lookup (the
    label as is), kept for ``index_diff``."""
    keys = label_keys(label) if normalise else [label]
    for key in keys:
        if row := vocab.match(key):
            return row, False
    for key in keys:
        if row := vocab.match_fuzzy(key):
            return row, True
    return None, False


def _code_for(
    vocab: Vocabulary, label: str, unit: str | None, *, normalise: bool = True
) -> tuple[dict | None, bool]:
    """(fact_codes row, fuzzy?) — vocabulary lookup plus the %/count split,
    which follows the unit printed next to the value (data, not layout)."""
    row, fuzzy = lookup(vocab, label, normalise=normalise)
    if row is None:
        return None, False
    u = (unit or "").strip()
    if u == "%" and row.get("unit_canonical") != "%":
        row = vocab.by_code.get(row["code"] + "_PCT") or row
    elif u and u != "%" and row["code"].endswith("_PCT") and _UNIT_HINT.search(u):
        row = vocab.by_code.get(row["code"][: -len("_PCT")]) or row
    elif not u and row["code"] in _DIFFERENTIAL and not _ABSOLUTE_LABEL.search(norm_label(label)):
        row = vocab.by_code.get(row["code"] + "_PCT") or row  # unitless differential = %
    return row, fuzzy


# the reasons ``vocab_check`` decides; every other reason is independent of the vocabulary
VOCAB_REASONS = (
    "label_unmapped",
    "label_fuzzy",
    "unit_unconvertible",
    "implausible",
    "loinc_mismatch",
)


# A LOINC printed in the evidence (#1248): "LOINC: 2857-1", "LOINC 2857-1".
_PRINTED_LOINC = re.compile(r"\bLOINC\s*:?\s*(\d{1,7}-\d)(?![\d-])", re.I)


def printed_loinc(evidence: str | None) -> str | None:
    """The one LOINC code printed in ``evidence``; None for none or several."""
    codes = set(_PRINTED_LOINC.findall(evidence or ""))
    return codes.pop() if len(codes) == 1 else None


def _base_code(row: dict) -> str:
    return row["code"].removesuffix("_PCT")


def vocab_check(
    vocab: Vocabulary,
    label: str,
    unit: str | None,
    value_num: float | None,
    *,
    normalise: bool = True,
    loinc_row: dict | None = None,
) -> tuple[dict | None, float | None, list[str]]:
    """(fact_codes row, canonical value, reasons) of one printed label, unit
    and numeric value: the vocabulary part of ``verify`` (reasons from
    ``VOCAB_REASONS`` only). ``value_num=None`` is a text value.
    ``loinc_row`` (#1248): the row of a LOINC printed with the result; it is
    the code when the label maps to nothing, and a label mapping to another
    code is ``loinc_mismatch``."""
    reasons: list[str] = []
    row, fuzzy = _code_for(vocab, label, unit, normalise=normalise)
    if row is None and loinc_row is not None:
        row = loinc_row
    elif row is not None and loinc_row is not None and _base_code(row) != _base_code(loinc_row):
        reasons.append("loinc_mismatch")
    if row is None:
        reasons.append("label_unmapped")
    elif fuzzy:
        reasons.append("label_fuzzy")
    value_canonical = None
    if row and value_num is not None:
        uk, ck = _unit_key(unit), _unit_key(row.get("unit_canonical"))
        conv = {_unit_key(k): f for k, f in (row.get("unit_conversions") or {}).items()}
        if not uk or uk == ck:
            value_canonical = value_num
        elif uk in conv:
            value_canonical = round(value_num * float(conv[uk]), 6)
        else:
            reasons.append("unit_unconvertible")
        if value_canonical is not None and (bounds := plausible_range(row)) is not None:
            lo_p, hi_p = bounds
            if not lo_p <= value_canonical <= hi_p:
                reasons.append("implausible")
    return row, value_canonical, reasons


# the source reason of a recorded visit (``curated.transcript.SOURCE_REASON``)
SPOKEN_REASON = "spoken_transcript"


def _words_in(words: str, evidence: str) -> bool:
    """``words`` occur in ``evidence`` as whole words (case-insensitive,
    any whitespace between them)."""
    parts = [re.escape(w) for w in words.lower().split() if w]
    if not parts:
        return False
    pattern = r"\s+".join(parts)
    return re.search(rf"(?<![^\W_]){pattern}(?![^\W_])", evidence.lower()) is not None


def verify(  # noqa: PLR0912, PLR0915
    cand: dict,
    *,
    page_text: str,
    vocab: Vocabulary,
    report_date: str | None = None,
    birth_dates=(),
    source_reason: str | None = None,
    normalise_label: bool = True,
    document_category: str | None = None,
) -> dict:
    """One candidate → one fact dict (``facts_rules`` shape), ``machine`` or
    ``unverified`` with ``metadata.unverified_reasons``. ``normalise_label=False``
    reproduces the v3 vocabulary lookup (``index_diff`` compares the two).
    ``document_category`` decides whether a ``report`` date role is the
    result's own date (``is_report_category``)."""
    reasons: list[str] = []
    evidence = ws(cand.get("evidence"))
    label = ws(cand.get("label_as_printed"))
    value = (cand.get("value") or "").strip()
    unit = ws(cand.get("unit_as_printed")) or None
    ref = ws(cand.get("ref_range_as_printed")) or None
    comparator = cand.get("comparator")
    # the tokens are looked for in the evidence with table syntax as
    # whitespace (#812): "| 135 | g/l |" holds "135 g/l" as printed
    checked = table_ws(cand.get("evidence"))
    ev_low = checked.lower()

    matched = evidence_match(cand.get("evidence"), page_text, kv=True)
    if not matched:
        reasons.append("evidence_not_found")
    if not label or label.lower() not in ev_low:
        reasons.append("label_not_in_evidence")
    if unit and unit.lower() not in ev_low:
        reasons.append("unit_not_in_evidence")
    if matched == "kv_block":
        # a form: the value opens a field, never a number of another field
        found, comparator_ok = _kv_value(
            kv_block(cand.get("evidence"), page_text) or [], value, comparator, label, ref
        )
        if not found:
            reasons.append("value_not_in_evidence")
        elif not comparator_ok:
            reasons.append("comparator_not_in_evidence")
        if ref and not all(_value_pattern(n).search(page_text) for n in _NUMERIC.findall(ref)):
            reasons.append("ref_not_on_page")
    else:
        rest = _blank(checked, label)
        if ref and ref.lower() in rest.lower():
            rest = _blank(rest, ref)
        rest = blank_dot_leaders(rest, checked)  # filler dots are whitespace (#833)
        m = _value_pattern(value, ellipsis_blocks=True).search(rest) if value else None
        if not m:
            reasons.append("value_not_in_evidence")
        elif comparator and not rest[: m.start()].rstrip().endswith(comparator):
            reasons.append("comparator_not_in_evidence")
    if "[?]" in evidence:
        reasons.append("ocr_uncertain")
    if source_reason:
        reasons.append(source_reason)
    if REASONING_CHANNEL_NEVER_MACHINE and from_reasoning_channel(cand):
        reasons.append(REASONING_CHANNEL_REASON)

    numeric = bool(_NUMERIC.fullmatch(value))
    said = ws(cand.get("value_as_said")) if isinstance(cand.get("value_as_said"), str) else ""
    spoken_words = None
    if numeric and source_reason == SPOKEN_REASON and "value_not_in_evidence" in reasons:
        if said and _words_in(said, checked):
            # a value said in words (#1495 v12): the local model wrote its
            # digits and copied the words; the words must be in the evidence.
            # The fact keeps spoken_transcript (never machine).
            spoken_words = said
            reasons = [r for r in reasons if r != "value_not_in_evidence"]
        else:
            # digits nobody said and no words to show for them stay text
            numeric = False
    value_num = _num(value) if numeric else None

    # date
    printed = cand.get("date_as_printed")
    date_meta: dict = {}
    range_key = None
    column_ok = None
    n_before = len(reasons)
    if printed:
        date_source = "printed"
        when = parse_printed_date(printed, seconds=True)
        if when is not None:
            if not date_printed(when[:10], page_text):
                reasons.append("date_not_printed")
        elif rng := parse_printed_range(printed):
            # a printed range dates the fact at its END (#726); the range
            # itself, both ends, must be printed on this page
            start, when, key = rng
            range_key = key
            date_source = "printed_range"
            date_meta = {"date_precision": "range", "date_range_start": start,
                          "date_range_end": when}  # fmt: skip
            if not range_printed(key, page_text):
                reasons.append("date_not_printed")
            if start in _birth_isos(birth_dates):
                reasons.append("birth_date")
        elif when := parse_printed_date(undecorate_date(printed), seconds=True):
            # a decorated single date ("9.5.2027:") must be on the page as is
            if not (date_exactly_printed(when, page_text) and date_printed(when[:10], page_text)):
                reasons.append("date_not_printed")
        elif anchored := anchor_two_digit_year(undecorate_date(printed), page_text, report_date):
            # "5.3.27" read as 2027 only because 5.3.2027 is printed on the
            # page or is the document date (#814 follow-up): never a guess
            when, meta_anchor = anchored
            date_meta = {"year_anchored": meta_anchor}
            if not date_printed(when[:10], page_text):
                reasons.append("date_not_printed")
        else:
            reasons.append("date_unparsed")
        # the date is printed: is it the one the model quoted for THIS
        # result? Checked only for a date that passed, so one failure gives
        # one reason (an unparsed or unprinted date is already unverified)
        if len(reasons) == n_before and not date_evidence_holds(
            printed, cand.get("date_evidence"), page_text, day=when, range_key=range_key
        ):
            reasons.append("date_evidence_mismatch")
        if matched in ("exact", "table_row") and date_source == "printed" and when:
            column_ok = column_check(cand.get("evidence"), value, when, page_text)
            if column_ok is False:
                reasons.append("column_mismatch")  # another day's column (#1426)
        if cand.get("date_role") == "report" and is_report_category(document_category):
            reasons.append("date_unknown")  # a report / visit date, not the draw date
    else:
        # no date of its own: the document date is kept as the rule parser
        # keeps it for a value quoted without a date, but never as machine
        when = report_date
        date_source = "document"
        reasons.append("date_unknown" if when else "date_missing")
    if when and when[:10] in _birth_isos(birth_dates):
        reasons.append("birth_date")

    # vocabulary, units, plausibility (fact_codes data)
    loinc = printed_loinc(checked)
    loinc_row = vocab.match_loinc(loinc) if loinc else None
    row, value_canonical, vocab_reasons = vocab_check(
        vocab,
        label,
        unit,
        value_num if numeric else None,
        normalise=normalise_label,
        loinc_row=loinc_row,
    )
    reasons += vocab_reasons
    if (
        row is not None
        and not numeric
        and value
        and not re.search(r"\d", value)
        and source_reason != SPOKEN_REASON
        and row.get("unit_canonical")
        and not row["code"].startswith("U_")
    ):
        reasons.append("qualitative_value")
        row = None  # never "leukocytes in blood: negative"
    unit_canonical = row.get("unit_canonical") if row else None

    lo = hi = None
    ref_text = None
    if ref:
        rm = _RANGE.match(ref)
        if rm:
            lo, hi = _num(rm.group(1)), _num(rm.group(2))
        else:
            ref_text = ref
            hi = _upper_from_text(ref)
    printed_flag = ws(cand.get("flag_as_printed")) or None
    if printed_flag in _HIGH:
        flag = "H"
    elif printed_flag in _LOW:
        flag = "L"
    else:
        flag = _flag(value_num, lo, hi, None)

    meta: dict = {"verifier": VERIFIER_VERSION, "date_source": date_source,
                  "answer_source": cand.get("answer_source") or "content"}  # fmt: skip
    meta.update(date_meta)
    if spoken_words:
        meta["value_as_spoken"] = spoken_words
        meta["value_source"] = "spoken_words"
    if column_ok:
        meta["column_checked"] = True  # a multi-day table row, its date's column (#1426)
    if matched in ("table_row", "kv_block"):  # counted: not found as one plain quote
        meta["evidence_match"] = matched
    if (
        loinc_row is not None
        and _code_for(vocab, label, unit, normalise=normalise_label)[0] is None
    ):
        meta["code_source"] = "loinc"  # the label maps to nothing; the printed LOINC does
    if cand.get("date_role"):
        meta["date_role"] = cand["date_role"]
    if comparator:
        meta["comparator"] = comparator
    if printed_flag:
        meta["flag_printed"] = printed_flag
    reasons = list(dict.fromkeys(reasons))
    if reasons:
        meta["unverified_reasons"] = reasons
    return {
        "category": (row or {}).get("category", "lab"),
        "code": row["code"] if row else None,
        "label": label,
        "value_num": value_num,
        "value_text": None if numeric else value,
        "unit": unit,
        "ref_low": lo,
        "ref_high": hi,
        "ref_text": ref_text,
        "flag": flag,
        "value_canonical": value_canonical,
        "unit_canonical": unit_canonical if value_canonical is not None else None,
        "occurred_at": when,
        "page_number": cand.get("page_number"),
        "evidence": evidence[:300],
        "verification": "unverified" if reasons else "machine",
        "metadata": meta,
    }


# Two results of one test under one period: "7,3 .. 6,1" = older .. newer (v17).
_PAIR = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*\.\.\s*(\d+(?:[.,]\d+)?)(?![\d.,]*\d)")


def pair_values(evidence: str | None) -> tuple[float, float] | None:
    """The one printed pair of ``evidence`` in printed order, else None."""
    hits = _PAIR.findall(ws(evidence))
    if len(hits) != 1:
        return None
    first, second = (_num(x) for x in hits[0])
    return None if first is None or second is None else (first, second)


def mark_pairs(facts: list[dict]) -> list[tuple[int, dict]]:
    """The two results of every printed pair, older first, as ``(position in
    facts, fact)`` in the new order; every other fact stays where it is.

    The report gives one period and two values and no day for either: both keep
    the period and ``metadata.pair_index`` (1 older, 2 newer) tells them apart.
    Two equal numbers may come back as one item (a split page drops exact
    repeats): that item then stands for both. When only one value of a pair
    came back, it is unverified ``pair_incomplete``."""
    groups: dict[tuple, list[int]] = {}
    for i, f in enumerate(facts):
        pair = pair_values(f.get("evidence"))
        if pair is not None and f.get("value_num") in pair:
            key = (f.get("page_number"), f.get("label"), ws(f["evidence"]), f.get("occurred_at"))
            groups.setdefault(key, []).append(i)
    by_first = {members[0]: members for members in groups.values()}
    grouped = {i for members in groups.values() for i in members}
    out: list[tuple[int, dict]] = []
    for i, fact in enumerate(facts):
        if i not in grouped:
            out.append((i, fact))
        if i not in by_first:
            continue
        members = by_first[i]
        older_value, newer_value = pair_values(fact["evidence"])
        older = next((m for m in members if facts[m]["value_num"] == older_value), None)
        newer = next(
            (m for m in members if m != older and facts[m]["value_num"] == newer_value),
            older if older_value == newer_value else None,
        )
        if older is None or newer is None:
            for m in members:
                meta = dict(facts[m]["metadata"])
                meta["unverified_reasons"] = [
                    *(meta.get("unverified_reasons") or []), "pair_incomplete",
                ]  # fmt: skip
                out.append((m, {**facts[m], "metadata": meta, "verification": "unverified"}))
            continue
        for n, m in enumerate((older, newer), 1):
            out.append((m, {**facts[m], "metadata": {**facts[m]["metadata"], "pair_index": n}}))
    return out
