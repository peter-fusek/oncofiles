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
  ``Dátum: 2. 12. 2031`` or ``Date: 2031-12-02``), never guessed. Several
  dates, or a name and a first line that disagree: the file waits in the
  inbox. No date at all: the rules below, else it waits (``NO_DATE_NOTE``).
  **One exception (maintainer request 2026-12-08):** recording apps name an
  export with month and day only (``12-02 Title.txt``). When the name STARTS
  with such a pair and nothing else gives a date, the year comes from the
  file's own time (Drive ``modifiedTime``, never later than today), but only
  when exactly ONE reading of the pair (month-day or day-month) is a real
  day within ``NAME_MD_MAX_AGE_DAYS`` before that time
  (``name_month_day``). Two fitting readings, a day outside the window or a
  file without a time: no date, as before. The classification then carries
  ``MONTH_DAY_FLAG``. Off-switch ``CURATED_TRANSCRIPT_NAME_MONTH_DAY=false``.
  The same rule reads a recorder's export stamp anywhere in the name, a
  month-day pair followed by a clock time (``… 12-16 18_32_10 …``,
  ``name_stamp_day``), exactly one such stamp (2026-12-17).
  **Last resort (maintainer decision 2026-12-17, "deň nahrávky"):** nothing
  above gives a date → the day of the file's own Drive time in
  Europe/Bratislava, never later than today, flagged ``FILE_DAY_FLAG``.
  Off-switch ``CURATED_TRANSCRIPT_FILE_DAY=false``.
  A name date glued to a further digit group (``5530-10-12-16``: a house
  number before a recorder's month-day) or with a year outside
  ``NAME_YEARS`` is no name date at all, so it never blocks the rules above.
  The date then passes the usual checks (a real calendar day, not in the
  future, not before 1900, not the README birth date; age alone is no
  reason since #1137), with the sentences ``classify.validate`` uses.
* **Classification**: the model's answer only fills the Institution /
  Doctor / HospitalName fields, and only with README §3 tokens: a name
  heard in a recording is not printed text, so it is never snapped to a
  near token, never added to the vocabulary and never a review reason
  (``Unknown`` is fine). Such a token is kept only when it was HEARD
  (``heard_in_text``): its spelling occurs in the transcript text, so a
  README token the model guessed but nobody said is ``Unknown`` with a flag
  (``NOT_HEARD_FLAG``), never a review reason. The model's type, date,
  confidence and "several documents" answers do not count; the other-person
  check stays.
* **Facts**: speech to text is never a printed record. Every fact read from
  a transcript is ``unverified`` with the source reason ``SOURCE_REASON``
  (``spoken_transcript``, ``tools.curated._source_reason``).

Pure functions, no I/O.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from oncofiles import config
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
    "`transcript — prepisy návštev` | `Transcript`; the next run then files it"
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
_SPEAKER_LINE_RE = re.compile(rf"^Speaker\s+(?P<n>\d{{1,3}})\s+{_STAMP}$", re.I)
_BRACKET_LINE_RE = re.compile(rf"^\[{_STAMP}\]")
# some recording apps export the time first: ``00:01:15 Speaker 2``
_STAMP_SPEAKER_LINE_RE = re.compile(rf"^{_STAMP}\s+Speaker\s+(?P<n>\d{{1,3}})$", re.I)
# ... and a speaker the person renamed in the app: ``00:01:15 Jana Nováková``
# alone on its line (#1353): a full ``h:mm:ss`` time, then one to four
# capitalised words and nothing else. Read only by the exercise extractor
# (``parse_marker(named=True)``); transcript detection and ``text_twin`` do
# not count it.
_NAME_WORD = r"[^\W\d_][^\W\d_.'-]*(?:[.'-][^\W\d_]+)*\.?"
_STAMP_NAME_LINE_RE = re.compile(
    rf"^(?P<t>\d{{1,2}}:\d{{2}}:\d{{2}})[^\S\n]+(?P<label>{_NAME_WORD}(?:[^\S\n]+{_NAME_WORD}){{0,3}})$"
)
NAME_LABEL_MAX_CHARS = 40
_NAME_COMPACT_RE = re.compile(r"(?<!\d)(?<!\d[-.])(\d{4})(\d{2})(\d{2})(?!\d)(?![-.]\d)")
_NAME_DASHED_RE = re.compile(r"(?<!\d)(?<!\d[-.])(\d{4})-(\d{2})-(\d{2})(?!\d)(?![-.]\d)")
# A first-line date keeps the plain pattern (``first_line_dates``).
_LINE_DASHED_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
# The years a file-name date may carry; anything else is a number, not a date.
NAME_YEARS = range(1900, 2100)
# A recorder's export stamp: month-day, then a clock time (``12-16 18_32_10``,
# ``12.16 18-32``), anywhere in the name; the time must be a real time.
_NAME_STAMP_RE = re.compile(
    r"(?<!\d)(\d{2})[-.](\d{2})[ _](\d{2})[-_.:](\d{2})(?:[-_.:](\d{2}))?(?![\d])"
)
FILE_DAY_FLAG = (
    "no date in the file name or on the first line: the day of the recording was "
    "taken from the file's own time"
)
FILE_DAY_ZONE = "Europe/Bratislava"
# Bumped when the date rules above find a date in more files: a text source
# held only for a missing or bad date under an older version is read again
# once (``runner.date_hold``, ``text_review_parked``). 2 = 2026-12-17.
DATE_RULE_VERSION = 2
# A recording app's export name: two digits, a dash or dot, two digits, then a
# space or underscore, at the very start ("12-02 Title"). Never part of a
# longer date ("12-02-2031", "2031-12-02").
_NAME_MD_RE = re.compile(r"^\s*(\d{2})[-.](\d{2})(?=[\s_])")
# The day such a name gives must lie within this many days before the file's
# own time: a visit is uploaded soon after it, and a year-old recording must
# never get this year.
NAME_MD_MAX_AGE_DAYS = 31
MONTH_DAY_FLAG = (
    "the file name gives only month and day: the year was taken from the file's own time"
)
# A README token the model named that nobody said in the recording (N3,
# 2026-12-11): a guess is never filed as an institution or a doctor.
NOT_HEARD_FLAG = "{label} {token!r} not heard in the recording — filed as Unknown"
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


@dataclass(frozen=True)
class Marker:
    """One speaker / timestamp line: its time, the speaker number when the
    line names one, and the spoken words that follow on the same line (a
    ``[01:15] words`` line; empty for a ``Speaker 2 00:01:15`` line)."""

    seconds: int
    speaker: int | None
    rest: str
    label: str | None = None  # a renamed speaker (``named=True`` only)


def parse_marker(line: str, *, named: bool = False) -> Marker | None:
    """The marker of one line (the shapes ``markers`` counts), else None; a
    time that is impossible (``00:61``) is no marker. Used by the exercise
    extractor (#1353) to read a transcript turn by turn. ``named`` also reads
    a time followed by a renamed speaker alone on the line (``00:01:15 Jana``;
    ``label``, no speaker number): every word capitalised, at most four, the
    time with hours. Spoken words rarely look like that; the reader also
    requires the time not to go back."""
    text = (line or "").strip().lstrip(_BOM).strip()
    m = _SPEAKER_LINE_RE.match(text) or _STAMP_SPEAKER_LINE_RE.match(text)
    if m:
        sec = _seconds(m.group("t"))
        return None if sec is None else Marker(sec, int(m.group("n")), "")
    if named:
        m = _STAMP_NAME_LINE_RE.match(text)
        label = m.group("label") if m else ""
        if (
            m
            and len(label) <= NAME_LABEL_MAX_CHARS
            and all(w[0].isupper() for w in label.split())
            and (sec := _seconds(m.group("t"))) is not None
        ):
            return Marker(sec, None, "", label=label)
    m = _BRACKET_LINE_RE.match(text)
    if m and (sec := _seconds(m.group("t"))) is not None:
        return Marker(sec, None, text[m.end() :].strip())
    return None


def canonical_marker(line: str) -> str | None:
    """One spelling for a speaker line whichever way the app wrote it
    (``Speaker 2 00:01:15`` or ``00:01:15 Speaker 2``): ``speaker 2``.
    None for any other line. Used to see that two exports of one recording
    hold the same text (``text_twin``). The time is left out on purpose: two
    exports of the same recording round it differently (a second apart), and
    who speaks plus every spoken line is what makes the text the same. For the
    same reason the time need not be a possible one here (an export may write
    sixty seconds where another writes the next minute)."""
    text = (line or "").strip().lstrip(_BOM).strip()
    m = _SPEAKER_LINE_RE.match(text) or _STAMP_SPEAKER_LINE_RE.match(text)
    return f"speaker {int(m.group('n'))}" if m else None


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
            if int(m.group(1)) in NAME_YEARS and (iso := _day(*m.groups())):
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
    candidates = {_day(y, m, d) for y, m, d in _LINE_DASHED_RE.findall(line)}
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


def _file_day(modified: str | None) -> date | None:
    """The calendar day of a Drive ``modifiedTime`` (UTC), or None."""
    try:
        return datetime.fromisoformat((modified or "").replace("Z", "+00:00")).date()
    except ValueError:
        return None


def name_month_day(name: str, not_after: date | None) -> str | None:
    """The one day a name starting with ``MM-DD`` / ``DD-MM`` can mean, or None.

    Each reading (month-day, day-month) is placed in the latest year that
    keeps it on or before ``not_after``; it counts only when that is at most
    ``NAME_MD_MAX_AGE_DAYS`` earlier. Exactly one counting day: that day.
    None or two: None (never a pick)."""
    m = _NAME_MD_RE.match(name or "")
    if not m or not_after is None:
        return None
    return _month_day_reading(*m.groups(), not_after)


def name_stamp_day(name: str, not_after: date | None) -> str | None:
    """The one day a recorder's export stamp in the name can mean (month-day
    followed by a clock time, anywhere in the name), read like
    ``name_month_day``. Several stamps, an impossible time, or no single
    fitting reading: None."""
    if not_after is None:
        return None
    stem = name.rsplit(".", 1)[0] if "." in (name or "") else (name or "")
    stamps = []
    for m in _NAME_STAMP_RE.finditer(stem):
        hh, mm, ss = int(m.group(3)), int(m.group(4)), int(m.group(5) or 0)
        if hh < 24 and mm < 60 and ss < 60:
            stamps.append(m.group(1, 2))
    if len(stamps) != 1:
        return None
    return _month_day_reading(*stamps[0], not_after)


def _month_day_reading(a: str, b: str, not_after: date) -> str | None:
    earliest = not_after - timedelta(days=NAME_MD_MAX_AGE_DAYS)
    found: set[str] = set()
    for month, day in ((a, b), (b, a)):
        for year in (not_after.year, not_after.year - 1):
            iso = _day(str(year), month, day)
            if iso and date.fromisoformat(iso) <= not_after:
                if date.fromisoformat(iso) >= earliest:
                    found.add(iso)
                break  # the latest such day; an earlier year is never tried
    return next(iter(found)) if len(found) == 1 else None


def file_day(modified: str | None, today: date) -> str | None:
    """The calendar day of the file's own Drive time in ``FILE_DAY_ZONE``,
    never later than ``today``; None without a readable time."""
    from zoneinfo import ZoneInfo

    try:
        when = datetime.fromisoformat((modified or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    day = when.astimezone(ZoneInfo(FILE_DAY_ZONE)).date()
    return day.isoformat() if day <= today else None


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
    # the name gave month and day only; the year is from the file's own time
    year_from_file_time: bool = False
    # the date is the file's own day (no date anywhere else, FILE_DAY_FLAG)
    day_from_file_time: bool = False


def assess(
    contract: Contract,
    name: str,
    text: str,
    *,
    today: date,
    modified: str | None = None,
) -> Assessment:
    """``modified``: the file's Drive ``modifiedTime`` (only read by the
    month-and-day name rule, ``name_month_day``)."""
    reasons: list[str] = []
    has_folder = DOC_TYPE in contract.doc_types
    if not has_folder:
        reasons.append(NO_FOLDER_NOTE)
    iso, why = transcript_date(name, text)
    inferred = from_file = False
    if iso is None and why == NO_DATE_NOTE and config.TRANSCRIPT_NAME_MONTH_DAY:
        mod_day = _file_day(modified)
        if mod_day is not None:
            not_after = min(mod_day, today)
            iso = name_month_day(name, not_after) or name_stamp_day(name, not_after)
            inferred = iso is not None
    if iso is None and why == NO_DATE_NOTE and config.TRANSCRIPT_FILE_DAY:
        iso = file_day(modified, today)
        from_file = iso is not None
    if iso is None:
        reasons.append(why)
    elif bad := date_problem(iso, contract, today):
        reasons.append(bad)
        iso = None
    return Assessment(
        DOC_TYPE if has_folder else "Other",
        iso,
        tuple(reasons),
        year_from_file_time=inferred and iso is not None,
        day_from_file_time=from_file and iso is not None,
    )


def review(assessment: Assessment) -> Classification:
    """A transcript the rules keep in the inbox (no model call was needed)."""
    return Classification(
        fields=None,
        doc_type=assessment.doc_type,
        raw={},
        review_needed=True,
        reasons=list(assessment.reasons),
    )


_TOKEN_PART_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|[0-9]+")


def _heard_fold(value: str) -> str:
    """NFKD, combining marks stripped, casefolded: ``Kováčová`` → ``kovacova``."""
    return "".join(
        c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c)
    ).casefold()


def token_parts(token: str) -> list[str]:
    """The CamelCase parts of a README token, folded: ``NOUBratislava`` →
    ``["nou", "bratislava"]``, ``SampleHospital`` → ``["sample", "hospital"]``."""
    return [_heard_fold(p) for p in _TOKEN_PART_RE.findall(token)]


def heard_in_text(token: str, text: str) -> bool:
    """``token`` was said in the recording (the transcript text).

    One rule: the token's CamelCase parts occur in the folded text (NFKD,
    combining marks stripped, casefold) as CONSECUTIVE words in their order,
    separated by any run of non-alphanumeric characters or by nothing (glued),
    with a word boundary before the first part and after the last.
    ``SampleHospital`` is heard in "sample hospital", "Sample-Hospital" and
    "samplehospital", never in "hospital sample" nor in "samplehospitals". A
    doctor token is the surname, so the surname must be said as is (a
    declined form such as "Kováčovej" is not the token, and gives
    ``Unknown``)."""
    parts = token_parts(token)
    if not parts or not text:
        return False
    body = r"[^0-9a-z]*".join(re.escape(p) for p in parts)
    pattern = r"(?<![0-9a-z])" + body + r"(?![0-9a-z])"
    return re.search(pattern, _heard_fold(text)) is not None


def _text(raw: dict, key: str) -> str | None:
    value = raw.get(key)
    return value if isinstance(value, str) and value.strip() else None


def classify(
    contract: Contract,
    raw: dict,
    text: str,
    *,
    doc_date: str,
    year_from_file_time: bool = False,
    day_from_file_time: bool = False,
) -> Classification:
    """The classification of a dated transcript in a README with the folder.

    ``doc_date`` comes from ``assess`` (already checked). Only README §3
    tokens fill Institution / Doctor / HospitalName (exact spelling, or the
    README spelling of the same token in another case); anything else is
    ``Unknown`` with a flag, never a review reason and never a vocabulary
    addition. A README token is kept only when it was heard
    (``heard_in_text``), else ``Unknown`` with ``NOT_HEARD_FLAG``. Subject
    follows the builder's rule (``subject_token``)."""
    raw = raw if isinstance(raw, dict) else {}
    reasons: list[str] = []
    flags: list[str] = [MONTH_DAY_FLAG] if year_from_file_time else []
    if day_from_file_time:
        flags.append(FILE_DAY_FLAG)
    known = contract.known_tokens

    def readme_token(label: str, token: str) -> str:
        if token == UNKNOWN:
            return token
        readme = token
        if readme not in known:
            same = [k for k in known if k.lower() == token.lower()]
            readme = same[0] if len(same) == 1 else ""
        if not readme:
            flags.append(
                f"{label} {token!r} is not a README token — filed as Unknown "
                "(a transcript is spoken, not printed)"
            )
        elif heard_in_text(readme, text):
            return readme
        else:
            flags.append(NOT_HEARD_FLAG.format(label=label, token=readme))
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
    other = other_person_named(contract.patient_display, text, contract.family_names)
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
