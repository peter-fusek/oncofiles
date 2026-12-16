"""The README filename standard for curated folders (#562).

    YYYYMMDD-PatientName-Institution-DocumentType-DoctorName-HospitalName[-Subject][-nn].ext

The date is a real calendar day, or ``YYYYMM00`` (#919, maintainer decision
2026-11-21) for a document whose printed date has only a month and a year:
day ``00`` with a month 01–12, never a ``00`` month and no other partial form.

Six mandatory hyphen-separated fields, every field CamelCase ASCII with no
diacritics, spaces or underscores, so ``basename.split('-')`` parses the whole
name. Missing values are the literal ``Unknown``; the position says which field
is missing. Target length ≤ 120 characters: truncate field 6 first, then 7.

Pure functions only — no I/O — so the invariants are cheap to lock in tests.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date

UNKNOWN = "Unknown"
MAX_LEN = 120
SUBJECT_MAX = 30

_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_FIELD_RE = re.compile(r"^[A-Za-z0-9]+$")
_NN_RE = re.compile(r"^\d{2}$")
# date-Patient-Institution-Type-Doctor-Hospital[-Subject][-nn].ext
_NAME_RE = re.compile(
    r"^(?P<date>\d{8})-(?P<patient>[A-Za-z0-9]+)-(?P<institution>[A-Za-z0-9]+)"
    r"-(?P<doc_type>[A-Za-z0-9]+)-(?P<doctor>[A-Za-z0-9]+)-(?P<hospital>[A-Za-z0-9]+)"
    r"(?:-(?P<subject>[A-Za-z][A-Za-z0-9]*))?(?:-(?P<nn>\d{2}))?\.(?P<ext>[a-z0-9]+)$"
)


PRECISION_DAY = "day"
PRECISION_MONTH = "month"
# Sidecar / text-note front-matter key of a month-precision date (#919)
PRECISION_KEY = "doc_date_precision"


def date_precision(token: str | None) -> str | None:
    """``day`` for a real calendar date ``YYYYMMDD``, ``month`` for ``YYYYMM00``
    with a month 01–12 (#919), None for anything else (``YYYY0000``, ``20271301``,
    ``20270230``, ``Unknown``, …). The ONE date rule of builder and checker."""
    m = _DATE_RE.match(token or "")
    if not m:
        return None
    year, month, day = (int(g) for g in m.groups())
    if not 1 <= month <= 12 or year < 1:
        return None
    if day == 0:
        return PRECISION_MONTH
    try:
        date(year, month, day)
    except ValueError:
        return None
    return PRECISION_DAY


def month_token(year_month: str) -> str:
    """``2027-03`` → ``20270300`` (the month-precision date token, #919)."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", year_month or "")
    token = f"{m.group(1)}{m.group(2)}00" if m else ""
    if date_precision(token) != PRECISION_MONTH:
        raise ValueError(f"invalid month {year_month!r} — must be YYYY-MM")
    return token


def iso_of(token: str) -> str | None:
    """The sidecar ``doc_date`` of a date token: ``2027-03-05`` for a day,
    ``2027-03`` for a month (#919), None for an invalid token."""
    precision = date_precision(token)
    if precision == PRECISION_DAY:
        return f"{token[:4]}-{token[4:6]}-{token[6:]}"
    if precision == PRECISION_MONTH:
        return f"{token[:4]}-{token[4:6]}"
    return None


def ascii_fold(value: str) -> str:
    """Strip diacritics: ``Nováková`` → ``Novakova``, ``Kôrnôk`` → ``Kornok``."""
    decomposed = unicodedata.normalize("NFKD", value or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def camel(value: str | None) -> str:
    """Turn free text into one CamelCase ASCII token; empty → ``Unknown``.

    Existing CamelCase is preserved (``SampleHospital`` stays), each word's first
    letter is upper-cased, and every non-alphanumeric character is a word break.
    ``Klinika klinickej onkológie`` → ``KlinikaKlinickejOnkologie``.
    """
    words = re.split(r"[^A-Za-z0-9]+", ascii_fold(value or ""))
    token = "".join(w[:1].upper() + w[1:] for w in words if w)
    return token or UNKNOWN


# Academic and professional titles (#900), folded lower case without dots.
# Slovak / Czech degrees and the usual international ones; a title is never a
# surname, so it is dropped wherever it stands (before or after the name).
TITLES = frozenset(
    {
        "mudr", "mddr", "mvdr", "pharmdr", "rndr", "phdr", "judr", "paeddr", "thdr",
        "thlic", "rsdr", "artd", "mgr", "mga", "bc", "bca", "ing", "arch", "phd", "csc",
        "drsc", "dsc", "dr", "mph", "mba", "mha", "msc", "bsc", "llm", "prim", "doc",
        "prof", "mudrmgr",
    }
)  # fmt: skip
# Titles that may be glued to the following name without a dot ("MUDrJana"):
# only their mixed-case spelling is recognised, so an all-caps surname such as
# "DRAHOS" is never cut. Longest first.
_GLUED_PREFIX = sorted(
    ("MUDr", "MDDr", "MVDr", "PharmDr", "RNDr", "PhDr", "JUDr", "PaedDr", "ThDr", "Mgr",
     "Ing", "Bc", "Doc", "Prof", "Prim", "Dr", "PhD"),
    key=len,
    reverse=True,
)  # fmt: skip
# Titles glued after a name ("KovacovaPhD"), in their usual spelling.
_GLUED_SUFFIX_RE = re.compile(r"(?<=[^\W\d_])(?:PhD|CSc|DrSc|MPH|MBA|MHA|MSc)$")
_PHD_SPACED_RE = re.compile(r"\bPh\.\s*D\.?", re.I)


def _strip_glued(word: str) -> str:
    """``MUDrMgrJana`` → ``Jana``; ``KovacovaPhD`` → ``Kovacova``; others unchanged."""
    changed = True
    while changed and word:
        changed = False
        for t in _GLUED_PREFIX:
            if len(word) > len(t) and word.startswith(t) and word[len(t)].isupper():
                word, changed = word[len(t) :], True
                break
        m = _GLUED_SUFFIX_RE.search(word)
        if m and m.start() > 0:
            word, changed = word[: m.start()], True
    return word


def _is_title(word: str) -> bool:
    return ascii_fold(word).lower().replace(".", "") in TITLES


def _name_words(segment: str) -> list[str]:
    """The words of ``segment`` that are not titles, initials or numbers.

    Dots and whitespace separate words (``MUDr.Mgr.Jana`` → three words); a
    hyphen does not, so a double-barrelled surname stays one word."""
    out = []
    for raw in re.split(r"[\s.]+", segment):
        word = re.sub(r"[^\w-]", "", raw).strip("-_")
        if not word or any(c.isdigit() for c in word) or _is_title(word):
            continue
        stripped = _strip_glued(word)
        # A title glued on means the whole name may be glued ("MUDrJanaNova"):
        # then every lower→upper case change is a word break too.
        parts = _split_camel(stripped) if stripped != word else [stripped]
        for part in parts:
            if len(part) >= 2 and not _is_title(part):  # a lone initial is no surname
                out.append(part)
    return out


def _split_camel(word: str) -> list[str]:
    parts, cur = [], ""
    for i, c in enumerate(word):
        if cur and c.isupper() and word[i - 1].islower():
            parts.append(cur)
            cur = ""
        cur += c
    return [*parts, cur] if cur else parts


def doctor_surname(value: str | None) -> str:
    """The surname as printed (diacritics kept) without any title (#900); '' if none.

    One function for the filename doctor field and the README vocabulary
    (#854): ``MUDr. Mgr. Jana Kováčová, PhD.`` → ``Kováčová``,
    ``MUDr.Mgr.Jana Nová-Kováčová`` → ``Nová-Kováčová``,
    ``Kováčová, Jana (MUDr. Mgr., PhD.)`` → ``Kováčová``. Titles are matched
    without regard to case or dots, spaced or glued, before or after the name.
    The surname is the last remaining word, except in the ``Surname, Given``
    form (a single word before the first comma, more name words after it).
    """
    if not value or not isinstance(value, str) or not value.strip():
        return ""
    text = re.sub(r"\(.*?\)|\[.*?\]", " ", value)
    text = _PHD_SPACED_RE.sub(" PhD ", text)
    segments = [w for w in (_name_words(s) for s in text.split(",")) if w]
    if not segments:
        return ""
    first = segments[0]
    if len(first) == 1 and len(segments) > 1:
        return first[0]  # "Surname, Given"
    return first[-1]


def surname_text(value: str | None) -> str:
    """The surname as printed (diacritics kept, no titles); '' when there is none.

    Accepts ``Surname, Given (titles)`` (the sidecar form) or ``Titles Given Surname``;
    see ``doctor_surname`` (#900).
    """
    return doctor_surname(value)


def surname_token(value: str | None) -> str:
    """Doctor field: surname only, no titles. ``MUDr. Jana Kováčová`` → ``Kovacova``.

    An all-caps printed surname gets the README spelling (``KOVÁČOVÁ`` → ``Kovacova``).
    """
    surname = doctor_surname(value)
    if surname.isupper():
        surname = "-".join(p.capitalize() for p in surname.split("-"))
    return camel(surname)


def has_title(token: str | None) -> bool:
    """A filename / vocabulary token that still carries a title (#900): never file it."""
    if not token:
        return False
    return _is_title(token) or _strip_glued(token) != token


@dataclass(frozen=True)
class NameFields:
    date: str  # YYYYMMDD, or YYYYMM00 for a month-precision date (#919)
    patient: str
    institution: str
    doc_type: str
    doctor: str
    hospital: str
    subject: str | None = None
    nn: int | None = None


def _clean(value: str | None) -> str:
    token = camel(value) if value and not _FIELD_RE.match(value) else (value or UNKNOWN)
    return token


# An ID-like digit run (accession / record / barcode numbers) in a subject (#919).
_ID_RUN_RE = re.compile(r"\d{6,}")
# A calendar year, optionally with the month word just before it, in a
# subject (feedback 2026-12-15: a heard "chemo control November 2025" became
# ``ChemoControlNov2025`` on a document of another month and year). The
# document's date lives in the date field; a subject never repeats or
# contradicts it. Month words are matched as CamelCase words after ``camel``
# (folded): English names and abbreviations, Slovak and Czech names in their
# nominative and genitive forms.
_SUBJECT_MONTHS = sorted(
    (
        "January", "February", "March", "April", "May", "June", "July", "August",
        "September", "October", "November", "December",
        "Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec",
        "Januar", "Januara", "Februar", "Februara", "Marec", "Marca", "Aprila", "Maj", "Maja",
        "Juna", "Jula", "Augusta", "Septembra", "Oktober", "Oktobra", "Novembra", "Decembra",
        "Leden", "Ledna", "Unor", "Unora", "Brezen", "Brezna", "Duben", "Dubna", "Kveten",
        "Kvetna", "Cerven", "Cervna", "Cervenec", "Cervence", "Srpen", "Srpna", "Zari",
        "Rijen", "Rijna", "Listopad", "Listopadu", "Prosinec", "Prosince",
    ),
    key=len,
    reverse=True,
)  # fmt: skip
_SUBJECT_YEAR_RE = re.compile(
    r"(?:(?:" + "|".join(_SUBJECT_MONTHS) + r")|(?<!\d))(?:19|20)\d{2}(?!\d)"
)


def subject_token(value: str | None) -> str | None:
    """The optional Subject field (#919), or None when nothing usable is left.

    One rule shared by the builder and the checker (``_NAME_RE`` wants a
    subject that starts with a letter, and reads two bare digits as ``nn``):

    * free text → one CamelCase ASCII token (``camel``);
    * an ID-like digit run (six or more digits) is dropped wherever it stands;
    * a calendar year (19xx / 20xx), with a month word right before it, is
      dropped: the date belongs to the date field, never to the subject;
    * a leading digit run is dropped (``2. cyklus`` → ``Cyklus``), so an
      all-digit subject (``12``, ``2027``) leaves nothing and is omitted;
    * at most ``SUBJECT_MAX`` characters; ``Unknown`` or empty → None.
    """
    if not value or not isinstance(value, str):
        return None
    token = camel(value)
    if token == UNKNOWN:
        return None
    token = _ID_RUN_RE.sub("", token)
    token = _SUBJECT_YEAR_RE.sub("", token)
    token = re.sub(r"^\d+", "", token)[:SUBJECT_MAX]
    if not token or token == UNKNOWN:
        return None
    return token


def build_filename(fields: NameFields, ext: str, *, max_len: int = MAX_LEN) -> str:
    """Build a standard filename. Raises ValueError on an invalid date.

    The date must be a real ``YYYYMMDD`` or a month-precision ``YYYYMM00``
    (``date_precision``, #919). ``Unknown`` is not accepted for the date: a
    document with no reliable clinical date stays in the inbox for review
    (README §5), it does not get a placeholder date.
    """
    if date_precision(fields.date) is None:
        raise ValueError(f"invalid document date {fields.date!r} — must be YYYYMMDD or YYYYMM00")
    ext = (ext or "").lower().lstrip(".")
    if not re.fullmatch(r"[a-z0-9]+", ext):
        raise ValueError(f"invalid extension {ext!r}")
    head = [
        fields.date,
        _clean(fields.patient),
        _clean(fields.institution),
        _clean(fields.doc_type),
        _clean(fields.doctor),
    ]
    hospital = _clean(fields.hospital)
    subject = subject_token(fields.subject)
    suffix = f"-{fields.nn:02d}" if fields.nn else ""
    tail = f"{suffix}.{ext}"

    def _assemble(h: str, s: str | None) -> str:
        parts = [*head, h] + ([s] if s else [])
        return "-".join(parts) + tail

    name = _assemble(hospital, subject)
    if len(name) > max_len:  # truncate field 6 first …
        over = len(name) - max_len
        hospital = hospital[: max(1, len(hospital) - over)]
        name = _assemble(hospital, subject)
    if len(name) > max_len and subject:  # … then field 7
        over = len(name) - max_len
        subject = subject[: len(subject) - over] or None
        name = _assemble(hospital, subject)
    return name


def parse_filename(name: str) -> NameFields | None:
    """Parse a standard filename; None if it does not follow the standard."""
    m = _NAME_RE.match(name or "")
    if not m or date_precision(m.group("date")) is None:
        return None
    nn = m.group("nn")
    return NameFields(
        date=m.group("date"),
        patient=m.group("patient"),
        institution=m.group("institution"),
        doc_type=m.group("doc_type"),
        doctor=m.group("doctor"),
        hospital=m.group("hospital"),
        subject=m.group("subject"),
        nn=int(nn) if nn else None,
    )


def month_of_standard_name(name: str | None) -> str | None:
    """``YYYY-MM`` when ``name`` is a standard name with a ``YYYYMM00`` date token
    (a Google-native title without extension included), else None (#919). The
    name of an original IS its precision record: an original is never written."""
    fields = parse_filename(name or "") or parse_filename(f"{name}.{NATIVE_EXT}")
    if fields and date_precision(fields.date) == PRECISION_MONTH:
        return f"{fields.date[:4]}-{fields.date[4:6]}"
    return None


GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."
# Extension the runner builds a Google-native name with and then strips (#919):
# a Google Doc's title has no extension through the Drive API.
NATIVE_EXT = "gdoc"


def is_google_native(mime: str | None) -> bool:
    return bool(mime) and mime.startswith(GOOGLE_NATIVE_PREFIX)


def is_standard(name: str, *, patient_token: str | None = None, mime: str | None = None) -> bool:
    """Does ``name`` follow the README standard?

    ``mime`` (#919): a Google-native file (``application/vnd.google-apps.*``)
    has no extension through the Drive API, so its title is standard when the
    fields are valid without one. Without ``mime`` the extension is required,
    as before.
    """
    fields = parse_filename(name)
    if fields is None and is_google_native(mime) and name and not name.endswith("."):
        fields = parse_filename(f"{name}.{NATIVE_EXT}")
    if fields is None:
        return False
    return patient_token is None or fields.patient == patient_token


def with_collision_suffix(name: str, taken: set[str]) -> str:
    """Return ``name`` or the first ``-02``, ``-03``… variant not in ``taken``."""
    if name not in taken:
        return name
    fields = parse_filename(name)
    if fields is None:
        raise ValueError(f"not a standard filename: {name!r}")
    ext = name.rsplit(".", 1)[1]
    for n in range(2, 100):
        candidate = build_filename(
            NameFields(**{**fields.__dict__, "nn": n}),
            ext,
        )
        if candidate not in taken:
            return candidate
    raise ValueError(f"no free collision suffix for {name!r}")
