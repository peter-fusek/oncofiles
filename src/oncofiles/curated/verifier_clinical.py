"""Generic deterministic verifier for the non-lab kinds (#726 item 4, #711 phase 2b).

The local model (``curated.llm_extract_clinical``) says what is printed; this
module decides trust, exactly like ``curated.verifier`` does for lab values,
and with the same rule: NO layout knowledge. An item becomes ``machine`` only
when all of these hold:

* its evidence passage occurs verbatim on the page (whitespace normalised);
* every key token the model returned occurs inside that evidence: diagnosis
  text, code, site and stage; marker, variant, result and method; regimen,
  line and intent; drug, unit and route; lesion label, unit and description;
  vaccine and dose; allergy text, substance and reaction; screening test and
  result (#815).
  Numbers (dose, lesion size) must occur as whole numbers OUTSIDE the label,
  the unit and any date of the evidence, so "S7" never yields a 7 mm lesion
  and "12.3.2027" never yields a dose of 12;
* every date is printed on the page AND inside the evidence, and is not a
  birth date (README contract / patient context);
* a biomarker label maps to a ``fact_codes`` genetic_variant / biomarker code
  (vocabulary is data); a lesion size has a printed, convertible unit
  (mm, cm; cm → mm is an exact ×10) printed right after the size's numbers
  inside the evidence ("23 x 18 mm"), never just somewhere in it.

Anything else stays ``unverified`` with reason codes. Nothing is ever filled
in: a field the model left empty stays empty. Only a measured or seen value
without a printed date may take the document date (the date the report states
it, ``date_source = document``, as the lab verifier does), and only on a
document of the kind that reports it (#1095, ``DOCUMENT_DATE_CATEGORIES``): a
biomarker result on a pathology / genetics / lab document, a lesion size, an
imaging finding or conclusion on an imaging report. The same value restated
in the history of another document (a referral, a visit note) gets no date
and stays ``unverified`` with ``date_missing``.

A lesion label and a finding site (#1095) are checked word by word: every
word of the label must occur inside the evidence (the organ may open the
sentence and the segment come later), never only the label as one string.
A lesion's previous size ("13mm/p.8mm") must occur inside the evidence like
the size itself; a lesion item that only repeats another lesion's previous
size on the same evidence is dropped (``drop_previous_size_lesions``).

A lesion, finding or conclusion names its examination (#1104): the
examination's date must be printed on the page and inside ``date_evidence``
(the block heading line, "CT staging: <date>") or the item's own evidence, and
the examination words inside either. Such an item is dated by its examination
(``date_source = examination``) and gets an examination identity
(``curated.imaging_exam``). Its ``context`` follows the document category
(``context_of``): only an examination's own report (imaging) may hold
``this_examination``, a request is ``history``. The document date is lent only
to ``this_examination`` items: a quoted examination without a printed date
stays ``date_missing``, never dated by the visit.

A radiology report names the examination it reports once, in its header
(#1104 v15, an ``examinations`` item: name in the evidence, date printed on the
page and inside ``date_evidence``, the same check as above). Its findings
rarely repeat that name next to themselves, so ``adopt_report_examination``
links, per document, every ``this_examination`` item without a verified
examination of its own to the report's ONE own examination (two or more:
never a pick) and dates it by that examination's printed date. An item that
names an examination keeps it only when the name and date match the report's
own; anything else stays as it was.

An item of a long page read in parts (#1104 v16) may stand under a block
heading that its part saw only as "Context". When its own reference fails
only because the heading is not in its evidence or date line (or it names the
examination without a date), the verifier looks for the ONE line of the page
that holds the examination's words and a printed date (the given date, when
it gave one): that line becomes its ``date_evidence``
(``derived.date_evidence_from = page_heading``) and the same checks run again.
Two such lines with different dates: never a pick. The date is always one
printed on the line naming the examination, never computed.

An imaging item needs an imaging examination (#1158): after the report's
examination adopted its items, a lesion / finding / conclusion whose printed
examination name holds no imaging modality (a physical examination line, an
endoscopy), or that names none on a document that is not an imaging report,
is dropped (``drop_not_imaging``, counted as ``not_imaging_examination``).
A "- " bullet naming no examination takes the dated modality header line
directly above its bullet block (``bullet_header``). Day/month/year dates
with slashes read like dotted ones; a two-digit year only when anchored.

A visit transcript (#1473, ``verify_spoken_item``) is held to the same rules
on the spoken words: the evidence (times and speaker labels the model copied
removed) must be said as one verbatim passage or as up to four verbatim
pieces of nearby turns (the #1353 exercise rule, ``verifier_exercise.
spoken_evidence``), else the item is dropped; a date is kept only when said
inside the evidence; no document date is ever lent; every item stays
``unverified`` with ``spoken_transcript``.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from oncofiles.curated import roman_month
from oncofiles.curated import verifier as _lab_verifier
from oncofiles.curated.reread_verify import date_printed
from oncofiles.curated.verifier import (
    _birth_isos,
    _value_pattern,
    anchor_two_digit_year,
    parse_printed_date,
    ws,
)

# 2: reasoning-channel items never machine; 3: printed date forms "5.3.27"
# and month names ("5. marca 2027", "marec 2027", Slovak and Czech) parse;
# 4: lesion sizes — "x" / "×" separated dimensions, decimal comma, the unit
# printed after the numbers ("2,3 x 1,8 cm") or once per dimension; a size
# with no printed unit is ``unit_missing`` (never guessed) (#773); 5: the
# general-health kinds vaccinations, allergies and screenings, same generic
# rules (every returned token and date inside the evidence) (#815); 6: the
# document date only on a document of the fitting category, a lesion label /
# finding site checked word by word, the previous size of a lesion inside the
# evidence, imaging findings and conclusions (#1095); 7: the examination of a
# lesion / finding / conclusion (name + date printed in ``date_evidence``, the
# block heading line counts) dates it and gives it an examination identity, its
# context follows the document category (a request is history), and the
# document date is only ever lent to this examination's own report (#1104);
# 8: a radiology report's own examination (``examinations`` item) is verified
# like an item's examination and anchors the report's this_examination items
# that name none or name the same one (``adopt_report_examination``, #1104);
# 9: an item whose examination reference fails only on its heading line takes
# the ONE page line holding the examination's words and date (#1104 v16);
# 10: examination names are matched with diacritics folded and only by their
# significant words; the page heading may be long (its date stands right next
# to the name) or print the date on the next short line (#1104 v17);
# 11: an examination without a date of its own takes the block's date line
# ABOVE its heading (``date_above``; separator-like lines only in between),
# also the report's own examination (#1104 v18);
# 12: evidence quoted from a markdown table row is found with table syntax as
# whitespace, inside one row only, never across two rows, and only on word /
# number boundaries (the lab verifier's ``evidence_match``, #812);
# 13: day/month/year dates with "/" ("21/11/2031") read like the dotted form,
# a two-digit year ("7/11/31") only when anchored (``anchor_two_digit_year``,
# never a guessed century); an imaging item (lesion / finding / conclusion)
# whose examination names no imaging modality (a physical examination, an
# endoscopy) is dropped as ``not_imaging_examination`` (``drop_not_imaging``);
# a "- " bullet item without an examination of its own takes the dated
# modality header line right above its bullet block (``bullet_header``)
# (#1158)
# 14: a date printed with a Roman-numeral month ("21.XI.2031", "XI.2031") reads
# exactly like its numeric month (``roman_month``): parsed, found on the page
# and in the evidence, and blanked as a date, never read as a number (#1168)
# 16: visit transcripts (#1473, ``verify_spoken_item``): the evidence is
# matched against the spoken words only (times and speaker labels the model
# copied are removed first), one verbatim passage or up to four verbatim
# pieces of nearby turns joined by " ... " (the #1353 exercise rule); an item
# whose evidence is not said that way is dropped, never stored; a date not
# said inside the evidence (or a birth date) is not kept; no document date is
# lent; a relative time said as words (``when_as_spoken``) stays undated with
# ``date_missing``; every item keeps ``spoken_transcript``
# 18: a biomarker's method may come from its own printed line (``method_evidence``,
# e.g. the method heading above a result table, #1447): the line must be on the
# page and hold ``method_as_printed``; the method then need not be inside the
# item's own evidence (no stitched " ... " quote needed); ``specimen_as_printed``
# follows the same rule; the specimen and method codes come from the model
# (``sample_codes``), so results of different specimens are told apart
# 19: a biomarker's specimen that is in neither the evidence nor the method line
# is dropped from the item (``derived.dropped_fields``), never a reason; the
# specimen / method codes are the model's (``sample_codes``), no word lists (#1447)
CLINICAL_VERIFIER_VERSION = 20

# answer key -> fields whose (non-empty) value must occur inside the evidence
TOKEN_FIELDS: dict[str, tuple[str, ...]] = {
    "diagnoses": ("text_as_printed", "code_as_printed", "site_as_printed", "stage_as_printed"),
    "biomarkers": (
        "marker_as_printed", "variant_as_printed", "result_as_printed", "method_as_printed",
        "specimen_as_printed",
    ),
    "treatment_courses": ("regimen_as_printed", "line_as_printed", "intent_as_printed"),
    "cycles": ("regimen_as_printed", "cycle_as_printed", "reason_as_printed", "when_as_spoken"),
    "medications": ("drug_as_printed", "unit_as_printed", "route_as_printed", "cycle_as_printed"),
    "procedures": ("description_as_printed",),
    "lesions": (
        "lesion_as_printed", "unit_as_printed", "description_as_printed", "compared_to",
        "organ_as_printed", "side_as_printed", "segment_as_printed",
    ),
    "planned": ("description_as_printed", "when_as_spoken"),
    "vaccinations": ("vaccine_as_printed", "dose_as_printed"),
    "allergies": ("text_as_printed", "substance_as_printed", "reaction_as_printed"),
    "screenings": ("test_as_printed", "result_as_printed"),
    "findings": ("site_as_printed", "finding_as_printed"),
    "conclusions": ("text_as_printed", "response_as_printed"),
    "examinations": (),  # its name and date are checked by ``_examination``
}  # fmt: skip
# labels checked word by word (#1095): organ, side and segment are printed in
# one sentence but not always next to each other ("V pľúcach vpravo ... S8")
WORD_FIELDS = frozenset({
    ("lesions", "lesion_as_printed"), ("lesions", "organ_as_printed"),
    ("lesions", "side_as_printed"), ("lesions", "segment_as_printed"),
    ("findings", "site_as_printed"),
})  # fmt: skip
# "np." / "napr." ("for example") in the evidence: the size or finding is an
# example the report gives, recorded as ``is_example`` (#1095 follow-up)
_EXAMPLE_MARK = re.compile(r"(?<![^\W_])(?:np|napr)\.", re.I)
# The kinds that may take the document date when no date of their own is
# printed, and the document categories that report them (#1095). A value of
# such a kind restated on any other document gets no date (``date_missing``).
DOCUMENT_DATE_CATEGORIES: dict[str, frozenset[str]] = {
    "biomarkers": frozenset({"pathology", "genetics", "hereditary_genetics", "labs"}),
    "lesions": frozenset({"imaging"}),
    "findings": frozenset({"imaging"}),
    "conclusions": frozenset({"imaging"}),
}
# #1104: the kinds that name their examination, the document categories that
# ARE an examination's report (its items may be this_examination and take the
# document date) and the categories whose restated examinations are history
EXAM_KINDS = frozenset({"lesions", "findings", "conclusions"})
REPORT_CATEGORIES = frozenset({"imaging"})
REQUEST_CATEGORIES = frozenset({"referral"})
THIS, QUOTED, HISTORY = "this_examination", "quoted_examination", "history"
DATE_FIELDS: dict[str, tuple[str, ...]] = {
    "diagnoses": ("date_as_printed",),
    "biomarkers": ("date_as_printed",),
    "treatment_courses": ("start_date_as_printed", "end_date_as_printed"),
    "cycles": ("date_as_printed",),
    "medications": ("start_date_as_printed", "end_date_as_printed"),
    "procedures": ("date_as_printed", "end_date_as_printed"),
    "lesions": ("date_as_printed",),
    "planned": ("date_as_printed",),
    "vaccinations": ("date_as_printed",),
    "allergies": ("date_as_printed",),
    "screenings": ("date_as_printed",),
    "findings": ("date_as_printed",),
    "conclusions": ("date_as_printed",),
    "examinations": (),  # ``exam_date_as_printed``, checked by ``_examination``
}
REASONS = (
    "evidence_not_found",
    "<field>_not_in_evidence",  # e.g. drug_not_in_evidence, variant_not_in_evidence
    "dose_not_in_evidence",  # dose digits not in the evidence (outside drug, unit, dates)
    "size_not_in_evidence",  # lesion size digits not in the evidence (outside label, dates)
    "previous_size_not_in_evidence",  # a lesion's previous size not in the evidence (#1095)
    "date_unparsed",
    "date_not_printed",  # not on the page at all
    "date_not_in_evidence",  # on the page, but not inside the item's evidence
    "date_missing",  # lesion / biomarker / finding / conclusion without a printed date, and
    # no document date or a document of another category (a restated value, #1095);
    # also a transcript item whose time was said only relatively (#1473)
    "birth_date",
    # #1104: the examination of a lesion / finding / conclusion
    "date_evidence_not_found",  # the date evidence line is not on the page
    "method_evidence_not_found",  # a biomarker's method line is not on the page (#1447)
    "exam_not_in_evidence",  # examination words not in the evidence nor the date evidence
    "exam_date_unparsed",
    "exam_date_not_printed",
    "exam_date_not_in_evidence",
    "exam_date_imprecise",  # only a year: no examination date
    "exam_date_without_exam",  # an examination date without a printed examination name
    # that names a modality (e.g. a visit heading's date): no examination date
    "exam_date_conflict",  # the item's own date and its examination's date differ
    "label_unmapped",  # biomarker label without a fact_codes alias (review → add data)
    "label_fuzzy",
    "label_not_biomarker",  # the label maps to a lab / tumour-marker code
    "unit_unconvertible",  # lesion size unit other than mm / cm, or mixed / conflicting units
    "unit_missing",  # lesion size without any printed unit (never guessed)
    "unit_not_in_evidence",  # the lesion unit is not printed right after the size's numbers
    # ("uzol 23 x 18, pečeň 15 cm" never makes 23 x 18 a size in cm)
    "implausible",
    "ocr_uncertain",  # "[?]" in the evidence
    "handwritten",  # source reasons, carried from the document
    "cowork_ocr",
    "spoken_transcript",  # a visit transcript (speech to text), never machine
    "typed_text",  # a typed text note, never printed (#1554)
)
# a transcript date with one of these reasons is not kept (#1473)
SPOKEN_DATE_FAILS = frozenset({"date_not_printed", "date_not_in_evidence", "birth_date"})
BIOMARKER_CATEGORIES = ("genetic_variant", "biomarker")
LESION_MM_MAX = 1000.0  # a lesion size above 1 m is a misread, never a measurement
SIZE_UNITS_MM = {"mm": 1, "cm": 10}  # printed length unit -> exact factor to mm
_SIZE_UNIT = re.compile(r"(?<![^\W\d_])(mm|cm)(?![\w²³])", re.I)
_SIZE_SEP = "[x×*]"  # dimension separators as printed: "23 x 18", "23×18", "23*18"

_NUMERIC = re.compile(r"\d+(?:[.,]\d+)?")
_MONTH_YEAR = re.compile(r"^\s*(\d{1,2})\s*[./]\s*((?:19|20)\d{2})\s*$")
_YEAR = re.compile(r"^\s*((?:19|20)\d{2})\s*$")
_DMY2 = re.compile(r"^\s*(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{2})\s*$")  # "5.3.27"
# day/month/year with slashes (#1158): "21/11/2031"; "7/11/31" only anchored
_DMY_SLASH = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*$")
_DMY2_SLASH = re.compile(r"^\s*(\d{1,2})/(\d{1,2})/(\d{2})\s*$")
_SLASH_DATE = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})(?![\d/])")
_NAMED = re.compile(r"^\s*(?:(\d{1,2})\.\s*)?([^\W\d_]+)\s+((?:19|20)\d{2})\s*$")
# Slovak and Czech month names (nominative, genitive, locative), without
# diacritics: a printed form, so data, not layout.
_MONTHS = {
    w: n
    for n, words in enumerate((
        "januar januara januari leden ledna lednu",
        "februar februara februari unor unora unoru",
        "marec marca marci brezen brezna breznu",
        "april aprila aprili duben dubna dubnu",
        "maj maja maji kveten kvetna kvetnu",
        "jun juna juni cerven cervna cervnu",
        "jul jula juli cervenec cervence cervenci",
        "august augusta auguste srpen srpna srpnu",
        "september septembra septembri zari",
        "oktober oktobra oktobri rijen rijna rijnu",
        "november novembra novembri listopad listopadu",
        "december decembra decembri prosinec prosince prosinci",
    ), 1)
    for w in words.split()
}  # fmt: skip
_DATE_LIKE = re.compile(
    r"(?<![\d/])\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})(?![\d/])"
    r"|\d{1,2}\.\s?\d{1,2}\.\s?\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s?[./]\s?(?:19|20)\d{2}"
    r"|\b\d{1,2}:\d{2}\b"
    # #1168: a Roman-numeral month, as printed ("21.XI.2031", "XI.2031")
    rf"|{roman_month.DAY_DATE}|{roman_month.MONTH_YEAR}"
)
_NAMED_LIKE = re.compile(r"(?<!\w)(?:\d{1,2}\.\s*)?([^\W\d_]+)\s+(?:19|20)\d{2}(?!\d)")
_ICD = re.compile(r"^[A-Z]\d{2}(?:\.\d{1,2})?[A-Z]?$")
_CANCER = re.compile(
    r"karcin|carcin|zhubn|malígn|malign|nádor|tumor|sarkóm|sarcom|lymfóm|lymphom|leukém"
    r"|leukaem|melanóm|melanom|blastóm|blastom|myelóm|myelom",
    re.I,
)
_SUSPECTED = re.compile(r"\bsusp|suspekt|podozren|\bv\.\s?s\.|\bsuspected\b", re.I)
_INTENTS = (  # printed stem -> FHIR-ish intent; neoadjuvant before adjuvant
    ("neoadjuv", "neoadjuvant"), ("adjuv", "adjuvant"), ("paliat", "palliative"),
    ("palliat", "palliative"), ("kurat", "curative"), ("curat", "curative"),
)  # fmt: skip
_ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
_UCUM = {  # printed dose unit (lower, no spaces) -> UCUM
    "mg/m2": "mg/m2", "mg/m²": "mg/m2", "mg/kg": "mg/kg", "mg": "mg", "g": "g",
    "g/m2": "g/m2", "g/m²": "g/m2", "µg": "ug", "ug": "ug", "mcg": "ug", "ml": "mL",
    "µg/kg": "ug/kg", "ug/kg": "ug/kg", "mg/h": "mg/h", "ml/h": "mL/h",
}  # fmt: skip
_TNM_T = re.compile(r"(?<![A-Za-z])(yc|yp|c|p|r)?T(is|[0-4xX])([a-d])?(?![A-Za-z0-9])")
_TNM_N = re.compile(r"(?<![A-Za-z])(?:yc|yp|c|p|r)?N([0-3xX])([a-c])?(?![A-Za-z0-9])")
_TNM_M = re.compile(r"(?<![A-Za-z])(?:yc|yp|c|p)?M([01xX])([a-c])?(?![A-Za-z0-9])")
_STAGE_GROUP = re.compile(r"(?:štádium|stádium|stage|št\.)\s*([0IV]{1,4}[A-C]?\d?)", re.I)


def _short(field: str) -> str:
    return field.removesuffix("_as_printed")


def _month_number(word: str) -> int | None:
    plain = unicodedata.normalize("NFD", word.lower())
    return _MONTHS.get("".join(c for c in plain if not unicodedata.combining(c)))


def _month_first(first: str, second: str, year: str) -> bool:
    """A slash date that can only be read month first ("11/23/2031", an English
    letter, #1706): the second number is a day above twelve. Four-digit year only."""
    return len(year) == 4 and 1 <= int(first) <= 12 < int(second) <= 31


def prints_month_first(text: str | None) -> bool:
    return any(_month_first(*m.groups()) for m in _SLASH_DATE.finditer(text or ""))


def slash_as_dots(text: str | None) -> str:
    """``text`` with every slash date written with dots, day first
    ("21/11/2031" and "11/21/2031" → "21.11.2031"), for the printed-date
    lookups (#1158, #1706)."""

    def dotted(m: re.Match) -> str:
        a, b, y = m.groups()
        return f"{b}.{a}.{y}" if _month_first(a, b, y) else f"{a}.{b}.{y}"

    return _SLASH_DATE.sub(dotted, text or "")


def day_printed(iso: str, text: str) -> bool:
    """``reread_verify.date_printed``, also for a day printed with slashes."""
    return date_printed(iso, text) or (
        "/" in (text or "") and date_printed(iso, slash_as_dots(text))
    )


def parse_any_date(
    printed: str | None, *, page: str | None = None, document_date: str | None = None
) -> tuple[str | None, str | None]:
    """(iso, precision): '5.3.2027' / '5.3.27' / '21/11/2031' / '5. marca 2027'
    → ('2027-03-05', 'day'), '03/2027' / 'marec 2027' → ('2027-03', 'month'),
    '2027' → ('2027', 'year'). Never guesses a day or a year. A slash date with
    a two-digit year ('7/11/31', #1158) is read only when ``page`` prints that
    day with a four-digit year or it is the ``document_date``
    (``verifier.anchor_two_digit_year``); otherwise unparsed. A slash date that
    can only be month first ('11/23/2031') is read so, and on a ``page`` that
    prints one a date that reads both ways ('5/6/2031') stays unparsed (#1706)."""
    if not printed:
        return None, None
    # #1168: a Roman-numeral month reads as its number ("21.XI.2031", "XI.2031")
    printed = roman_month.normalise(printed, month_only=True)
    full = parse_printed_date(printed)
    if full:
        return full, "datetime" if "T" in full else "day"
    if m := _DMY_SLASH.match(printed):
        a, b, year = m.groups()
        d, mo, y = int(a), int(b), int(year)
        if _month_first(a, b, year):
            d, mo = mo, d
        elif d != mo and max(d, mo) <= 12 and prints_month_first(page):
            return None, None
        try:
            return date(y, mo, d).isoformat(), "day"
        except ValueError:
            return None, None
    if m := _DMY2_SLASH.match(printed):
        if page is None and document_date is None:
            return None, None
        d, mo, yy = m.groups()
        anchored = anchor_two_digit_year(f"{d}.{mo}.{yy}", slash_as_dots(page), document_date)
        return (anchored[0][:10], "day") if anchored else (None, None)
    if m := _DMY2.match(printed):  # two-digit year: 00-68 → 20xx (strptime's %y)
        d, mo, yy = (int(g) for g in m.groups())
        try:
            return date(2000 + yy if yy <= 68 else 1900 + yy, mo, d).isoformat(), "day"
        except ValueError:
            return None, None
    if (m := _NAMED.match(printed)) and (month := _month_number(m.group(2))):
        year = int(m.group(3))
        if m.group(1) is None:
            return f"{year:04d}-{month:02d}", "month"
        try:
            return date(year, month, int(m.group(1))).isoformat(), "day"
        except ValueError:
            return None, None
    if m := _MONTH_YEAR.match(printed):
        month, year = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return f"{year:04d}-{month:02d}", "month"
        return None, None
    if m := _YEAR.match(printed):
        return m.group(1), "year"
    return None, None


def _blank_all(text: str, needle: str | None) -> str:
    """``text`` with every case-insensitive occurrence of ``needle`` blanked."""
    n = ws(needle)
    if not n:
        return text
    return re.sub(re.escape(n), lambda m: " " * len(m.group(0)), text, flags=re.I)


def _numbers_in(numbers: str, evidence: str, *, blank=()) -> bool:
    """Every number of ``numbers`` occurs whole in ``evidence`` outside the
    ``blank`` strings and outside any date or time."""
    rest = evidence
    for b in blank:
        rest = _blank_all(rest, b)
    rest = _DATE_LIKE.sub(lambda m: " " * len(m.group(0)), rest)
    rest = _NAMED_LIKE.sub(  # "5. marca 2027", only when the word is a month name
        lambda m: " " * len(m.group(0)) if _month_number(m.group(1)) else m.group(0), rest
    )
    found = _NUMERIC.findall(numbers or "")
    return bool(found) and all(_value_pattern(n).search(rest) for n in found)


def _num(s: str | None) -> float | None:
    if not s or not re.fullmatch(r"\s*\d+(?:[.,]\d+)?\s*", s):
        return None
    return float(s.strip().replace(",", "."))


def _check_date(printed: str, *, evidence: str, page: str, births: set[str], reasons: list,
                document_date: str | None = None):  # fmt: skip
    iso, precision = parse_any_date(printed, page=page, document_date=document_date)
    if iso is None:
        reasons.append("date_unparsed")
        return None
    # a day with a Roman month (#1168) is a numeric day: read on the page by date
    if precision in ("day", "datetime") and not re.search(
        r"[^\W\d_]", roman_month.normalise(printed)
    ):
        on_page, in_evidence = day_printed(iso[:10], page), day_printed(iso[:10], evidence)
    else:  # month / year, or a day with a month name: the printed form itself
        # (a Roman month as its number on both sides, #1168: "XI.2031" == "11.2031")
        def rn(text: str) -> str:
            return roman_month.normalise(text, month_only=True)

        needle = re.compile(rf"(?<!\w){re.escape(ws(rn(printed)))}(?!\w)", re.I)
        on_page, in_evidence = bool(needle.search(rn(page))), bool(needle.search(rn(evidence)))
    if not on_page:
        reasons.append("date_not_printed")
    elif not in_evidence:
        reasons.append("date_not_in_evidence")
    if any(b.startswith(iso[:10]) for b in births):
        reasons.append("birth_date")
    return {"iso": iso, "precision": precision, "printed": ws(printed)}


def parse_stage(printed: str | None) -> dict:
    """Parts of a printed stage string; only substrings that are printed."""
    if not printed:
        return {}
    out: dict = {}
    if m := _TNM_T.search(printed):
        out["prefix"], out["t"] = m.group(1), f"T{m.group(2)}{m.group(3) or ''}"
    if m := _TNM_N.search(printed):
        out["n"] = f"N{m.group(1)}{m.group(2) or ''}"
    if m := _TNM_M.search(printed):
        out["m"] = f"M{m.group(1)}{m.group(2) or ''}"
    if m := _STAGE_GROUP.search(printed):
        out["stage_group"] = m.group(1)
    for system in ("UICC", "AJCC"):
        if system in printed:
            out["system"] = system
    return {k: v for k, v in out.items() if v}


def line_of_therapy(printed: str | None) -> int | None:
    if not printed:
        return None
    if m := re.search(r"\d+", printed):
        return int(m.group(0))
    if m := re.match(r"\s*([ivx]+)\b", printed, re.I):
        return _ROMAN.get(m.group(1).lower())
    return None


def intent_of(printed: str | None) -> str | None:
    low = (printed or "").lower()
    return next((intent for stem, intent in _INTENTS if stem in low), None)


def dose_unit(printed: str | None) -> tuple[str | None, str | None]:
    """(UCUM unit, normalisation basis) of a printed dose unit; unknown → None."""
    key = re.sub(r"\s+", "", (printed or "").lower())
    if not key:
        return None, None
    ucum = _UCUM.get(key)
    if "/m2" in key or "/m²" in key:
        basis = "per_m2"
    elif "/kg" in key:
        basis = "per_kg"
    elif ucum in ("mg", "g", "ug", "mL"):
        basis = "flat"
    else:
        basis = None
    return ucum, basis


def lesion_size(size: str | None, unit: str | None) -> tuple[list[float], str | None, str | None]:
    """(dimensions, unit, reason) of a printed lesion size. ``size`` is the
    printed size ("23 x 18", "2,3 x 1,8 cm", "31 mm x 20 mm"), ``unit`` the
    printed unit field ("mm", "cm", "mm.", "mm x mm"). The unit may sit in
    either; when both hold one it must be the same. No unit → ``unit_missing``
    (never guessed); an unknown or mixed unit → ``unit_unconvertible``."""
    dims = [float(n.replace(",", ".")) for n in _NUMERIC.findall(size or "")]
    in_size = {u.lower() for u in _SIZE_UNIT.findall(size or "")}
    in_field = {u.lower() for u in _SIZE_UNIT.findall(unit or "")}
    rest = re.sub(rf"{_SIZE_UNIT.pattern}|{_SIZE_SEP}|[\s.]", "", unit or "", flags=re.I)
    if rest:  # "in", "cm3", "ml", "mm2": not a length we convert
        return dims, None, "unit_unconvertible"
    units = in_size | in_field
    if not units:
        return dims, None, "unit_missing"
    if len(units) > 1:
        return dims, None, "unit_unconvertible"
    return dims, units.pop(), None


def _size_with_unit_printed(size: str, unit: str, evidence: str) -> bool:
    """The numbers of ``size`` occur in ``evidence`` as one printed size
    followed by ``unit``: "2,3 x 1,8 cm", "2.3×1.8cm", "23 mm x 18 mm"."""
    nums = []
    for n in _NUMERIC.findall(size):
        whole, _, frac = n.replace(",", ".").partition(".")
        nums.append(re.escape(whole) + (rf"[.,]{re.escape(frac)}" if frac else ""))
    if not nums:
        return False
    u = re.escape(unit)
    joint = rf"\s*(?:{u}\.?\s*)?{_SIZE_SEP}\s*"
    pattern = rf"(?<![\d.,]){joint.join(nums)}\s*{u}(?![\w²³])"
    return bool(re.search(pattern, evidence, re.I))


_WORD = re.compile(r"[^\W_]+")


def label_words(label: str | None) -> list[str]:
    """The words of a printed label ("pľúcach vpravo S8" → three words)."""
    return _WORD.findall(ws(label))


def _words_in(value: str, evidence: str) -> bool:
    """Every word of ``value`` occurs as a whole word inside ``evidence``
    (case-insensitive), wherever it stands in it (#1095)."""
    words = label_words(value)
    return bool(words) and all(
        re.search(rf"(?<![^\W_]){re.escape(w)}(?![^\W_])", evidence, re.I) for w in words
    )


def field_in_evidence(
    kind: str, field: str, value: str, evidence: str, *, ev_low: str | None = None
) -> bool:
    """The token rule of ``verify_item`` for ONE returned field: ``value``
    (whitespace-normalised) occurs inside ``evidence`` (already read with
    table syntax as whitespace, ``verifier.table_ws``), word by word for a
    ``WORD_FIELDS`` field, else as a case-insensitive substring. Shared with
    the masked preview diagnostics, so they report exactly this verdict."""
    if (kind, field) in WORD_FIELDS:
        return _words_in(value, evidence)
    return value.lower() in (evidence.lower() if ev_low is None else ev_low)


def _label_blanks(label: str | None) -> tuple[str, ...]:
    """What to blank before looking for a size: the whole label and each of
    its words holding a digit ("S8"), so a segment never yields a size."""
    words = [w for w in label_words(label) if any(c.isdigit() for c in w)]
    return (label or "", *words)


# A dot between a letter and a digit is an abbreviation ("p.8mm" = previous
# 8 mm), never a decimal point: it is read as a space for the previous size.
_ABBR_DOT = re.compile(r"(?<=[^\W\d_])\.(?=\d)")


def _abbr_dots(text: str) -> str:
    return _ABBR_DOT.sub(" ", text)


def _size_numbers(size) -> tuple[str, ...]:
    return tuple(n.replace(",", ".") for n in _NUMERIC.findall(size or ""))


def drop_previous_size_lesions(items: list[dict]) -> tuple[list[dict], int]:
    """(items, dropped): a lesion item without a previous size whose numbers
    equal another lesion's previous size on overlapping evidence, with label
    words that are a subset of the other label's (or vice versa), is the
    comparison value of that lesion, never a lesion of its own (#1095)."""
    with_prev = [
        it for it in items
        if it["kind"] == "lesions" and it["fields"].get("previous_size_as_printed")
    ]  # fmt: skip
    if not with_prev:
        return items, 0

    def words(it) -> set[str]:
        return {w.lower() for w in label_words(it["fields"].get("lesion_as_printed"))}

    def repeats(it, other) -> bool:
        a, b = it["evidence"], other["evidence"]
        wa, wb = words(it), words(other)
        return (
            it.get("page_number") == other.get("page_number")
            and _size_numbers(it["fields"].get("size_as_printed"))
            == _size_numbers(other["fields"].get("previous_size_as_printed"))
            and bool(a) and bool(b) and (a in b or b in a)
            and bool(wa) and bool(wb) and (wa <= wb or wb <= wa)
        )  # fmt: skip

    kept = [
        it for it in items
        if not (
            it["kind"] == "lesions" and not it["fields"].get("previous_size_as_printed")
            and any(repeats(it, o) for o in with_prev)
        )
    ]  # fmt: skip
    return kept, len(items) - len(kept)


def _vocab_row(vocab, label: str):
    """Biomarker side first (gene symbols, markers); then the lab side, only so
    a lab label printed as a marker ("CEA") is reported ``label_not_biomarker``
    rather than unmapped. Exact matches on either side beat a fuzzy one."""
    for lookup, fuzzy in (
        (vocab.match_biomarker, False),
        (vocab.match, False),
        (vocab.match_biomarker_fuzzy, True),
        (vocab.match_fuzzy, True),
    ):
        if (row := lookup(label)) is not None:
            return row, fuzzy
    return None, False


def _previous_size(
    fields: dict, evidence: str, unit: str | None, blanks, derived: dict, reasons: list, births
) -> None:
    """A lesion's previous size (#1095): its numbers must be inside the
    evidence (outside the label and any date; a dot right after a letter, as
    in "p.8mm", is an abbreviation). Its dimensions in mm are derived only
    when a unit is printed right after them ("26 x 20 mm"), else from the
    lesion's own unit field when that one names it; never guessed."""
    prev = ws(fields.get("previous_size_as_printed"))
    if not prev:
        return
    readable = _abbr_dots(evidence)
    if not _numbers_in(prev, readable, blank=blanks):
        reasons.append("previous_size_not_in_evidence")
        return
    dims, prev_unit, why = lesion_size(prev, None)
    if why == "unit_missing":
        prev_unit = unit
    if prev_unit and dims and _size_with_unit_printed(prev, prev_unit, readable):
        mm = [round(d * SIZE_UNITS_MM[prev_unit], 3) for d in dims]
        derived["previous_dims_mm"] = mm
        derived["previous_size_mm"] = max(mm)
    compared = ws(fields.get("compared_to"))
    if compared and (m := _DATE_LIKE.search(compared)):
        iso, _ = parse_any_date(m.group(0))
        if iso:
            derived["compared_to_date"] = iso
            if any(b.startswith(iso[:10]) for b in births):
                reasons.append("birth_date")


def context_of(returned: str | None, category: str | None) -> str:
    """The context of an imaging item (#1104) by the document category: a
    request (žiadanka) restates history; only an examination's own report
    holds ``this_examination`` (the model's value there, default this); any
    other document quotes, unless the model said history. A category rule,
    no layout knowledge."""
    cat = category or ""
    if cat in REQUEST_CATEGORIES:
        return HISTORY
    if cat in REPORT_CATEGORIES:
        return returned if returned in (THIS, QUOTED, HISTORY) else THIS
    return HISTORY if returned == HISTORY else QUOTED


# what an item's examination reference may fail on when its heading stands
# elsewhere on the page (a part's Context, #1104 v16): the page heading is tried
HEADING_RETRY_REASONS = frozenset({
    "exam_not_in_evidence", "exam_date_not_in_evidence", "date_evidence_not_found",
})  # fmt: skip
# a heading's date stands right after (or before) the examination name: within
# this many characters of it on the same line, or on the next short line
HEADING_DATE_WINDOW = 40
HEADING_NEXT_LINE_MAX = 40
RESCUE_CODES = (
    "picked", "date_from_line_above", "no_modality", "no_line", "ambiguous_dates",
    "checks_failed", "document_date", "bullet_header", "report_header_date",
    "report_date_line",
)  # fmt: skip
# a "- " bullet block under a dated modality header line (#1158): the header
# is short, prints exactly one day and names a modality once its date is out
BULLET_HEADER_MAX = 80
_BULLET_LINE = re.compile(r"^-\s+")
# the date line ABOVE an examination heading (#1104 v18): a result printout
# opens each block with a short line holding the block's date (and time), then
# maybe a stray separator and a modality label, then the examination heading
ABOVE_MAX_LINES = 3  # non-empty lines looked at above the heading, the date line included
ABOVE_DATE_LINE_MAX = 60  # a longer line is text, not a block's date line
SEPARATOR_MAX_CHARS = 15  # a short line between them ("," or a label)
SEPARATOR_LABEL_WORDS = 2  # or a modality label of at most this many words


def _sig_words(text: str | None) -> list[str]:
    """The folded words of a printed examination name that must be found:
    two or more characters (so "s k.l." never decides), diacritics folded."""
    from oncofiles.curated import imaging_exam

    return [w for w in _WORD.findall(imaging_exam.fold(text)) if len(w) > 1]


def exam_words_in(exam: str | None, text: str | None) -> bool:
    """Every significant word of an examination name occurs as a whole word
    in ``text``, case and diacritics folded (#1104 v17: OCR and the model do
    not always agree on "hrudníka" / "hrudnika"; the identity folds anyway)."""
    from oncofiles.curated import imaging_exam

    words = _sig_words(exam)
    hay = imaging_exam.fold(text)
    return bool(words) and all(
        re.search(rf"(?<![^\W_]){re.escape(w)}(?![^\W_])", hay) for w in words
    )


def _name_span(exam: str, folded_line: str) -> tuple[int, int] | None:
    spans = []
    for w in _sig_words(exam):
        m = re.search(rf"(?<![^\W_]){re.escape(w)}(?![^\W_])", folded_line)
        if not m:
            return None
        spans.append((m.start(), m.end()))
    return min(a for a, _ in spans), max(b for _, b in spans)


def _date_tokens(text: str):
    for m in _DATE_LIKE.finditer(text):
        yield m.group(0), m.start(), m.end()
    for m in _NAMED_LIKE.finditer(text):
        if _month_number(m.group(1)):
            yield m.group(0), m.start(), m.end()


def heading_fields(
    fields: dict, page_text: str, *, document_date: str | None = None
) -> tuple[dict | None, str]:
    """(``{"date_evidence", "exam_date_as_printed"}``, code) from the ONE page
    heading of the item's examination (#1104 v16, v17): a line holding every
    significant word of the examination name (folded) and a printed day or
    month date within ``HEADING_DATE_WINDOW`` characters of the name, or on
    the next short line; when the item gave its own date, that date anywhere
    on such a line. Codes: picked | no_modality | no_line | ambiguous_dates
    (two different dates: never a pick)."""
    from oncofiles.curated import imaging_exam

    exam = ws(fields.get("exam_as_printed"))
    if not exam or not imaging_exam.modality_of(exam):
        return None, "no_modality"
    printed = fields.get("exam_date_as_printed")
    page = page_text or ""
    want = parse_any_date(printed, page=page, document_date=document_date)[0] if printed else None
    if printed and not want:
        return None, "no_line"
    lines = [ws(x) for x in page.split("\n")]
    hits: dict[str, tuple[str, str]] = {}
    for i, line in enumerate(lines):
        folded = imaging_exam.fold(line)
        span = _name_span(exam, folded) if line else None
        if span is None:
            continue
        nxt = next((x for x in lines[i + 1 : i + 2] if x), "")
        joined = f"{line} {nxt}" if nxt and len(nxt) <= HEADING_NEXT_LINE_MAX else line
        for text, a, b in _date_tokens(joined):
            iso, precision = parse_any_date(text, page=page, document_date=document_date)
            if not iso or precision not in ("day", "datetime", "month"):
                continue
            if want:
                if iso[:10] != want[:10]:
                    continue
            elif not (0 <= a - span[1] <= HEADING_DATE_WINDOW
                      or 0 <= span[0] - b <= HEADING_DATE_WINDOW):  # fmt: skip
                continue
            hits.setdefault(iso[:10], (joined, text))
    if not hits:
        return None, "no_line"
    if len(hits) > 1:
        return None, "ambiguous_dates"
    line, text = next(iter(hits.values()))
    return {"date_evidence": line, "exam_date_as_printed": printed or text}, "picked"


def _day_dates(
    text: str, page: str | None = None, document_date: str | None = None
) -> list[tuple[str, str]]:
    """(iso, printed) of every full printed day in ``text`` (times ignored);
    ``page`` / ``document_date`` anchor a two-digit year (#1158)."""
    out = []
    for printed, _a, _b in _date_tokens(text):
        iso, precision = parse_any_date(printed, page=page, document_date=document_date)
        if iso and precision in ("day", "datetime"):
            out.append((iso[:10], printed))
    return out


def _separator_like(line: str) -> bool:
    """A line that may stand between a block's date line and its heading:
    very short (a stray "," or a label), or a modality label of at most
    ``SEPARATOR_LABEL_WORDS`` words. Generic shapes, no label words."""
    from oncofiles.curated import imaging_exam

    if len(line) <= SEPARATOR_MAX_CHARS:
        return True
    return len(_WORD.findall(line)) <= SEPARATOR_LABEL_WORDS and bool(
        imaging_exam.modality_of(line)
    )


def date_above(
    fields: dict, page_text: str, *, document_date: str | None = None
) -> tuple[dict | None, str]:
    """(``{"date_evidence", "exam_date_as_printed"}``, code) from the date line
    ABOVE the item's examination heading (#1104 v18): for every page line
    holding the examination name (``exam_words_in``), the nearest line above
    it, within ``ABOVE_MAX_LINES`` non-empty lines, that is short
    (``ABOVE_DATE_LINE_MAX``) and holds exactly one full printed day (a time
    may follow); only separator-like lines may lie between, so the search
    never crosses a text line into another block. ``date_evidence`` is the
    printed passage from that date line down to the heading, so it holds both
    the date and the name. Headings giving different dates: never a pick; a
    date the item gave must be that one. Codes: date_from_line_above |
    no_modality | no_line | ambiguous_dates."""
    from oncofiles.curated import imaging_exam

    exam = ws(fields.get("exam_as_printed"))
    if not exam or not imaging_exam.modality_of(exam):
        return None, "no_modality"
    printed = fields.get("exam_date_as_printed")
    page = page_text or ""
    want = parse_any_date(printed, page=page, document_date=document_date)[0] if printed else None
    lines = [ws(x) for x in page.split("\n")]
    hits: dict[str, tuple[str, str]] = {}
    for i, line in enumerate(lines):
        if not line or not exam_words_in(exam, line) or _day_dates(line, page, document_date):
            continue  # a heading that prints its own date is heading_fields' case
        seen = 0
        for j in range(i - 1, -1, -1):
            above = lines[j]
            if not above:
                continue
            seen += 1
            if seen > ABOVE_MAX_LINES:
                break
            days = _day_dates(above, page, document_date)
            if len(above) <= ABOVE_DATE_LINE_MAX and len(days) == 1:
                iso, text = days[0]
                if not want or iso == want[:10]:
                    passage = ws(" ".join(x for x in lines[j : i + 1] if x))
                    hits.setdefault(iso, (passage, text))
                break
            if days or not _separator_like(above):
                break  # a text line or another dated line: another block
    if not hits:
        return None, "no_line"
    if len(hits) > 1:
        return None, "ambiguous_dates"
    passage, text = next(iter(hits.values()))
    return {"date_evidence": passage, "exam_date_as_printed": printed or text}, (
        "date_from_line_above"
    )


def bullet_header(
    evidence: str | None, page_text: str | None, *, document_date: str | None = None
) -> dict | None:
    """The examination fields of a "- " bullet item that names none (#1158):
    the page line holding the item's evidence starts with "- ", the lines
    above it up to the first other line are "- " bullets too, and that first
    line (directly above the block, no blank line between) is short
    (``BULLET_HEADER_MAX``), prints exactly one full day and, without that
    date, names an imaging modality ("21/11/2031 CT brucha"). Returns
    ``{"exam_as_printed", "exam_date_as_printed", "date_evidence"}`` copied
    from that header line, or None (no such line, or two different headers
    for the same evidence: never a pick). Generic shapes only."""
    from oncofiles.curated import imaging_exam

    core = _BULLET_LINE.sub("", ws(evidence))
    if not core:
        return None
    page = page_text or ""
    lines = [ws(x) for x in page.split("\n")]
    hits: dict[tuple[str, str], dict] = {}
    for i, line in enumerate(lines):
        if not _BULLET_LINE.match(line) or core not in line:
            continue
        j = i - 1
        while j >= 0 and _BULLET_LINE.match(lines[j]):
            j -= 1
        header = lines[j] if j >= 0 else ""
        if not header or len(header) > BULLET_HEADER_MAX:
            continue
        days = _day_dates(header, page, document_date)
        if len(days) != 1:
            continue
        iso, printed = days[0]
        name = ws(header.replace(printed, " ", 1)).strip(" :-–,")
        if not imaging_exam.modality_of(name):
            continue
        hits.setdefault((iso, imaging_exam.fold(name)), {
            "exam_as_printed": name, "exam_date_as_printed": printed, "date_evidence": header,
        })  # fmt: skip
    return next(iter(hits.values())) if len(hits) == 1 else None


def _examination(fields, evidence, page, births, reasons, derived, dates, page_text=None,
                 report_date=None):  # fmt: skip
    """``_examination_once``; for a lesion / finding / conclusion whose
    reference fails only on its heading line (``HEADING_RETRY_REASONS``), or
    that names its examination without a date, once more with the page
    heading of ``heading_fields`` (#1104 v16), then the date line above the
    heading (``date_above``, v18). The retry is kept only when it passes every
    check. A date line above giving the document's own date is never taken
    for a quote or history (``document_date``: a visit header line above a
    quoted heading). ``derived["heading_rescue"]`` records the outcome (a
    ``RESCUE_CODES`` code, or ``blocked:<reason>`` when a failing reference
    could not be retried) for the preview diagnostics. An item naming no
    examination at all first tries ``bullet_header`` (#1158); when its header
    passes every check the header's name, date and line become the item's
    examination fields (copied from the page)."""
    if (
        page_text is not None
        and not ws(fields.get("exam_as_printed"))
        and not fields.get("exam_date_as_printed")
    ):
        alt = bullet_header(evidence, page_text, document_date=report_date)
        if alt:
            alt_own: list[str] = []
            alt_found: dict = {}
            _examination_once({**fields, **alt}, evidence, page, births, alt_own, alt_found,
                              dates, report_date)  # fmt: skip
            if not alt_own and alt_found.get("exam_date"):
                fields.update(alt)
                derived.update(alt_found, date_evidence_from="bullet_header",
                               heading_rescue="bullet_header")  # fmt: skip
                return
    own: list[str] = []
    found: dict = {}
    _examination_once(fields, evidence, page, births, own, found, dates, report_date)
    undated = (
        not own and not found.get("exam_date") and not fields.get("exam_date_as_printed")
        and not dates.get("date") and bool(fields.get("exam_as_printed"))
    )  # fmt: skip
    retry = page_text is not None and ((own and set(own) <= HEADING_RETRY_REASONS) or undated)
    if retry:
        # v16/v17: the date on or next to the heading; v18: the date line above
        # it. The code reported when neither works is the most telling one.
        codes: list[str] = []
        for finder, source in ((heading_fields, "page_heading"), (date_above, "line_above")):
            alt, found_code = finder(fields, page_text, document_date=report_date)
            if not alt:
                codes.append(found_code)
                continue
            quote = derived.get("context") in (QUOTED, HISTORY)
            day = parse_any_date(alt["exam_date_as_printed"])[0] or ""
            if source == "line_above" and quote and report_date and day[:10] == report_date[:10]:
                codes.append("document_date")
                continue
            alt_own: list[str] = []
            alt_found: dict = {}
            _examination_once({**fields, **alt}, evidence, page, births, alt_own, alt_found,
                              dates, report_date)  # fmt: skip
            if not alt_own and alt_found.get("exam_date"):
                derived.update(alt_found, date_evidence_from=source,
                               heading_rescue=found_code)  # fmt: skip
                return
            codes.append("checks_failed")
        rank = ("checks_failed", "document_date", "ambiguous_dates", "no_line", "no_modality")
        derived["heading_rescue"] = min(codes, key=rank.index)
    elif own:
        blocking = sorted(set(own) - HEADING_RETRY_REASONS)
        derived["heading_rescue"] = f"blocked:{blocking[0]}" if blocking else "blocked"
    reasons += own
    derived.update(found)


def _examination_once(fields, evidence, page, births, reasons, derived, dates,
                      report_date=None) -> None:  # fmt: skip
    """The examination of a lesion / finding / conclusion (#1104): the date
    must be printed on the page AND inside ``date_evidence`` (or the item's
    own evidence), the evidence line on the page, the examination words in
    either. Sets ``derived["exam_date"]`` (day or month) and
    ``derived["examination"]`` (``imaging_exam.identity``) only when all hold."""
    from oncofiles.curated import imaging_exam

    line = ws(fields.get("date_evidence"))
    exam = ws(fields.get("exam_as_printed"))
    scope = f"{evidence}\n{line}" if line else evidence
    own: list[str] = []
    if line and line not in page:
        own.append("date_evidence_not_found")
    if exam and not exam_words_in(exam, scope):
        own.append("exam_not_in_evidence")
    exam_date = None
    printed = fields.get("exam_date_as_printed")
    if printed and (not exam or not imaging_exam.modality_of(exam)):
        # a date without a named examination (a visit heading) is no examination date
        own.append("exam_date_without_exam")
        printed = None
    if printed:
        found: list[str] = []
        d = _check_date(printed, evidence=scope, page=page, births=births, reasons=found,
                        document_date=report_date)  # fmt: skip
        own += [r if r == "birth_date" else f"exam_{r}" for r in found]
        precision = "day" if d and d["precision"] == "datetime" else (d or {}).get("precision")
        if d and precision not in imaging_exam.PRECISIONS:
            own.append("exam_date_imprecise")
        elif d and not found:
            exam_date = {**d, "precision": precision}
    reasons += own
    if own:
        return
    item_date = dates.get("date")
    if exam_date and item_date:
        n = min(len(exam_date["iso"]), len(item_date["iso"]), 10)
        if exam_date["iso"][:n] != item_date["iso"][:n]:
            reasons.append("exam_date_conflict")
            return
    if exam_date:
        derived["exam_date"] = {"iso": exam_date["iso"][:10], "precision": exam_date["precision"]}
    basis = exam_date or item_date
    if exam and basis:
        ident = imaging_exam.identity(exam, basis["iso"], basis["precision"])
        if ident:
            derived["examination"] = ident


REPORT_LAG_DAYS = 14  # a radiology report is written on or shortly after its examination


def _own_examination(d: dict | None, report_date: str | None) -> bool:
    """An imaging procedure of a radiology report is the report's own
    examination unless it prints a date outside the report's window (an
    earlier examination it compares with)."""
    if not d or not report_date:
        return True
    if len(d["iso"]) == 7:  # a month-precision date: the report's own month only
        return str(report_date)[:7] == d["iso"]
    try:
        lag = (date.fromisoformat(str(report_date)[:10]) - date.fromisoformat(d["iso"][:10])).days
    except ValueError:
        return False
    return 0 <= lag <= REPORT_LAG_DAYS


def _procedure_examination(fields, dates, derived, report_date, category) -> None:
    """Context and examination identity of an imaging procedure item (#1104;
    the procedure schema has no context field, so the request stays the same
    for every profile): on an examination's own report it is this examination
    unless it prints another date (a compared earlier one); on a request it is
    history; anywhere else a quote."""
    from oncofiles.curated import imaging_exam

    d = dates.get("date")
    cat = category or ""
    if cat in REQUEST_CATEGORIES:
        derived["context"] = HISTORY
    elif cat in REPORT_CATEGORIES:
        derived["context"] = THIS if _own_examination(d, report_date) else QUOTED
    else:
        derived["context"] = QUOTED
    if d:
        precision = "day" if d["precision"] == "datetime" else d["precision"]
        ident = imaging_exam.identity(fields.get("description_as_printed"), d["iso"], precision)
        if ident:
            derived["examination"] = ident


def report_header_date(
    fields: dict, page_text: str | None, *, document_date: str | None = None
) -> dict | None:
    return report_header_date_why(fields, page_text, document_date=document_date)[0]


# why the report-date rescue of a radiology report's examination took nothing
# (preview diagnostics, ``derived["report_date_rescue"]``; codes only)
RESCUE_SKIP_CODES = (
    "no_exam_name",
    "no_modality",
    "no_report_date",
    "exam_name_not_on_page",
    "heading_prints_date",
    "header_date_not_own",
    "report_date_not_printed",
    "report_date_on_several_lines",
)


def report_header_date_why(
    fields: dict, page_text: str | None, *, document_date: str | None = None
) -> tuple[dict | None, str]:
    """``{"date_evidence", "exam_date_as_printed"}`` from the report's header
    (verifier 15): a radiology report whose header block prints one date (the
    examination's, often with a time), then text lines (institution, referral,
    clinical notes), then the examination heading without a date. Taken only
    when every line ABOVE the first line holding the examination name prints
    exactly one full day, on exactly one line, and that day lies within
    ``REPORT_LAG_DAYS`` on or before the report date. Two dates above, none,
    a date after the report, no report date: None. Generic shapes only.
    Verifier 17: when the header holds no date or several days, the report
    date itself, printed on exactly one line of the page (``_report_date_line``,
    rescue code ``report_date_line``)."""
    from oncofiles.curated import imaging_exam

    exam = ws(fields.get("exam_as_printed"))
    if not exam:
        return None, "no_exam_name"
    if not imaging_exam.modality_of(exam):
        return None, "no_modality"
    if not document_date:
        return None, "no_report_date"
    page = page_text or ""
    lines = [ws(x) for x in page.split("\n")]
    first = next((i for i, x in enumerate(lines) if x and exam_words_in(exam, x)), None)
    if first is None:
        return None, "exam_name_not_on_page"
    if _day_dates(lines[first], page, document_date):
        return None, "heading_prints_date"  # heading_fields' case
    found = [(x, d) for x in lines[:first] if x for d in _day_dates(x, page, document_date)]
    if len({iso for _, (iso, _p) in found}) == 1 and len({x for x, _ in found}) == 1:
        line, (iso, printed) = found[0]
        if _own_examination({"iso": iso}, document_date):
            return {"date_evidence": line, "exam_date_as_printed": printed}, "report_header_date"
        return None, "header_date_not_own"
    return _report_date_line_why(lines, page, document_date)


def _report_date_line(lines: list[str], page: str, document_date: str) -> dict | None:
    return _report_date_line_why(lines, page, document_date)[0]


def _report_date_line_why(
    lines: list[str], page: str, document_date: str
) -> tuple[dict | None, str]:
    """Verifier 17: the report's own date, when it is printed on the page on
    exactly ONE line (the header's dates did not settle it: none, or several
    days). The examination of a radiology report is then dated by that printed
    report date. Never a date printed nowhere; two lines printing it: None."""
    want = str(document_date)[:10]
    hits = [(x, p) for x in lines if x for iso, p in _day_dates(x, page, document_date)
            if iso == want]  # fmt: skip
    n = len({x for x, _ in hits})
    if n != 1:
        return None, "report_date_not_printed" if not n else "report_date_on_several_lines"
    line, printed = hits[0]
    alt = {"date_evidence": line, "exam_date_as_printed": printed, "rescue": "report_date_line"}
    return alt, "report_date_line"


def _report_examination(fields, evidence, page, births, reasons, derived, dates,
                        report_date, category, page_text=None) -> None:  # fmt: skip
    """The examination a radiology report reports (#1104 v15, an
    ``examinations`` item): name inside the evidence, date printed on the page
    and inside ``date_evidence`` (``_examination``). It is dated by that
    printed date only; no printed date → no date, ``date_missing``. Its
    context follows the category like an imaging procedure's. Verifier 15: a
    name without a date that no heading rescue dated takes the one date of
    the report's header (``report_header_date``), on a report only."""
    _examination(fields, evidence, page, births, reasons, derived, dates, page_text, report_date)
    if (
        not derived.get("exam_date")
        and not fields.get("exam_date_as_printed")
        and (category or "") in REPORT_CATEGORIES
    ):
        alt, why = report_header_date_why(fields, page_text, document_date=report_date)
        rescue = (alt or {}).pop("rescue", "report_header_date")
        derived["report_date_rescue"] = why  # preview diagnostics: a code only
        if alt:
            own: list[str] = []
            found: dict = {}
            _examination_once({**fields, **alt}, evidence, page, births, own, found, dates,
                              report_date)  # fmt: skip
            if not own and found.get("exam_date"):
                fields.update(alt)
                derived.update(found, date_evidence_from="report_header",
                               heading_rescue=rescue)  # fmt: skip
            else:  # the picked line did not pass the examination checks
                derived["report_date_rescue"] = f"recheck:{(own or ['no_exam_date'])[0]}"
    exam_date = derived.get("exam_date")
    if exam_date:
        dates["date"] = {"iso": exam_date["iso"], "precision": exam_date["precision"],
                         "printed": ws(fields.get("exam_date_as_printed"))}  # fmt: skip
        derived["date_source"] = "examination"
    elif not fields.get("exam_date_as_printed"):
        reasons.append("date_missing")
    cat = category or ""
    if cat in REQUEST_CATEGORIES:
        derived["context"] = HISTORY
    elif cat in REPORT_CATEGORIES:
        derived["context"] = THIS if _own_examination(dates.get("date"), report_date) else QUOTED
    else:
        derived["context"] = QUOTED


# What an item's own examination reference may fail on when the report's own,
# verified examination stands for it (same name words, same date, #1104 v15)
EXAM_REFERENCE_REASONS = frozenset({
    "exam_not_in_evidence", "exam_date_not_in_evidence", "exam_date_not_printed",
    "date_evidence_not_found", "exam_date_without_exam",
})  # fmt: skip


def _same_date(a: str, b: str) -> bool:
    n = min(len(a), len(b), 10)
    return n >= 7 and a[:n] == b[:n]


def _refers_to(fields: dict, names: str, exam_iso: str) -> bool:
    """An item's own examination reference (if any) names the report's own
    examination: every word of its name inside ``names`` (the own
    examination's printed name and evidence) and its date the same day or
    month. No reference at all also refers to it."""
    exam = ws(fields.get("exam_as_printed"))
    if exam and not exam_words_in(exam, names):
        return False
    printed = fields.get("exam_date_as_printed")
    if printed:
        iso, precision = parse_any_date(printed)
        if not iso or precision not in ("day", "datetime", "month"):
            return False
        return _same_date(iso, exam_iso)
    return True


def adopt_report_examination(items: list[dict], document_category: str | None) -> int:
    """Link the ``this_examination`` items of a radiology report to its own
    examination (#1104 v15); returns how many items were linked.

    Only on an examination's own report (``REPORT_CATEGORIES``) and only when
    its verified own examinations (``examinations`` items, imaging procedures
    of context this) resolve to exactly ONE examination (two or more: never a
    pick). An item is linked when it has no verified examination of its own,
    its own reference (if any) names the same examination and date
    (``_refers_to``) and a date printed for the item itself is the
    examination's. It is then dated by the examination's printed date
    (``date_source = examination``; a date printed for the item stays), and the
    reasons of its own failed reference (``EXAM_REFERENCE_REASONS``) and a
    ``date_missing`` it no longer has are dropped. Copy, never compute: the
    date and the name are the ones verified on the report's page."""
    from oncofiles.curated import imaging_exam

    if (document_category or "") not in REPORT_CATEGORIES:
        return 0
    own = [
        it for it in items
        if (it["kind"] == "examinations"
            or (it["kind"] == "procedures" and it["fields"].get("type") == "imaging"))
        and (it.get("derived") or {}).get("context") == THIS
        and (it.get("derived") or {}).get("examination")
    ]  # fmt: skip
    if not own:
        return 0
    idents = [it["derived"]["examination"] for it in own]
    canon = imaging_exam.canonical_keys(idents)
    targets = {canon[i["key"]] for i in idents}
    if len(targets) != 1:
        return 0
    target = targets.pop()
    source = next((it for it in own if it["derived"]["examination"]["key"] == target), own[0])
    exam = source["derived"]["examination"]
    printed = (source["dates"].get("date") or {}).get("printed")
    names = "\n".join(
        f"{ws(it['fields'].get('exam_as_printed') or it['fields'].get('description_as_printed'))}"
        f"\n{it['evidence']}"
        for it in own
    )
    linked = 0
    for it in items:
        d = it.get("derived") or {}
        if it["kind"] not in EXAM_KINDS or d.get("context") != THIS or d.get("examination"):
            continue
        if not _refers_to(it["fields"], names, exam["date"]):
            continue
        own_date = it["dates"].get("date")
        if (
            d.get("date_source") == "printed"
            and own_date
            and not _same_date(own_date["iso"], exam["date"])
        ):
            continue
        d["examination"] = exam
        d["exam_date"] = {"iso": exam["date"], "precision": exam["precision"]}
        d["examination_source"] = "report"
        drop = set(EXAM_REFERENCE_REASONS)
        if d.get("date_source") != "printed":
            it["dates"]["date"] = {"iso": exam["date"], "precision": exam["precision"],
                                   "printed": printed}  # fmt: skip
            d["date_source"] = "examination"
            drop.add("date_missing")
        it["derived"] = d
        it["reasons"] = [r for r in it["reasons"] if r not in drop]
        it["verification"] = "unverified" if it["reasons"] else "machine"
        linked += 1
    return linked


NOT_IMAGING_REASON = "not_imaging_examination"


def is_imaging_item(item: dict, document_category: str | None) -> bool:
    """A lesion / finding / conclusion is imaging only when its examination
    is one (#1158): it has an examination identity (which needs a modality),
    or its printed examination name holds an imaging modality
    (``imaging_exam.modality_of``), or it names none and the document IS an
    imaging report (its own examination). A physical examination line, an
    endoscopy or a finding naming no examination on any other document is
    not imaging. Every other kind is not concerned (True)."""
    from oncofiles.curated import imaging_exam

    if item["kind"] not in EXAM_KINDS:
        return True
    if (item.get("derived") or {}).get("examination"):
        return True
    exam = ws((item.get("fields") or {}).get("exam_as_printed"))
    if exam:
        return imaging_exam.modality_of(exam) is not None
    return (document_category or "") in REPORT_CATEGORIES


# #1447: the fields a biomarker may take from its own printed line
# (``method_evidence``: the method heading above a result table, which often
# names the specimen too) instead of the item's evidence
LINE_FIELDS = frozenset({"method_as_printed", "specimen_as_printed"})
# verifier 19: a biomarker field that only describes the sample; when it is in
# neither the evidence nor the method line it is dropped from the item
# (``derived.dropped_fields``), never a reason (the result itself still holds)
OPTIONAL_FIELDS = frozenset({"specimen_as_printed"})
# The specimen and method of a biomarker result as small codes (#1447; kept
# in ``clinical_records.metadata_json``, not a column, so no vocab domain).
# The local model chooses the code (the "specimen" / "method" fields of the
# oncology and general requests, verifier 19: no word lists in code); a code
# is kept only when its printed words passed the checks (``sample_codes``).
SPECIMENS = ("tumour_tissue", "bone_marrow", "peripheral_blood", "other")
METHODS = ("ngs", "pcr", "fish", "cytogenetics", "ihc", "other")


def sample_codes(fields: dict) -> tuple[str | None, str | None]:
    """(specimen, method) codes of a verified biomarker item: the model's
    code, only when the printed words it stands for are still in the item
    (an unverifiable specimen was dropped) and it is a known code."""
    specimen = fields.get("specimen") if fields.get("specimen_as_printed") else None
    method = fields.get("method") if fields.get("method_as_printed") else None
    return (specimen if specimen in SPECIMENS else None,
            method if method in METHODS else None)  # fmt: skip


def method_from_line(line: str | None, method: str, page_text: str) -> str | None:
    """#1447: a biomarker's method printed on its own line (often the method
    heading above a result table). ``"method_line"`` when that line is on the
    page (the same match as any evidence) and holds the method as printed;
    ``"method_evidence_not_found"`` when a line was given but is not on the
    page; None when no line was given or it does not hold the method."""
    line = ws(line)
    if not line:
        return None
    if not _lab_verifier.evidence_match(line, page_text):
        return "method_evidence_not_found"
    text = _lab_verifier.table_ws(line)
    if field_in_evidence("biomarkers", "method_as_printed", method, text, ev_low=text.lower()):
        return "method_line"
    return None


def drop_not_imaging(
    items: list[dict], document_category: str | None
) -> tuple[list[dict], dict[str, int]]:
    """(kept items, {kind: dropped count}): imaging items whose examination is
    not imaging (``is_imaging_item``) are dropped, never stored and never
    guessed; the caller counts them as ``<kind>:not_imaging_examination``.
    Run after ``adopt_report_examination`` (a linked item is imaging)."""
    kept, gone = [], {}
    for it in items:
        if is_imaging_item(it, document_category):
            kept.append(it)
        else:
            gone[it["kind"]] = gone.get(it["kind"], 0) + 1
    return kept, gone


def verify_item(  # noqa: PLR0912, PLR0915
    cand: dict,
    *,
    page_text: str,
    vocab,
    report_date: str | None = None,
    birth_dates=(),
    source_reason: str | None = None,
    document_category: str | None = None,
    spoken: bool = False,
) -> dict:
    """One candidate of any non-lab kind → one verified item:
    ``{"kind", "page_number", "evidence", "verification", "reasons", "fields",
    "dates", "derived"}``. ``fields`` are the printed values as returned (only
    whitespace-normalised); ``derived`` holds what is computed from them
    deterministically (codes, numbers, units, parsed stage parts).
    ``document_category`` decides whether an undated value may take
    ``report_date`` (``DOCUMENT_DATE_CATEGORIES``, #1095).
    ``spoken`` (#1473, ``verify_spoken_item`` only): the caller already found
    the evidence in the spoken words (``page_text``), so the page match is not
    repeated (evidence of pieces joined by " ... " is no substring), and a
    date that is not said inside the evidence, or is a birth date, is not
    kept at all (its reason stays)."""
    kind = cand["kind"]
    fields = {
        k: v
        for k, v in cand.items()
        if k not in ("kind", "page_number", "evidence", "answer_source")
    }
    reasons: list[str] = []
    printed_evidence = ws(cand.get("evidence"))
    # every token rule reads the evidence with table syntax as whitespace
    # (#812): "| 18 | mm |" holds "18 mm" as printed in that row
    evidence = _lab_verifier.table_ws(cand.get("evidence"))
    ev_low = evidence.lower()
    page = ws(page_text)
    births = _birth_isos(birth_dates)

    matched = "spoken" if spoken else _lab_verifier.evidence_match(cand.get("evidence"), page_text)
    if not matched:
        reasons.append("evidence_not_found")
    method_line = None
    dropped_fields: list[str] = []
    for field in TOKEN_FIELDS[kind]:
        value = ws(fields.get(field))
        if not value:
            continue
        if field_in_evidence(kind, field, value, evidence, ev_low=ev_low):
            continue
        if kind == "biomarkers" and field in LINE_FIELDS and not spoken:
            found = method_from_line(fields.get("method_evidence"), value, page_text)
            if found == "method_line":
                method_line = found
                continue
            if field in OPTIONAL_FIELDS:
                # verifier 19: an auxiliary field that cannot be checked is dropped,
                # never a reason for the whole result (the specimen is often
                # printed in a header line apart from the result and the method)
                fields[field] = None
                dropped_fields.append(f"{_short(field)}_not_in_evidence")
                continue
            if found == "method_evidence_not_found":
                method_line = found
        reasons.append(f"{_short(field)}_not_in_evidence")
    if method_line == "method_evidence_not_found":
        reasons.append(method_line)
    if "[?]" in evidence:
        reasons.append("ocr_uncertain")
    if source_reason:
        reasons.append(source_reason)
    # Same rule as the lab verifier (#714): an answer read from the model's
    # reasoning channel is never machine-trusted, whatever else checks out.
    if _lab_verifier.REASONING_CHANNEL_NEVER_MACHINE and _lab_verifier.from_reasoning_channel(cand):
        reasons.append(_lab_verifier.REASONING_CHANNEL_REASON)

    dates: dict[str, dict] = {}
    for field in DATE_FIELDS[kind]:
        if fields.get(field):
            before = len(reasons)
            d = _check_date(fields[field], evidence=evidence, page=page, births=births,
                            reasons=reasons, document_date=report_date)  # fmt: skip
            if spoken and SPOKEN_DATE_FAILS.intersection(reasons[before:]):
                d = None  # a transcript keeps only a date said inside its evidence (#1473)
            if d:
                dates[_short(field)] = d

    if fields.get("when_as_spoken") and not dates:  # a relative time is never a day (#1473)
        reasons.append("date_missing")

    derived: dict = {}
    if dropped_fields:
        derived["dropped_fields"] = dropped_fields
    if method_line == "method_line":
        derived["method_evidence_from"] = "method_line"
    if matched in ("table_row", "spoken"):  # table syntax as whitespace (#812), spoken (#1473)
        derived["evidence_match"] = matched
    if kind == "diagnoses":
        code = ws(fields.get("code_as_printed")).upper().replace(" ", "")
        derived["icd10"] = code if _ICD.match(code) else None
        derived["stage"] = parse_stage(fields.get("stage_as_printed"))
        text = fields.get("text_as_printed") or ""
        derived["is_primary_cancer"] = fields.get("role") == "primary" and bool(
            (derived["icd10"] or "").startswith(("C", "D0")) or _CANCER.search(text)
        )
        derived["certainty"] = "provisional" if _SUSPECTED.search(text) else None
    elif kind == "biomarkers":
        row, fuzzy = _vocab_row(vocab, fields.get("marker_as_printed") or "")
        if row is None:
            reasons.append("label_unmapped")
        elif row.get("category") not in BIOMARKER_CATEGORIES:
            reasons.append("label_not_biomarker")
            row = None
        elif fuzzy:
            reasons.append("label_fuzzy")
        derived["code"] = row["code"] if row else None
        derived["record_type"] = (row or {}).get("category") or (
            "genetic_variant" if fields.get("variant_as_printed") else "biomarker"
        )
        derived["specimen"], derived["method"] = sample_codes(fields)
    elif kind == "treatment_courses":
        derived["line"] = line_of_therapy(fields.get("line_as_printed"))
        derived["intent"] = intent_of(fields.get("intent_as_printed"))
    elif kind == "cycles":
        m = re.search(r"\d+", fields.get("cycle_as_printed") or "")
        derived["cycle_number"] = int(m.group(0)) if m else None
    elif kind == "vaccinations":  # "2. dávka" -> 2; only a number printed in the dose
        m = re.search(r"\d+", fields.get("dose_as_printed") or "")
        derived["dose_number"] = int(m.group(0)) if m else None
    elif kind == "medications":
        dose = ws(fields.get("dose_as_printed"))
        blank = (fields.get("drug_as_printed"), fields.get("unit_as_printed"),
                 fields.get("cycle_as_printed"))  # fmt: skip
        if dose and not _numbers_in(dose, evidence, blank=blank):
            reasons.append("dose_not_in_evidence")
        derived["dose_value"] = _num(dose)
        derived["unit_ucum"], derived["basis"] = dose_unit(fields.get("unit_as_printed"))
    elif kind == "lesions":
        size = ws(fields.get("size_as_printed"))
        blanks = (*_label_blanks(fields.get("lesion_as_printed")),
                  *_label_blanks(fields.get("segment_as_printed")))  # fmt: skip
        if not _numbers_in(size, evidence, blank=blanks):
            reasons.append("size_not_in_evidence")
        dims, unit, why = lesion_size(size, fields.get("unit_as_printed"))
        if why:
            reasons.append(why)
        elif not _size_with_unit_printed(size, unit, evidence):  # the unit of THESE numbers
            reasons.append("unit_not_in_evidence")
        if unit and dims:
            derived["unit"] = unit
            mm = [round(d * SIZE_UNITS_MM[unit], 3) for d in dims]
            derived["dims_mm"] = mm
            derived["size_mm"] = max(mm)
            if not 0 < derived["size_mm"] <= LESION_MM_MAX:
                reasons.append("implausible")
        _previous_size(fields, evidence, unit, blanks, derived, reasons, births)

    if kind in ("lesions", "findings"):
        derived["is_example"] = bool(_EXAMPLE_MARK.search(evidence))
    if kind in EXAM_KINDS:  # #1104: the examination the item belongs to
        derived["context"] = context_of(fields.get("context"), document_category)
        _examination(
            fields, evidence, page, births, reasons, derived, dates, page_text, report_date
        )
    elif kind == "procedures" and fields.get("type") == "imaging":
        _procedure_examination(fields, dates, derived, report_date, document_category)
    elif kind == "examinations":  # a radiology report's own examination (#1104 v15)
        _report_examination(fields, evidence, page, births, reasons, derived, dates,
                            report_date, document_category, page_text)  # fmt: skip
    if kind in DOCUMENT_DATE_CATEGORIES:  # a measured or seen value needs a time, as labs do
        exam_date = derived.get("exam_date")
        lend = kind not in EXAM_KINDS or derived.get("context") == THIS
        if "date" in dates:
            derived["date_source"] = "printed"
        elif exam_date:  # the examination's date, printed in its block heading (#1104)
            dates["date"] = {"iso": exam_date["iso"], "precision": exam_date["precision"],
                             "printed": ws(fields.get("exam_date_as_printed"))}  # fmt: skip
            derived["date_source"] = "examination"
        elif (
            lend and report_date
            and (document_category or "") in DOCUMENT_DATE_CATEGORIES[kind]
        ):  # fmt: skip
            dates["date"] = {"iso": report_date[:10], "precision": "day", "printed": None}
            derived["date_source"] = "document"
            if any(b.startswith(report_date[:10]) for b in births):
                reasons.append("birth_date")
        else:
            reasons.append("date_missing")

    reasons = list(dict.fromkeys(reasons))
    return {
        "kind": kind,
        "page_number": cand.get("page_number"),
        "evidence": printed_evidence[:500],
        "verification": "unverified" if reasons else "machine",
        "reasons": reasons,
        "fields": {k: (ws(v) if isinstance(v, str) else v) for k, v in fields.items()},
        "dates": dates,
        "derived": derived,
    }


# ── visit transcripts (#1473) ────────────────────────────────────────────


def verify_spoken_item(
    cand: dict,
    *,
    index,
    vocab,
    birth_dates=(),
    source_reason: str | None = None,
    document_category: str | None = None,
) -> tuple[dict | None, str | None]:
    """One candidate of a visit transcript → ``(verified item, None)`` or
    ``(None, drop reason)``. ``index`` is the page's
    ``verifier_exercise.PageIndex``. The evidence (times and speaker labels
    removed, ``clean_quote``) must be said as one verbatim passage or as up
    to ``MAX_EVIDENCE_PIECES`` verbatim pieces of nearby turns
    (``spoken_evidence``, the #1353 rule); else the item is dropped (a
    paraphrase never reaches the store). Then the printed-document rules of
    ``verify_item`` run on the spoken words: every returned token inside the
    evidence, numbers whole, dates said inside the evidence and no birth
    date. No document date is ever lent (``report_date`` is not passed), and
    ``spoken_transcript`` is always among the reasons, so nothing is machine."""
    from oncofiles.curated import transcript
    from oncofiles.curated import verifier_exercise as vx

    spoken, why = vx.spoken_evidence(index, vx.clean_quote(cand.get("evidence")))
    if spoken is None:
        return None, why
    item = verify_item(
        {**cand, "evidence": spoken.evidence}, page_text=index.speech, vocab=vocab,
        birth_dates=birth_dates, source_reason=source_reason or transcript.SOURCE_REASON,
        document_category=document_category, spoken=True,
    )  # fmt: skip
    if transcript.SOURCE_REASON not in item["reasons"]:
        item["reasons"].append(transcript.SOURCE_REASON)
        item["verification"] = "unverified"
    item["derived"]["evidence_pieces"] = len(spoken.pieces)
    return item, None
