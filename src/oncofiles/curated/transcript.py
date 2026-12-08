"""Visit transcripts as a curated DocumentType (maintainer decisions 2026-12-02).

A caregiver may upload the transcript of an audio recording of a doctor's
visit: plain UTF-8 text exported by a recording app, lines like
``Speaker 1 00:00:00`` each followed by what was said, and no printed date.

* **Type** (deterministic, no model): a text source (``.txt`` / ``.md``)
  whose text has at least ``MIN_MARKERS`` speaker / timestamp lines
  (``Speaker 2 00:01:15`` or, time first, ``00:01:15 Speaker 2`` on a line
  of its own, or a line starting with ``[01:15]``), in recording order and
  starting near the beginning of a recording, is a transcript
  (``is_transcript``). It is filed as the DocumentType ``Transcript`` only
  when the README §2 contract has that folder; otherwise it waits in the inbox (``NO_FOLDER_NOTE``).
* **Date**: ONLY from the file name (``YYYYMMDD`` or ``YYYY-MM-DD`` anywhere
  in it) or from the first non-empty line of the text (any form with a
  four-digit year that ``classify.date_in_text`` accepts, e.g.
  ``Dátum: 2. 12. 2031`` or ``Date: 2031-12-02``). Never the file's modified
  or created time, never guessed. No date, several dates, or a name and a
  first line that disagree: the file waits in the inbox (``NO_DATE_NOTE``).
  The date then passes the usual checks (a real calendar day, not in the
  future, not before 1900, not the README birth date; age alone is no
  reason since #1137), with the sentences ``classify.validate`` uses.
* **Classification**: the model's answer only fills the Institution /
  Doctor / HospitalName fields, and only with README §3 tokens: a name
  heard in a recording is not printed text, so it is never snapped to a
  near token, never added to the vocabulary and never a review reason
  (``Unknown`` is fine). The model's type, date, confidence and "several
  documents" answers do not count; the other-person check stays.
* **Facts**: speech to text is never a printed record. Every fact read from
  a transcript is ``unverified`` with the source reason ``SOURCE_REASON``
  (``spoken_transcript``, ``tools.curated._source_reason``).

Pure functions, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from oncofiles.curated.classify import (
    Classification,
    date_in_text,
    other_person_named,
)
from oncofiles.curated.contract import Contract
from oncofiles.curated.naming import (
    UNKNOWN,
    NameFields,
    camel,
    has_title,
    subject_token,
    surname_token,
)

DOC_TYPE = "Transcript"
CATEGORY = "transcript"  # models.DocumentCategory.TRANSCRIPT
SOURCE_REASON = "spoken_transcript"
TEXT_EXTS = frozenset({"txt", "md"})
MIN_MARKERS = 3
_BOM = chr(0xFEFF)  # a byte-order mark some exports start with
# A recording's timeline starts at zero (the first turn within a minute); a
# log of clock times ("[08:00] pills", read as 8 minutes) does not.
FIRST_MARKER_MAX_S = 60

# Review sentences (codes ``transcript_no_folder`` / ``transcript_no_date``
# in ``review_codes``; the dashboard explains each code).
NO_FOLDER_NOTE = (
    "transcript, but README §2 has no Transcript folder: add the row "
    "`transcript — prepisy návštev` | `Transcript`, then rename or re-upload the file"
)
NO_DATE_NOTE = (
    "transcript without a date: put the date in the file name (YYYYMMDD) or on its first line"
)
SEVERAL_NAME_DATES_NOTE = "transcript without a clear date: the file name holds several dates"
SEVERAL_LINE_DATES_NOTE = "transcript without a clear date: the first line holds several dates"
DATES_DISAGREE_NOTE = (
    "transcript without a clear date: the file name and the first line give different dates"
)

_STAMP = r"(?P<t>\d{1,2}:\d{2}(?::\d{2})?)"
_SPEAKER_LINE_RE = re.compile(rf"^Speaker\s+\d{{1,3}}\s+{_STAMP}$", re.I)
_BRACKET_LINE_RE = re.compile(rf"^\[{_STAMP}\]")
# some recording apps export the time first: ``00:01:15 Speaker 2``
_STAMP_SPEAKER_LINE_RE = re.compile(rf"^{_STAMP}\s+Speaker\s+\d{{1,3}}$", re.I)
_NAME_COMPACT_RE = re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})(?!\d)")
_NAME_DASHED_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
# Day-month-year candidates on the first line; ``date_in_text`` decides which
# printed forms count (four-digit years only: a century is never guessed).
_LINE_DMY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[./]\s*(\d{1,2})\s*[./]\s*(\d{4})(?!\d)")


def _seconds(stamp: str) -> int | None:
    """``01:02:03`` → 3723, ``12:05`` (minutes:seconds) → 725; None if impossible."""
    parts = [int(p) for p in stamp.split(":")]
    if len(parts) == 3:
        h, m, s = parts
        if m >= 60 or s >= 60:
            return None
        return h * 3600 + m * 60 + s
    m, s = parts
    return None if s >= 60 else m * 60 + s


def markers(text: str) -> list[int]:
    """Seconds of every speaker / timestamp marker line, in text order."""
    out: list[int] = []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip(_BOM).strip()
        m = (
            _SPEAKER_LINE_RE.match(line)
            or _STAMP_SPEAKER_LINE_RE.match(line)
            or _BRACKET_LINE_RE.match(line)
        )
        if m and (sec := _seconds(m.group("t"))) is not None:
            out.append(sec)
    return out


def is_text_source(name: str) -> bool:
    ext = name.rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    return ext in TEXT_EXTS


def is_transcript(name: str, text: str) -> bool:
    """A ``.txt`` / ``.md`` file shaped like a recording transcript.

    Conservative: at least ``MIN_MARKERS`` marker lines, never going back in
    time, the first one within ``FIRST_MARKER_MAX_S`` of the start. A note
    with a few clock times or a normal letter is not a transcript."""
    if not is_text_source(name):
        return False
    stamps = markers(text)
    return (
        len(stamps) >= MIN_MARKERS
        and stamps[0] <= FIRST_MARKER_MAX_S
        and all(a <= b for a, b in zip(stamps, stamps[1:], strict=False))
    )


def _day(y: str, m: str, d: str) -> str | None:
    try:
        return date(int(y), int(m), int(d)).isoformat()
    except ValueError:
        return None


def filename_dates(name: str) -> set[str]:
    """Real calendar days written as ``YYYYMMDD`` or ``YYYY-MM-DD`` in the name."""
    stem = name.rsplit(".", 1)[0] if "." in (name or "") else (name or "")
    found: set[str] = set()
    for rx in (_NAME_COMPACT_RE, _NAME_DASHED_RE):
        for m in rx.finditer(stem):
            if iso := _day(*m.groups()):
                found.add(iso)
    return found


def first_line(text: str) -> str:
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip(_BOM).strip()
        if line:
            return line
    return ""


def first_line_dates(text: str) -> set[str]:
    """Real calendar days printed on the first non-empty line, in a form
    ``classify.date_in_text`` accepts (four-digit year)."""
    line = first_line(text)
    candidates = {_day(y, m, d) for y, m, d in _NAME_DASHED_RE.findall(line)}
    candidates |= {_day(y, m, d) for d, m, y in _LINE_DMY_RE.findall(line)}
    return {iso for iso in candidates if iso and date_in_text(iso, line)}


def transcript_date(name: str, text: str) -> tuple[str | None, str | None]:
    """(ISO day, None) or (None, the review sentence). The file name and the
    first line are the only sources; when both hold a date they must agree."""
    names, lines = filename_dates(name), first_line_dates(text)
    if len(names) > 1:
        return None, SEVERAL_NAME_DATES_NOTE
    if len(lines) > 1:
        return None, SEVERAL_LINE_DATES_NOTE
    if names and lines and names != lines:
        return None, DATES_DISAGREE_NOTE
    found = names or lines
    if not found:
        return None, NO_DATE_NOTE
    return next(iter(found)), None


def date_problem(iso: str, contract: Contract, today: date) -> str | None:
    """The ``classify.validate`` date checks (same sentences, same review
    codes), without "printed in the text": a transcript prints no date."""
    when = date.fromisoformat(iso)
    if iso.replace("-", "") in contract.birth_dates:
        return f"date {iso} is the patient's birth date"
    if when > today:
        return f"date {iso} is in the future"
    if when.year < 1900:
        return f"date {iso} is implausible"
    return None


@dataclass(frozen=True)
class Assessment:
    """What the deterministic rules decided before any model call."""

    doc_type: str  # ``Transcript``, or ``Other`` when README §2 has no such folder
    doc_date: str | None  # validated ISO day
    reasons: tuple[str, ...]  # non-empty: the file waits in the inbox


def assess(
    contract: Contract,
    name: str,
    text: str,
    *,
    today: date,
) -> Assessment:
    reasons: list[str] = []
    has_folder = DOC_TYPE in contract.doc_types
    if not has_folder:
        reasons.append(NO_FOLDER_NOTE)
    iso, why = transcript_date(name, text)
    if iso is None:
        reasons.append(why)
    elif bad := date_problem(iso, contract, today):
        reasons.append(bad)
        iso = None
    return Assessment(DOC_TYPE if has_folder else "Other", iso, tuple(reasons))


def review(assessment: Assessment) -> Classification:
    """A transcript the rules keep in the inbox (no model call was needed)."""
    return Classification(
        fields=None,
        doc_type=assessment.doc_type,
        raw={},
        review_needed=True,
        reasons=list(assessment.reasons),
    )


def _text(raw: dict, key: str) -> str | None:
    value = raw.get(key)
    return value if isinstance(value, str) and value.strip() else None


def classify(contract: Contract, raw: dict, text: str, *, doc_date: str) -> Classification:
    """The classification of a dated transcript in a README with the folder.

    ``doc_date`` comes from ``assess`` (already checked). Only README §3
    tokens fill Institution / Doctor / HospitalName (exact spelling, or the
    README spelling of the same token in another case); anything else is
    ``Unknown`` with a flag, never a review reason and never a vocabulary
    addition. Subject follows the builder's rule (``subject_token``)."""
    raw = raw if isinstance(raw, dict) else {}
    reasons: list[str] = []
    flags: list[str] = []
    known = contract.known_tokens

    def readme_token(label: str, token: str) -> str:
        if token == UNKNOWN or token in known:
            return token
        same = [k for k in known if k.lower() == token.lower()]
        if len(same) == 1:
            return same[0]
        flags.append(
            f"{label} {token!r} is not a README token — filed as Unknown "
            "(a transcript is spoken, not printed)"
        )
        return UNKNOWN

    inst = _text(raw, "institution")
    hosp = _text(raw, "hospital")
    institution = readme_token("institution", camel(inst) if inst else UNKNOWN)
    hospital = readme_token("HospitalName", camel(hosp) if hosp else UNKNOWN)
    doctor = readme_token("doctor", surname_token(_text(raw, "doctor")))
    if has_title(doctor):  # #900: a title is never a doctor token
        doctor = UNKNOWN
    subject = subject_token(_text(raw, "subject"))
    if subject and subject not in known:
        flags.append(f"new Subject value {subject!r} (not in README)")
    other = other_person_named(contract.patient_display, text)
    if other:
        reasons.append(f"document names another person ({other}), not {contract.patient_display}")
    fields = NameFields(
        date=doc_date.replace("-", ""),
        patient=contract.patient_token,
        institution=institution,
        doc_type=DOC_TYPE,
        doctor=doctor,
        hospital=hospital,
        subject=subject,
    )
    return Classification(
        fields=fields,
        doc_type=DOC_TYPE,
        raw=raw,
        review_needed=bool(reasons),
        reasons=reasons,
        flags=flags,
    )
