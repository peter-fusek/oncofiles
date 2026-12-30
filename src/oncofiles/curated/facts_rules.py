"""Rule-based lab facts from sidecar text (#603). No model call.

Two regular printout formats seen in real folders:

* **Bory** hospital-system printout, one section per line::

      Odber: 14.04.2027 09:10,
      Krvný obraz: Leukocyty [WBC] ...11.42 ▲  [10^9/l] {3.80 - 10.70 } ; Hemoglobín ...

* **NOÚ OKB** table (fixed columns, two or more spaces between them)::

      Odobrané: 21.05.2027 08:05   Prijaté: …
      CA 19-9 v sére        812.4      U/ml      0.0 - 30.9     ****   /
      eGF CKD-EPI           1.64       ml/s      > 1.49         v norme

Every fact keeps the exact text it came from (``evidence``), and the value
digits are always taken from that text. ``[?]`` anywhere in the evidence, or
an unreliable page, makes the fact ``unverified``.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field

from oncofiles.curated.ocr_markers import strip_charts_pages
from oncofiles.curated.roman_month import normalise as _rn  # #1168: Roman months

_DT_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s+(\d{1,2}):(\d{2}))?")
_BORY_SAMPLED = re.compile(r"Odber:\s*(\d{1,2}\.\d{1,2}\.\d{4}(?:\s+\d{1,2}:\d{2})?)")
_OKB_SAMPLED = re.compile(r"Odobran[ée]:\s*(\d{1,2}\.\d{1,2}\.\d{4}(?:\s+\d{1,2}:\d{2})?)")
_BORY_ITEM = re.compile(
    r"^\s*(?P<label>[^\W\d_][^\[\]{}]{0,60}?)\s*(?:\[(?P<abbr>[^\]]{1,12})\])?\s*"
    r"(?<!\.)\.\.\.(?!\.)\s*"
    r"(?P<val>\d\++(?=\s|$|\[)|[<>]?\s*-?\d+(?:[.,]\d+)?|[A-Za-z0-9+/-]+)\s*(?P<arrow>[▲▼↑↓^+~])?\s*"
    r"(?:\[(?P<unit>[^\]]+)\])?\s*(?:\{\s*(?P<lo>-?[\d.,]+)\s*-\s*(?P<hi>-?[\d.,]+)\s*\})?"
)
# The out-of-range mark between a value and its unit, as transcribers write it:
# the printed triangle, an arrow, or "^" (the local OCR's rendering of the "up"
# triangle, #899: without it the unit and the printed range were dropped).
# "+" and "~" are also seen there; their direction is not known, so they are
# only stepped over and the flag comes from the printed range alone.
_BORY_ARROW = {"▲": "▲", "↑": "▲", "^": "▲", "▼": "▼", "↓": "▼"}
_NUM = r"[<>]?\s*-?\d+(?:[.,]\d+)?"
# A table unit may start with a digit only in a power-of-ten form ("10^9/l",
# "10*12/l", "10E 9/l", or "10" with a superscript exponent): an operator or a
# superscript right after the "10", then the per-volume part. A plain number
# ("10", "10.70") is never a unit, so a printed range after it stays the range.
_POW10_UNIT = (
    r"10(?:\^|\*{1,2}|[eE]\s?)-?\d{1,2}/[^\s\d]\S*"
    r"|10[⁰¹²³⁴-⁹]+/[^\s\d]\S*"
)
_OKB_UNIT = rf"(?:{_POW10_UNIT}|[^\s\d][^\s]*)"
_OKB_ROW = re.compile(
    # "(?:.*?\S)??" is lazy: a one-letter label ("K") must not swallow the value (#660)
    # the range may follow the value directly: a ratio row prints no unit (#907)
    rf"^(?P<label>\S(?:.*?\S)??)\s{{2,}}(?P<val>{_NUM})\s+(?P<unit>{_OKB_UNIT})?"
    rf"(?:\s*(?P<lo>-?[\d.,]+)\s*-\s*(?P<hi>-?[\d.,]+)|\s*(?P<cmp>[<>]\s*[\d.,]+))?(?P<rest>.*)$"
)
# OCR'd sheets sometimes keep one space before the value: accepted only with a
# unit AND a printed range, so prose never matches (#660).
_OKB_ROW_LOOSE = re.compile(
    rf"^(?P<label>[^\W\d_][^\d]*?\S)\s+(?P<val>{_NUM})\s+(?P<unit>{_OKB_UNIT})"
    rf"\s+(?P<lo>-?[\d.,]+)\s*-\s*(?P<hi>-?[\d.,]+)(?P<rest>.*)$"
)
_TRAILING_UNSURE = re.compile(r"\s*/?\s*\[\?\]\s*$")
_LABEL_TAIL = re.compile(r"^[^\W\d_][^\d:;|]{0,24}$")
_SECTION_PREFIX = re.compile(r"^[A-ZÁČĎÉÍĽĹŇÓÔŔŠŤÚÝŽa-záäčďéíľĺňóôŕšťúýž .]+:\s+")


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def norm_label(s: str) -> str:
    s = _strip_accents(s).lower().strip()
    s = re.sub(r"\(\s*str\.?\s*\d+\s*\)", "", s).strip()  # "(str. 2)" page suffix
    s = re.sub(r"^[^a-z0-9]+", "", s)  # "; S-Chloridy" → "s-chloridy"
    s = re.sub(r"\s+v\s+(sere|plazme|krvi|moci)$", "", s)
    s = re.sub(r"^[sbp]\s*-\s*", "", s)  # S-Glukóza, B-…, P-…
    s = re.sub(r"^u\s*-\s*", "u-", s)  # "U- Krv" == "U-Krv"
    s = s.replace(".", " ")  # "abs.počet" == "abs. počet"
    s = re.sub(r"\s*%", "%", s)  # "Neutrofilie %" == "Neutrofilie%"
    s = re.sub(r"\s+", " ", s).strip(" :")
    s = re.sub(r" s( v)?$", "", s)  # serum suffix: "KREA S", "OSM S V"
    return s


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    s = s.replace(",", ".").replace(" ", "").lstrip("<>")
    try:
        return float(s)
    except ValueError:
        return None


def _iso(dt: str | None) -> str | None:
    if not dt:
        return None
    m = _DT_RE.search(_rn(dt))
    if not m:
        return None
    d, mo, y, h, mi = m.groups()
    out = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
    return f"{out}T{int(h):02d}:{mi}" if h else out


# Superscript digits of a printed exponent ("10⁹/l", "10¹²/l").
_SUPERSCRIPT_DIGITS = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
# A power-of-ten count unit in another spelling than the canonical "10^N/…"
# (#1362), matched on the key (lower case, no spaces): an optional leading
# multiplication sign ("x10^9/l", "×10^9/l"), then 10, then the exponent after
# "^", "*", "**" or "e" ("10*9/l", "10**9/l", "10e9/l"), or as superscript
# digits with or without "^" ("10⁹/l"), then "/" and the rest. ASCII exponent
# digits need a separator, so "109/l" is never read as 10^9/l.
_POWER_OF_TEN = re.compile(r"^[x×]?10(?:(?:\^|\*\*|\*|e)(\d{1,2})|\^?([⁰¹²³⁴⁵⁶⁷⁸⁹]{1,2}))(/.+)$")


def _unit_key(u: str | None) -> str:
    """The comparison key of a unit: lower case, micro sign as "u", no spaces,
    and a power-of-ten count unit in its canonical spelling "10^N/…" (#1362).
    Every other unit is only lower-cased and stripped of spaces."""
    key = (u or "").lower().replace("µ", "u").replace("μ", "u").replace(" ", "")
    m = _POWER_OF_TEN.match(key)
    if m:
        exponent = m.group(1) or m.group(2).translate(_SUPERSCRIPT_DIGITS)
        key = f"10^{int(exponent)}{m.group(3)}"
    return key


# fact_codes categories that are never lab values: gene symbols and molecular /
# IHC markers. Short symbols (MET, KIT, RET, ALK, ER, PR …) collide with plain
# words and lab abbreviations ("EGFR" is also eGFR), so the lab side of the
# Vocabulary (``by_alias`` / ``by_code``, read by every lab rule parser, the lab
# verifier and the masking word lists) never sees them. Only the clinical
# biomarker verifier reads them, through ``match_biomarker``.
BIOMARKER_CATEGORIES = frozenset({"genetic_variant", "biomarker"})
# fact_codes category of codes only a device measures (#1304: resting heart
# rate, HRV, SpO2, steps, sleep, active energy). Their code names ("SPO2",
# "STEPS", …) would otherwise become lab aliases and start matching printed
# document labels, which would change what the rule parsers store. Neither side
# of the Vocabulary ever sees them; ``device_store`` reads them directly.
DEVICE_CODE_CATEGORY = "device_metric"

# A LOINC code: one to seven digits, a dash, one check digit (#1248).
_LOINC_CODE = re.compile(r"^\d{1,7}-\d$")


def loinc_key(value) -> str | None:
    """``value`` as a LOINC code ("2857-1"), or None when it is not one."""
    s = str(value or "").strip()
    return s if _LOINC_CODE.match(s) else None


@dataclass
class Vocabulary:
    by_alias: dict[str, dict] = field(default_factory=dict)
    by_code: dict[str, dict] = field(default_factory=dict)
    biomarker_by_alias: dict[str, dict] = field(default_factory=dict)
    biomarker_by_code: dict[str, dict] = field(default_factory=dict)
    # lab side only, LOINC -> row (#1248); a LOINC two codes share maps to None
    by_loinc: dict[str, dict | None] = field(default_factory=dict)

    @classmethod
    def from_rows(cls, rows: list[dict]) -> Vocabulary:
        v = cls()
        for r in rows:
            if r.get("category") == DEVICE_CODE_CATEGORY:
                continue  # device-only codes are never document labels (#1304)
            if r.get("category") in BIOMARKER_CATEGORIES:
                codes, aliases = v.biomarker_by_code, v.biomarker_by_alias
            else:
                codes, aliases = v.by_code, v.by_alias
                if loinc := loinc_key(r.get("loinc")):
                    other = v.by_loinc.get(loinc, r)
                    same = other is not None and other["code"] == r["code"]
                    v.by_loinc[loinc] = r if same else None
            codes[r["code"]] = r
            for alias in [r["code"], *r.get("aliases", [])]:
                aliases.setdefault(norm_label(alias), r)
        return v

    def match_loinc(self, loinc: str | None) -> dict | None:
        """The lab row whose ``fact_codes.loinc`` is ``loinc`` (#1248); None
        when no row or more than one code carries it."""
        key = loinc_key(loinc)
        return self.by_loinc.get(key) if key else None

    def match_biomarker(self, label: str) -> dict | None:
        """A gene / marker label → its ``genetic_variant`` / ``biomarker`` row."""
        return self.biomarker_by_alias.get(norm_label(label)) if label else None

    def match_biomarker_fuzzy(self, label: str) -> dict | None:
        """``match_fuzzy`` over the biomarker side (same #660 guardrails)."""
        return _fuzzy(self.biomarker_by_alias, self.biomarker_by_code, label)

    def match(self, label: str, abbr: str | None = None) -> dict | None:
        for key in (abbr, label):
            if key and (hit := self.by_alias.get(norm_label(key))):
                return hit
        # "NEUT abs. 2,1" / "abs. Neutrofily": the absolute count of a differential
        key = norm_label(label)
        base = re.sub(r"^abs( pocet)? | abs( pocet)?$", "", key)
        if base != key and (hit := self.by_alias.get(base)):
            code = hit["code"].removesuffix("_PCT")
            if code in _DIFFERENTIAL:
                return self.by_code.get(code)
        return None

    def match_fuzzy(self, label: str) -> dict | None:
        """One-typo tolerance for OCR'd labels ("Neutrofilly"), #660 guardrails:
        edit distance 1, label of at least 8 characters, and every alias within
        that distance must belong to ONE code. Callers keep such facts
        unverified (reason ``label_fuzzy``)."""
        return _fuzzy(self.by_alias, self.by_code, label)


def _fuzzy(by_alias: dict[str, dict], by_code: dict[str, dict], label: str) -> dict | None:
    key = norm_label(label)
    if len(key) < 8:
        return None
    codes = {
        r["code"]
        for alias, r in by_alias.items()
        if len(alias) >= 8 and abs(len(alias) - len(key)) <= 1 and _within_one(alias, key)
    }
    return by_code.get(codes.pop()) if len(codes) == 1 else None


def _within_one(a: str, b: str) -> bool:
    """Levenshtein distance <= 1 (one substitution, insertion or deletion)."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i + 1 :] == b[i + 1 :] if len(a) == len(b) else a[i:] == b[i + 1 :]


# Lines that are never document data: reviewer/agent/README notes written into
# older sidecars, form placeholders, staff sign-offs, software versions.
_NOT_DATA = re.compile(
    r"^\s*(\*\*|>|#|NOTE\b|Note\b)|\(agent\)|README|Identical content|doctor is\b|"
    r"Tel\.|telef|build \d|v\u00fdsledky uvo\u013enil|uvo\u013enil\(a\)|izol\u00e1cia od|"
    r"Vysledok:|V\u00fdsledok:|\.{4,}|^\W*$",
    re.I,
)
_QUALITATIVE = re.compile(
    r"^(negat\w*|pozit\w*|neg|pos|stopy|\+{1,4}|[1-4]\+|norm\w*|nehodnoti\w*|\d+-\d+)$", re.I
)
_UNIT_HINT = re.compile(
    r"(/|\^|%|\bg\b|\bfl\b|\bpg\b|\bs\b|kat|mol|\barb\b|mosm|cm3|mmhg|\bkg\b|\bcm\b)",
    re.I,
)
_DOSING = re.compile(r"mg\s*/\s*m2|mg/m\u00b2|\bmg\b|\bml/h\b", re.I)


def _plausible(fact: dict, code_row: dict | None) -> bool:
    """A lab fact needs a known code, or a number with a lab-like unit, or a
    known qualitative result. Everything else is not a fact (#603 review)."""
    if _NOT_DATA.search(fact["evidence"]) or _NOT_DATA.search(fact["label"]):
        return False
    if len(fact["label"]) > 60 or not re.match(r"[^\W\d_]", fact["label"]):
        return False
    if code_row:
        return True
    if fact["value_num"] is not None:
        return bool(fact["unit"]) and bool(_UNIT_HINT.search(fact["unit"]))
    return bool(fact["value_text"] and _QUALITATIVE.match(fact["value_text"].strip()))


# Plausible canonical-unit ranges (#637 review) are vocabulary data since
# #929: ``fact_codes.plausible_low`` / ``plausible_high`` (migration 094, in
# ``unit_canonical``). A value outside its code's range is never stored under
# the code (wrong unit or a percentage read as a count).


def plausible_range(code_row: dict | None) -> tuple[float, float] | None:
    """(low, high) plausibility bounds of a vocabulary row, or None when the
    row has none. A missing side is open (``-inf`` / ``inf``)."""
    if not code_row:
        return None
    lo, hi = code_row.get("plausible_low"), code_row.get("plausible_high")
    if lo is None and hi is None:
        return None
    return (
        float("-inf") if lo is None else float(lo),
        float("inf") if hi is None else float(hi),
    )


# Generic reference ranges (canonical units) for values printed WITHOUT a range
# (#635). Deliberately permissive (the widest common Slovak lab ranges), never
# sex-dependent codes, and never applied when the lab printed its own range:
# such a flag carries metadata flag_source=generic.
GENERIC_REF = {
    "WBC": (3.5, 10.7), "NEUT": (1.7, 7.0), "PLT": (140, 420),
    "CEA": (None, 5.0), "CA19_9": (None, 37.0), "CRP": (None, 5.0),
}  # fmt: skip
# HGB depends on sex: used only when the patient's sex is known (#635 v10)
GENERIC_REF_BY_SEX = {
    "HGB": {"female": (120, 155), "male": (135, 175)},
}
_DIFFERENTIAL = {"NEUT", "LYMPH", "MONO", "EOS", "BASO"}
# labels that always mean the absolute count ("abs.počet NEUT", "NEUT#", "ANC")
_ABSOLUTE_LABEL = re.compile(r"abs|#|^anc$")


def _upper_from_text(ref: str | None) -> float | None:
    """Upper limit from a text reference with only "<" bounds (#635).

    Several bounds (e.g. non-smoker / smoker) → the lowest, so a value above
    the strictest limit is flagged rather than silently passing."""
    if not ref or ">" in ref:
        return None
    bounds = [_num(b) for b in re.findall(r"<\s*(\d+(?:[.,]\d+)?)", ref)]
    bounds = [b for b in bounds if b is not None]
    return min(bounds) if bounds else None


def _flag(value: float | None, lo: float | None, hi: float | None, arrow: str | None) -> str | None:
    if arrow == "▲":
        return "H"
    if arrow == "▼":
        return "L"
    if value is None:
        return None
    if lo is not None and value < lo:
        return "L"
    if hi is not None and value > hi:
        return "H"
    return None


def _fact(  # noqa: PLR0913
    vocab: Vocabulary,
    *,
    label: str,
    abbr: str | None,
    raw_value: str,
    unit: str | None,
    lo: float | None,
    hi: float | None,
    ref_text: str | None,
    arrow: str | None,
    when: str | None,
    page: int,
    evidence: str,
    unreliable: bool,
) -> dict | None:
    code_row = vocab.match(label, abbr)
    fuzzy = False
    if code_row is None and (code_row := vocab.match_fuzzy(label)) is not None:
        fuzzy = True
    if (
        code_row
        and code_row["code"] in _DIFFERENTIAL
        and not unit
        and not _ABSOLUTE_LABEL.search(norm_label(label))
    ):
        # "Neutrofily 53,4" without a unit is the percentage; the count is "abs.počet"
        code_row = vocab.by_code.get(code_row["code"] + "_PCT")
    if code_row and unit and unit.strip() == "%" and code_row.get("unit_canonical") != "%":
        # "Neutrofily 51.2 %" is the percentage, not the absolute count
        code_row = vocab.by_code.get(code_row["code"] + "_PCT")
    elif (
        code_row
        and unit
        and unit.strip() != "%"
        and code_row["code"].endswith("_PCT")
        and _UNIT_HINT.search(unit)
    ):
        # a count with a real unit ("10^9/l") is never the percentage code
        code_row = vocab.by_code.get(code_row["code"][: -len("_PCT")])
    value = _num(raw_value)
    numeric = value is not None and re.fullmatch(_NUM, raw_value.strip()) is not None
    unit_canonical = code_row["unit_canonical"] if code_row else None
    value_canonical = None
    if numeric and code_row:
        uk, ck = _unit_key(unit), _unit_key(unit_canonical)
        conv = {_unit_key(k): f for k, f in (code_row.get("unit_conversions") or {}).items()}
        if not uk or uk == ck:
            value_canonical = value
        elif uk in conv:
            value_canonical = round(value * float(conv[uk]), 6)
    if code_row and numeric and (bounds := plausible_range(code_row)) is not None:
        lo_p, hi_p = bounds
        canon = value_canonical if value_canonical is not None else value
        if canon is None or not (lo_p <= canon <= hi_p):
            code_row, value_canonical, unit_canonical = None, None, None  # never under the code
            implausible = True
        else:
            implausible = False
    else:
        implausible = False
    unit_s = unit.strip() if unit else None
    if not code_row and unit_s and _DOSING.search(unit_s + " " + label):
        category = "medication"  # chemo dosing lines are not lab values
    else:
        category = (code_row or {}).get("category", "lab")
    fact = {
        "category": category,
        "code": code_row["code"] if code_row else None,
        "label": label.strip(),
        "value_num": value if numeric else None,
        "value_text": None if numeric else raw_value.strip(),
        "unit": unit.strip() if unit else None,
        "ref_low": lo,
        "ref_high": hi,
        "ref_text": ref_text,
        "flag": _flag(value if numeric else None, lo, hi, arrow),
        "value_canonical": value_canonical,
        "unit_canonical": unit_canonical if value_canonical is not None else None,
        "occurred_at": when,
        "page_number": page,
        "evidence": evidence.strip()[:300],
        "verification": "machine",
    }
    reasons = [
        r
        for r, hit in (
            ("unreliable_source", unreliable),
            ("ocr_uncertain", "[?]" in evidence),
            ("implausible", implausible),
            ("label_fuzzy", fuzzy and code_row is not None),
        )
        if hit
    ]
    if reasons:
        fact["verification"] = "unverified"
        fact["metadata"] = {"unverified_reasons": reasons}
    if arrow and lo is None and hi is None and fact["flag"]:
        fact["metadata"] = {**(fact.get("metadata") or {}), "flag_source": "arrow"}
    if (
        fact["code"] in GENERIC_REF
        and lo is None
        and hi is None
        and fact["flag"] is None
        and value_canonical is not None
    ):
        g_lo, g_hi = GENERIC_REF[fact["code"]]
        if flag := _flag(value_canonical, g_lo, g_hi, None):
            fact["flag"] = flag
            fact["metadata"] = {**(fact.get("metadata") or {}), "flag_source": "generic"}
    if category == "medication":
        return fact if not _NOT_DATA.search(evidence) else None
    return fact if _plausible(fact, code_row) else None


# A result item wrapped onto the next line (#907): the line ends inside a
# "[unit" or "{low - high" bracket, or the next line opens with the item's
# "[unit]" / "{range}". Fences such as "[chart]", "[rotated region]" and "[?]"
# are not units.
_BORY_OPEN_END = re.compile(r"(?:\[[^\]]*|\{[^}]*)$")
_BORY_CONTINUES = re.compile(
    r"^\s*(?:\[(?!chart\b|rotated\b|\?)[^\]\s:]{1,14}\]|\{\s*-?[\d.,]+\s*-)", re.I
)


def _bory_lines(text: str) -> list[str]:
    """The page's lines with a wrapped result item joined back into one line.
    Only a line that holds a result ("...") is ever continued."""
    out: list[str] = []
    for line in text.splitlines():
        prev = out[-1] if out else ""
        if (
            "..." in prev
            and line.strip()
            and not _BORY_SAMPLED.search(_rn(line))
            and (_BORY_OPEN_END.search(prev.rstrip()) or _BORY_CONTINUES.match(line))
        ):
            # inside "[unit" the break is in the middle of the unit: no space
            glue = "" if re.search(r"\[[^\]]*$", prev.rstrip()) else " "
            out[-1] = f"{prev.rstrip()}{glue}{line.strip()}"
        else:
            out.append(line)
    return out


def parse_bory(pages: list[str], vocab: Vocabulary, *, unreliable: bool = False) -> list[dict]:
    out: list[dict] = []
    when = None
    for page_no, text in enumerate(pages, start=1):
        physical = text.splitlines()
        for line in _bory_lines(text):
            if m := _BORY_SAMPLED.search(_rn(line)):
                when = _iso(m.group(1))
                continue
            if "..." not in line or _NOT_DATA.match(line):
                continue
            body = _SECTION_PREFIX.sub("", line.strip(), count=1)
            for chunk in body.split(" ; ") if " ; " in body else body.split(";"):
                m = _BORY_ITEM.match(chunk)
                if not m or not m.group("label").strip():
                    continue
                evidence = chunk
                if m.group("hi") is not None and not any(chunk.strip() in p for p in physical):
                    # an item put together from two lines ends at its range: text
                    # that follows "}" on the continuation line is not its evidence
                    evidence = chunk[: m.end()]
                f = _fact(
                    vocab,
                    label=_SECTION_PREFIX.sub("", m.group("label")),
                    abbr=m.group("abbr"),
                    raw_value=m.group("val"),
                    unit=m.group("unit"),
                    lo=_num(m.group("lo")),
                    hi=_num(m.group("hi")),
                    ref_text=None,
                    arrow=_BORY_ARROW.get(m.group("arrow") or ""),
                    when=when,
                    page=page_no,
                    evidence=evidence,
                    unreliable=unreliable,
                )
                if f:
                    out.append(f)
    return out


def parse_okb(pages: list[str], vocab: Vocabulary, *, unreliable: bool = False) -> list[dict]:
    out: list[dict] = []
    when = None
    in_table = False  # a table continues on the next page without its header (#660)
    for page_no, text in enumerate(pages, start=1):
        if not in_table and "Ref. medze" not in text and "Hodnota" not in text:
            continue
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if m := _OKB_SAMPLED.search(_rn(line)):
                when = _iso(m.group(1))
            if line.lstrip().startswith("Test") and "Hodnota" in line:
                in_table = True
                continue
            if not in_table or not line.strip():
                continue
            if _REF_LINE.match(line) and out and out[-1]["page_number"] == page_no:
                _attach_ref_text(out[-1], line.split(":", 1)[1].strip())
                continue
            # a trailing "[?]" keeps the row (unverified via the evidence), #660
            row = _TRAILING_UNSURE.sub("", line.strip())
            m = _OKB_ROW.match(row) or _OKB_ROW_LOOSE.match(row)
            if not m:
                continue
            label = m.group("label")
            nxt = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
            # a long label wrapped onto the next line ("… železa v" / "sére")
            if (
                vocab.match(label) is None
                and _LABEL_TAIL.match(nxt)
                and vocab.match(f"{label} {nxt}") is not None
            ):
                label = f"{label} {nxt}"
            cmp = m.groupdict().get("cmp")
            lo, hi = _num(m.group("lo")), _num(m.group("hi"))
            if cmp:
                bound = _num(cmp)
                lo, hi = (bound, None) if cmp.strip().startswith(">") else (None, bound)
            f = _fact(
                vocab,
                label=label,
                abbr=None,
                raw_value=m.group("val"),
                unit=m.group("unit"),
                lo=lo,
                hi=hi,
                ref_text=cmp.strip() if cmp else None,
                arrow=None,
                when=when,
                page=page_no,
                evidence=line,
                unreliable=unreliable,
            )
            if f:
                out.append(f)
    return out


_REF_LINE = re.compile(r"^\s*refer(?:en\w*)?\.?\s*medze\s*:", re.I)


def _attach_ref_text(fact: dict, ref: str) -> None:
    """A text reference printed under the row it belongs to (#635)."""
    if fact["ref_low"] is not None or fact["ref_high"] is not None:
        return
    fact["ref_text"] = ref[:120]
    hi = _upper_from_text(ref)
    if hi is not None:
        fact["ref_high"] = hi
        fact["flag"] = _flag(fact["value_num"], None, hi, None)  # the lab's own range wins
        (fact.get("metadata") or {}).pop("flag_source", None)


_MD_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
_MD_HEADER = re.compile(r"\b(test|parameter|vy\u0161etrenie)\b.*\bhodnota\b", re.I)
_MD_VALUE = re.compile(rf"^\s*(?P<val>{_NUM}|\d\++|[A-Za-z]+)\s*(?:\((?P<note>[^)]*)\))?\s*$")


def parse_markdown_table(
    pages: list[str], vocab: Vocabulary, *, unreliable: bool = False
) -> list[dict]:
    """Lab tables written as markdown by older sidecar writers::

    Odobrané: 03.03.2027 07:15 · …
    | Test | Hodnota | Jednotky | Ref. medze |
    |---|---|---|---|
    | WBC | 4.21 | G/l | 3.5 - 10 |
    | HGB | 119 (znížené) | g/l | 120 - 156 |
    """
    out: list[dict] = []
    for page_no, text in enumerate(pages, start=1):
        when = None
        cols: list[str] | None = None
        for line in text.splitlines():
            if m := _OKB_SAMPLED.search(_rn(line)):
                when = _iso(m.group(1))
            row = _MD_ROW.match(line)
            if not row:
                cols = None if line.strip() else cols
                continue
            cells = [c.strip() for c in row.group(1).split("|")]
            if _MD_HEADER.search(" ".join(cells)):
                cols = [c.lower() for c in cells]
                continue
            if cols is None or all(set(c) <= set("-: ") for c in cells):
                continue
            label = cells[0]
            vm = _MD_VALUE.match(cells[1]) if len(cells) > 1 else None
            if not label or not vm:
                continue
            unit = cells[2] if len(cells) > 2 and cells[2] else None
            ref = cells[3] if len(cells) > 3 else ""
            lo = hi = None
            ref_text = None
            if rm := re.match(r"^\s*(-?[\d.,]+)\s*-\s*(-?[\d.,]+)\s*$", ref):
                lo, hi = _num(rm.group(1)), _num(rm.group(2))
            elif cm := re.match(r"^\s*([<>])\s*([\d.,]+)\s*$", ref):
                bound = _num(cm.group(2))
                lo, hi = (bound, None) if cm.group(1) == ">" else (None, bound)
                ref_text = ref.strip()
            elif ref.strip():
                ref_text = ref.strip()[:120]
                hi = _upper_from_text(ref_text)  # "nefajčiar <2,5; fajčiar <5"
            note = (vm.group("note") or "").lower()
            arrow = (
                "▲"
                if "zvýš" in note or "zvys" in note
                else ("▼" if "zníž" in note or "zniz" in note else None)
            )
            f = _fact(
                vocab,
                label=label,
                abbr=None,
                raw_value=vm.group("val"),
                unit=unit,
                lo=lo,
                hi=hi,
                ref_text=ref_text,
                arrow=arrow,
                when=when,
                page=page_no,
                evidence=line,
                unreliable=unreliable,
            )
            if f:
                out.append(f)
    return out


_INLINE_ITEM = re.compile(
    r"^\s*(?P<label>[^\W\d_][^;:]{0,40}?)\s+(?P<val>[<>]?\d+(?:[.,]\d+)?)\s*(?P<unit>[^\d\s;(][^\d;(]{0,15})?\s*$"
)
# "Neutrofily 53,4 (abs 2,10)": the percentage and the absolute count in one item
_INLINE_ABS = re.compile(
    r"^\s*(?P<label>[^\W\d_][^;:()]{0,40}?)\s+(?P<val>\d+(?:[.,]\d+)?)\s*%?\s*"
    r"\(\s*abs\.?\s*(?P<abs>\d+(?:[.,]\d+)?)\s*\)\s*$"
)
# items are separated by ";" or by ", " before the next label (decimal commas have no space)
_INLINE_SPLIT = re.compile(r";|,\s+(?=[^\W\d_])")
_INLINE_ARROW = {"↑": "▲", "↓": "▼", "▲": "▲", "▼": "▼"}
# vital signs ("TK 120/80, P 72, SpO2 98%, TT 36,6") are not lab results: "P" is the pulse
_VITALS = re.compile(r"\bTK\s*\d+\s*/\s*\d+|\bSpO2\b|\bTT\s*\d", re.I)
# study statistics in reference articles ("HR 1.42; 95% CI 1.1-1.8; P .003")
_STATS = re.compile(
    r"\b(HR|OR|RR)\s*[=:]?\s*\d|\b\d{2}\s*%\s*CI\b|\bCI\b|\bP\s*[=<>]|\bcohort\b", re.I
)
_DATE_RANGE_BEFORE = re.compile(r"(\d{1,2}\.|\d{4})\s?[–-]\s?$")


_SEG_DATE = re.compile(r"(?<![\d.])(\d{1,2})\.\s?(\d{1,2})\.(?:\s?(\d{4}))?(?![\d,])")


def _segment_date(segment: str) -> tuple[int, int, int | None, str | None] | None:
    """(day, month, year or None, range start) printed in the prefix of a ";"
    segment ("labs 9.9.: WBC …"). A range ("3.–4.9.2027", "14.7.2027-15.7.2027")
    is returned with its END; the caller dates the fact at that end and keeps
    both ends in the metadata (#726)."""
    if ":" not in segment:
        return None
    prefix = _rn(segment.replace("*", "").rsplit(":", 1)[0])
    hits = list(_SEG_DATE.finditer(prefix))
    if not hits:
        return None
    hit = hits[-1]
    d, mo, y = (int(g) if g else None for g in hit.groups())
    if not (1 <= d <= 31 and 1 <= mo <= 12):
        return None
    before = prefix[: hit.start()]
    if not _DATE_RANGE_BEFORE.search(before):
        return d, mo, y, None
    if len(hits) > 1 and re.fullmatch(r"\s?[–-]\s?", prefix[hits[-2].end() : hit.start()]):
        d0, mo0, y0 = (int(g) if g else None for g in hits[-2].groups())  # "14.7.2027-15.7.2027"
    elif m := re.search(r"(\d{1,2})\.\s?[–-]\s?$", before):
        d0, mo0, y0 = int(m.group(1)), mo, y  # "3.–4.9.2027"
    else:
        return d, mo, y, "?"
    y0 = y0 or y
    start = f"{y0:04d}-{mo0:02d}-{d0:02d}" if y0 else f"{mo0:02d}-{d0:02d}"
    return d, mo, y, start


def _continues(prev: str, nxt: str) -> bool:
    """Is ``nxt`` the visual continuation of the result list in ``prev``?

    Only list lines (>= 2 ";" items) not ending a sentence are joined, and only
    when the next line carries on the list: it starts with the value of a split
    item, the previous line ends with a label that still lacks its value, or
    the next line is itself a ";" list continuing the same run (#660)."""
    p, n = prev.rstrip(), nxt.strip()
    if not n or p.count(";") < 2 or p.endswith((".", ":")):
        return False
    tail = p.rsplit(";", 1)[-1]
    label_without_value = bool(tail.strip()) and not re.search(r"\d", tail)
    return (
        bool(re.match(r"^[<>]?\s*\d", n))
        or label_without_value
        or (p.endswith(";") and n.count(";") >= 1 and not _LINE_DATE.search(_rn(n)))
    )


# Two results of one test under a period: "CEA S 7,3 .. 6,1" (older .. newer).
# Never read here (the LLM lab extractor gives two results, v17); such a line
# is still a result line, so it does not end the dated block it stands in.
_PAIR_LABEL = re.compile(r"^\s*([^\W\d_][^;:]{0,40}?)\s+\d+(?:[.,]\d+)?\s*\.\.(?!\.)")


def _names_pair(line: str, vocab: Vocabulary) -> bool:
    """Does a segment of ``line`` print a pair of results of a KNOWN test?"""
    hits = (_PAIR_LABEL.match(s) for s in line.replace("*", "").split(";"))
    return any(m and vocab.match(m.group(1)) for m in hits)


def _join_wrapped(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        if out and _continues(out[-1], line):
            out[-1] = out[-1].rstrip() + " " + line.strip()
        else:
            out.append(line)
    return out


def _inline_items(line: str) -> list[tuple]:
    """(label, value, unit, arrow, segment date) for every result item of a line."""
    out = []
    seg_date = None
    for segment in line.split(";"):
        seg_date = _segment_date(segment) or seg_date  # later items keep the last date
        parts = re.split(r",\s+(?=[^\W\d_])", segment)
        for item in parts:
            item = re.sub(r"^.*:\s*", "", item.replace("*", ""))  # "Lab 1.2.2027: **CEA …"
            item = re.sub(r"\s*\(ref\.?[^()]*\)\s*\.?\s*$", "", item, flags=re.I)  # "(ref 0–37)"
            arrow = next((_INLINE_ARROW[c] for c in item if c in _INLINE_ARROW), None)
            item = re.sub(r"[↑↓▲▼]", "", item).strip().rstrip(".").strip()
            if len(parts) == 1:  # "CA 19-9 812,4 (zakrúžkované)" in a ";" list
                item = re.sub(r"\s*\([^()\d,]*\)$", "", item)
            if a := _INLINE_ABS.match(item):
                out.append((a.group("label"), a.group("val"), None, None, seg_date))
                out.append((a.group("label") + " abs.", a.group("abs"), None, None, seg_date))
            elif m := _INLINE_ITEM.match(item):
                out.append((m.group("label"), m.group("val"), m.group("unit"), arrow, seg_date))
    return out


_LINE_DATE = re.compile(r"\b(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})\b")
# the end of a full-date range right after a line date: "17.3.2028 - 26.3.2028"
_RANGE_END_AFTER = re.compile(r"\s?[–-]\s?(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})\b")


def _day_iso(m: re.Match) -> str:
    """ISO day of a (day, month, year) match."""
    return f"{int(m.group(3)):04d}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"


def _year_for(day: int, month: int, ref: str | None) -> int | None:
    """Year of a day-month date seen in a document dated ``ref``.

    A measurement cannot postdate its report: the same year when that gives a
    date on or before ``ref``; the year before when the month is at least six
    months later ("15.12." in a January report); otherwise None (a date just
    after the report is a print or control date, not a sample date)."""
    if not ref or not re.match(r"\d{4}-\d{2}-\d{2}", ref):
        return None
    year, ref_month, ref_day = int(ref[:4]), int(ref[5:7]), int(ref[8:10])
    if (month, day) <= (ref_month, ref_day):
        return year
    return year - 1 if month - ref_month >= 6 else None


# Block headers (#661, maintainer decision 2026-11-10): a lab block in a report
# is often introduced by a line that is only its date or date range
# ("14.7.2027 - 15.7.2027:", "Vykonané vyšetrenia: laboratórne 3.8.2027:") or by
# the sampling line ("Odobrané 3.8.2027 07:40 …"); its result lines follow,
# maybe after specimen labels ("sérum OKB"). Strict on purpose: anything else
# between the header and the values ends the block.
_HEADER_DATES = re.compile(
    r"^\s*(?:[^\d|:;]{0,40}:\s*)?[^\d|:;]{0,20}?"
    r"(?P<dates>\d{1,2}\.\s?\d{1,2}\.(?:\s?\d{4})?"
    r"(?:\s?[–-]\s?\d{1,2}\.(?:\s?\d{1,2}\.)?(?:\s?\d{4})?)?)\s*:\s*$"
)
_SAMPLED = re.compile(r"^\s*Odobran[éáa]\s+(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})\b", re.I)
_SPECIMEN = re.compile(r"^[^\d;|:]{1,30}$")  # "sérum OKB", "krv EDTA"
_NUMBERS_ONLY = re.compile(r"^[\d\s,.<>]+$")  # a wrapped value ("99,9")


def _block_header(line: str) -> tuple[int, int, int | None, str | None] | None:
    """(day, month, year or None, range start) when ``line`` opens a lab block."""
    text = _rn(line.replace("*", "").strip())
    if not text or text.startswith(("|", "#")):
        return None
    if m := _SAMPLED.match(text):
        d, mo, y = (int(g) for g in m.groups())
        return (d, mo, y, None) if 1 <= d <= 31 and 1 <= mo <= 12 else None
    if m := _HEADER_DATES.match(text):
        return _segment_date(m.group("dates") + ":")
    return None


def _keeps_block(line: str, is_results: bool) -> bool:
    """Can ``line`` sit between a block header and the block's values?"""
    text = line.replace("*", "").strip()
    return (
        not text
        or is_results
        or bool(_NUMBERS_ONLY.match(text))
        or (bool(_SPECIMEN.match(text)) and not text.startswith(("|", "#")))
    )


def _line_range_start(before: str, end_iso: str | None) -> str | None:
    """Start day of "5.–6.5.2027" (same month and year as the end)."""
    m = re.search(r"(\d{1,2})\.\s?[–-]\s?$", before)
    if not m or not end_iso:
        return None
    return f"{end_iso[:8]}{int(m.group(1)):02d}"


def range_window(meta: dict) -> tuple[str, str] | None:
    """(start, end) days of a value dated under a closed printed range (#726)."""
    lo, hi = meta.get("date_range_start"), meta.get("date_range_end")
    return (str(lo)[:10], str(hi)[:10]) if lo and hi else None


def _date_at_range_end(fact: dict, meta: dict, start: str | None) -> None:
    """Date a value printed under a date range at the range END (#726, which
    supersedes the #659 midpoint): the latest possible draw date, usually the
    report or visit date. The original states only the period, so the middle
    of it would be a day printed nowhere. ``occurred_at`` stays the end;
    ``date_range_start``/``_end`` keep the window (dedupe, corroboration,
    date conflicts, re-read keys) and ``date_precision="range"`` says that
    ``occurred_at`` is not the draw day. An unknown start keeps the end and is
    marked open."""
    from datetime import date as _date

    end = fact.get("occurred_at")
    meta["date_range_end"] = end
    meta["date_precision"] = "range"
    if not end or not start or start == "?":
        meta["date_range_open"] = True
        return
    if len(start) == 5:  # "MM-DD": the year of the end
        start = f"{end[:4]}-{start}"
    try:
        d0, d1 = _date.fromisoformat(start[:10]), _date.fromisoformat(end[:10])
    except ValueError:
        meta["date_range_open"] = True
        return
    if d0 > d1:
        meta["date_range_open"] = True
        return
    meta["date_range_start"] = d0.isoformat()


def parse_inline_results(
    pages: list[str],
    vocab: Vocabulary,
    *,
    report_date: str | None = None,
    unreliable: bool = False,
) -> list[dict]:
    """Result lines quoted inside clinic reports (#635)::

        CEA S 38,2; CA 19-9 655,1; KREA S 61,0; NA v sére 139,0

    Verification (#659): a missing printed unit is fine (the code's canonical
    unit, ``unit_source=implied``); a printed date range is a printed date, so
    its values stay verifiable: they are dated at the range END, with both ends
    and ``date_precision="range"`` in the metadata (#726, superseding the #659
    midpoint). Only a value without any date of its own (``date_source=report``)
    or under a range without a known start (``date_range_open``) is unverified,
    with reason ``date_unknown``. At least two items must match known codes, so
    a sentence with numbers is never read as results.
    """
    out: list[dict] = []
    seen_keys: set = set()
    for page_no, text in enumerate(pages, start=1):
        prev = ""
        block = None  # (header date, header line) of the lab block we are in (#661)
        for line in _join_wrapped(text.splitlines()):
            skip = _NOT_DATA.search(line) or _VITALS.search(line) or _STATS.search(line)
            items = [] if skip else _inline_items(line)
            is_results = False
            if header := _block_header(line):
                block = (header, line.replace("*", "").strip()[:160])
            if len(_INLINE_SPLIT.split(line)) >= 2 and items:
                parsed = [(it, vocab.match(it[0]) or vocab.match_fuzzy(it[0])) for it in items]
                # two known codes in a ";" list ("CEA …; CA 19-9 …") are results too
                is_results = sum(1 for _, c in parsed if c) >= 2
                if is_results:
                    # dates are read with a Roman month as its number (#1168);
                    # the evidence stays the line as printed
                    dline, dprev = _rn(line), _rn(prev)
                    dm = _LINE_DATE.search(dline) or _LINE_DATE.search(dprev)
                    src_line = dline if _LINE_DATE.search(dline) else dprev
                    full_start = None
                    if dm and (tail := _RANGE_END_AFTER.match(src_line, dm.end())):
                        # "17.3.2028 - 26.3.2028" (#726): the first date is the range
                        # START, never a draw day; the values are dated at the end
                        full_start, dm = _day_iso(dm), tail
                    when = _day_iso(dm) if dm else report_date
                    ranged = bool(
                        dm and (full_start or _DATE_RANGE_BEFORE.search(src_line[: dm.start()]))
                    )
                    for (label, val, unit, arrow, seg_date), code_row in parsed:
                        if not code_row:
                            continue  # only known codes from free text
                        item_when, date_source = when, ("printed" if dm else "report")
                        own_date, from_block = seg_date, False
                        if not own_date and not dm and block:
                            own_date, from_block = block[0], True  # the block's header date
                        if own_date:  # the segment's own date beats any other date in the line
                            d, mo, y, range_start = own_date
                            year = y or _year_for(d, mo, report_date or when)
                            if year:
                                item_when = f"{year:04d}-{mo:02d}-{d:02d}"
                                date_source = "printed" if y else "printed_no_year"
                                if range_start:
                                    date_source = "printed_range"
                        unit = (unit or "").strip() or None
                        printed_unit = bool(unit and _UNIT_HINT.search(unit))
                        f = _fact(
                            vocab,
                            label=label,
                            abbr=None,
                            raw_value=val,
                            unit=unit if printed_unit else None,
                            lo=None,
                            hi=None,
                            ref_text=None,
                            arrow=arrow,
                            when=item_when,
                            page=page_no,
                            evidence=line,
                            unreliable=unreliable,
                        )
                        if not f:
                            continue
                        meta = {**(f.get("metadata") or {}), "date_source": date_source}
                        if from_block and date_source != "report":
                            meta["date_evidence"] = block[1]  # the header line, verbatim
                            meta["date_from"] = "block_header"
                        start = own_date[3] if own_date else None
                        if ranged and not own_date:
                            meta["date_source"] = "printed_range"  # "5.–6.5.2027"
                            start = full_start or _line_range_start(
                                src_line[: dm.start()], f["occurred_at"]
                            )
                        if meta["date_source"] == "printed_range":
                            _date_at_range_end(f, meta, start)
                        if not printed_unit:
                            meta["unit_source"] = "implied"  # canonical unit of the code
                        reasons = list(meta.pop("unverified_reasons", []))
                        if meta["date_source"] == "report":
                            reasons.append("date_unknown")  # quoted without its own date
                        if meta.get("date_range_open"):
                            reasons.append("date_unknown")
                        if reasons:
                            meta["unverified_reasons"] = sorted(set(reasons))
                        f["verification"] = "unverified" if reasons else "machine"
                        f["metadata"] = meta
                        # a range value now shares its end day with a value printed
                        # for that day: both are kept, the read-time dedupe decides
                        key = (f["code"], f["occurred_at"], f["value_num"], f["value_text"],
                               meta.get("date_precision"))  # fmt: skip
                        if key in seen_keys:
                            continue  # the same line quoted twice in one report
                        seen_keys.add(key)
                        out.append(f)
            # a line keeps the block only with a result of a KNOWN code (exact, not
            # fuzzy): "Dexametazón 8 mg" or "Hmotnosť 72 kg" must end it (#683 review)
            known = is_results or any(vocab.match(it[0]) for it in items)
            known = known or (not skip and _names_pair(line, vocab))
            if not _block_header(line) and not _keeps_block(line, known):
                block = None  # prose, a table or another dated line ends the block
            if line.strip():
                prev = line
    return out


# Categories whose sidecars may quote results inline ("WBC 5,1; HGB 120; …").
# Lab sheets are included (#676): Cowork-era sheets were written as condensed
# inline lists under an "Odobrané <date>" line. The table parsers still run
# first; the inline parser only runs when they find nothing (first wins).
INLINE_CATEGORIES = ("report", "discharge", "chemo_sheet", "imaging", "surgery", "labs")


def extract_lab_facts(
    pages: list[str],
    vocab: Vocabulary,
    *,
    unreliable: bool = False,
    report_date: str | None = None,
    inline: bool = False,
    sex: str | None = None,
):
    """(facts, extractor id) — the first format that yields anything wins.
    ``[chart: …]`` blocks are never data (#609): removed before any parser runs."""
    pages = strip_charts_pages(pages)
    for name, fn in (
        ("rule:bory-v1", parse_bory),
        ("rule:okb-v1", parse_okb),
        ("rule:mdtable-v1", parse_markdown_table),
    ):
        facts = fn(pages, vocab, unreliable=unreliable)
        if facts:
            return _sex_generic(facts, sex), name
    if inline:  # results quoted inside clinic reports
        facts = parse_inline_results(pages, vocab, report_date=report_date, unreliable=unreliable)
        if facts:
            return _sex_generic(facts, sex), "rule:inline-v1"
    return [], None


def _sex_generic(facts: list[dict], sex: str | None) -> list[dict]:
    """Sex-specific generic flags (HGB), only without a printed range or flag."""
    key = (sex or "").strip().lower()
    for f in facts:
        ranges = GENERIC_REF_BY_SEX.get(f.get("code") or "")
        if (
            not ranges
            or key not in ranges
            or f.get("flag")
            or f.get("ref_low") is not None
            or f.get("ref_high") is not None
            or f.get("value_canonical") is None
        ):
            continue
        lo, hi = ranges[key]
        if flag := _flag(f["value_canonical"], lo, hi, None):
            f["flag"] = flag
            f["metadata"] = {**(f.get("metadata") or {}), "flag_source": "generic"}
    return facts


# Values computed from other values of the same panel (#672): two different
# draws can land on the same number, so they never count as matching evidence.
DERIVED_CODES = frozenset(
    {"OSMO", "EGFR", "CA_CORR", "SII", "NLR", "TIBC", "TSAT", "TIBC_CALC", "TSAT_CALC"}
)


def _fact_meta(r: dict) -> dict:
    try:
        return json.loads(r.get("metadata_json") or "{}")
    except ValueError:
        return {}


def _fact_day(r: dict) -> str:
    return (r.get("occurred_at") or "")[:10]


def _draws(rows: list[dict]) -> dict[tuple, dict]:
    """(document, day) → {code: (value, unit, fact id)} of non-unverified facts."""
    draws: dict[tuple, dict] = {}
    for r in rows:
        if r["verification"] != "unverified" and r.get("value_canonical") is not None:
            draws.setdefault((r["source_document_id"], _fact_day(r)), {})[r["code"]] = (
                r["value_canonical"], r.get("unit_canonical"), r["id"],
            )  # fmt: skip
    return draws


def _range_starts(rows: list[dict]) -> dict[tuple, str]:
    """(document, day) → the earliest printed range start of its non-unverified
    facts (#726), the same facts ``_draws`` uses.

    A value under a printed range sits at the range END, so its (document,
    day) stands for every day from that start to the end. Keys without a
    range value are absent: the day is exact."""
    starts: dict[tuple, str] = {}
    for r in rows:
        window = r["verification"] != "unverified" and range_window(_fact_meta(r))
        if window:
            key = (r["source_document_id"], _fact_day(r))
            starts[key] = min(window[0], starts.get(key, window[0]))
    return starts


def _block_matches(block: dict, values: dict) -> bool:
    """Is ``block`` (code → (value, unit)) a quote of the draw ``values``?
    Most of its comparable (non-derived) codes must equal that draw, at least
    two of them, and no comparable code may differ."""
    comparable = [c for c in block if c not in DERIVED_CODES and c in values]
    if len(comparable) < 2:
        return False
    same = sum(1 for c in comparable if values[c][:2] == block[c])
    real = [c for c in block if c not in DERIVED_CODES]
    return same == len(comparable) and same * 2 > len(real)


def corroborations(rows: list[dict], *, window_days: int = 60) -> list[tuple[int, str, int]]:
    """Report-quoted values that are a quote of a real draw (#659, #672).

    The values of one report day whose only reason to be unverified is
    ``date_unknown`` form a block. The block is a quote of draw D when D is in
    another document, 1–60 days earlier, and most of the block's non-derived
    codes equal D's values, at least two, none different. Then every value of
    the block that equals D is re-dated to D: a value is never torn off its
    block, and a coincidence of two numbers (or a derived value such as OSMO)
    never re-dates anything. Returns (fact id, draw day, id of the matching
    draw fact).

    A draw dated under a printed range (#726) sits at its range end, which
    must precede the quote. When the latest match is such a range and a draw
    with an exact day inside that range matches too, the exact day wins: it is
    the same measurement, dated precisely."""
    from datetime import date as _date

    def as_date(d: str):
        try:
            return _date.fromisoformat(d)
        except ValueError:
            return None

    draws = _draws(rows)
    starts = _range_starts(rows)
    blocks: dict[tuple, list[dict]] = {}
    for r in rows:
        if r["verification"] != "unverified" or r.get("value_canonical") is None:
            continue
        if _fact_meta(r).get("unverified_reasons") != ["date_unknown"]:
            continue
        blocks.setdefault((r["source_document_id"], _fact_day(r)), []).append(r)
    out = []
    for (doc, bday), facts in blocks.items():
        d0 = as_date(bday)
        block = {f["code"]: (f["value_canonical"], f.get("unit_canonical")) for f in facts}
        matches = []
        for (ddoc, dday), values in draws.items():
            d1 = as_date(dday)
            if ddoc == doc or not d0 or not d1 or not 0 < (d0 - d1).days <= window_days:
                continue
            if _block_matches(block, values):
                matches.append((dday, starts.get((ddoc, dday)), values))  # day, range start
        best = max(matches, key=lambda m: m[0], default=None)
        if best and best[1]:  # a range: an exact day inside it is the same draw
            exact = [m for m in matches if not m[1] and best[1] <= m[0]]
            best = max(exact, key=lambda m: m[0], default=best)
        if best:
            dday, _, values = best
            for f in facts:
                hit = values.get(f["code"])
                if hit and hit[:2] == block[f["code"]]:
                    out.append((f["id"], dday, hit[2]))
    return out


def date_conflicts(rows: list[dict], *, window_days: int = 60) -> list[tuple[int, str]]:
    """Header-dated blocks that are really a quote of another draw (#672).

    A block of machine facts dated by its lab-block header
    (``date_from=block_header``) whose values match another document's draw
    on a different day, by the same majority rule as corroboration, has two
    competing dates. Neither wins silently: returns (fact id, conflicting
    draw day) so the caller marks the block unverified (``date_conflict``).

    Both directions within 60 days count: a later lab sheet identical to an
    earlier report block most likely means the report quoted it under a
    wrong header date, so the block conservatively goes unverified. Two
    header-dated documents that match each other both go unverified.

    Dates are compared as spans (#726): a value under a printed range stands
    for every day of the range, so a block and a draw whose days or ranges
    overlap agree (a range header quoting a lab sheet from inside its range
    is no conflict); only disjoint dates conflict."""
    from datetime import date as _date

    def as_date(d: str):
        try:
            return _date.fromisoformat(d)
        except ValueError:
            return None

    draws = _draws(rows)
    starts = _range_starts(rows)
    blocks: dict[tuple, list[dict]] = {}
    for r in rows:
        if r["verification"] != "machine" or r.get("value_canonical") is None:
            continue
        if _fact_meta(r).get("date_from") != "block_header":
            continue
        blocks.setdefault((r["source_document_id"], _fact_day(r)), []).append(r)
    out = []
    for (doc, bday), facts in blocks.items():
        d0 = as_date(bday)
        b_lo = starts.get((doc, bday), bday)
        block = {f["code"]: (f["value_canonical"], f.get("unit_canonical")) for f in facts}
        for (ddoc, dday), values in draws.items():
            d1 = as_date(dday)
            if ddoc == doc or not d0 or not d1:
                continue
            if b_lo <= dday and starts.get((ddoc, dday), dday) <= bday:
                continue  # the same day, or overlapping printed ranges: no conflict
            if abs((d0 - d1).days) > window_days:
                continue
            if _block_matches(block, values):
                out.extend((f["id"], dday) for f in facts)
                break
    return out


def unverified_metric(rows: list[dict]) -> dict:
    """Share of unverified coded values and the reasons (benchmark ≤ 20 %, #658)."""
    from collections import Counter

    total = len(rows)
    reasons: Counter = Counter()
    unverified = 0
    for r in rows:
        if r["verification"] != "unverified":
            continue
        unverified += 1
        try:
            m = json.loads(r.get("metadata_json") or "{}")
        except ValueError:
            m = {}
        for reason in m.get("unverified_reasons") or ["unspecified"]:
            reasons[reason] += 1
    return {
        "coded": total,
        "unverified": unverified,
        "unverified_pct": round(100 * unverified / total, 1) if total else 0.0,
        "reasons": dict(reasons.most_common()),
    }
