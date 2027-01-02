"""Grounding guard of the chat core (#1020): numbers and dates must come from data.

Every number and date in a final answer must appear in a tool result of this
turn or in the question (plus today's date, which the system prompt gives the
model). Tokens are normalised before they are compared:

* dates: ISO, ``d.m.yyyy``, ``d/m/yyyy``, ``10. júna 2027``, ``June 10, 2027``,
  ``10 June 2027`` → ``YYYY-MM-DD``; month + year → ``YYYY-MM``; a date in the
  pool also grounds its year, year-month, month and day numbers; a day
  written without its year as ``4.3.`` (trailing dot, it tokenises as the
  decimal ``4.3``) is grounded only by a date with that day and month in the
  pool, never as a bare decimal (``short_dates``; #1071 q12);
* numbers: decimal comma = point (``7,9`` = ``7.9``), trailing zeros dropped
  (``4.80`` = ``4.8``); single-digit integers are skipped (ordinals and counts:
  "6. cyklus", "3 dokumenty");
* unit and exponent notation is never a value: ``×10⁹``, ``x 10^9``, ``10^9/L``,
  ``x10E9``, ``*10e12`` and any superscript digit are removed before
  tokenising, so ``×10⁹/L`` is not the number 109;
* marker names with digits (``CA 19-9``, ``CA 125``, ``CA 15-3``) are names.

``prune`` is the cheap repair before a regeneration (#1020): it drops the one
line or sentence that holds an ungrounded token, under strict conditions.

A number the model computed is allowed only when the two source values it
comes from (difference, sum or percent change) are both in the same answer
and both grounded (``computed_ok``).

Pure functions, no I/O, no logging.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field


def fold(text: str) -> str:
    """Lower case without diacritics (matching only)."""
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in nfkd if not unicodedata.combining(c)).lower()


_MONTHS = {
    "januar": 1, "januara": 1, "january": 1, "jan": 1,
    "februar": 2, "februara": 2, "february": 2, "feb": 2,
    "marec": 3, "marca": 3, "march": 3, "mar": 3,
    "april": 4, "aprila": 4, "apr": 4,
    "maj": 5, "maja": 5, "may": 5,
    "jun": 6, "juna": 6, "june": 6,
    "jul": 7, "jula": 7, "july": 7,
    "august": 8, "augusta": 8, "aug": 8,
    "september": 9, "septembra": 9, "sep": 9, "sept": 9,
    "oktober": 10, "oktobra": 10, "october": 10, "oct": 10,
    "november": 11, "novembra": 11, "nov": 11,
    "december": 12, "decembra": 12, "dec": 12,
}  # fmt: skip
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))


def _iso(y: str, m: int | str, d: int | str | None = None) -> str | None:
    m_i, y_i = int(m), int(y)
    if not 1 <= m_i <= 12 or not 1000 <= y_i <= 9999:
        return None
    if d is None:
        return f"{y_i:04d}-{m_i:02d}"
    d_i = int(d)
    return f"{y_i:04d}-{m_i:02d}-{d_i:02d}" if 1 <= d_i <= 31 else None


_DATE_PATTERNS: list[tuple[re.Pattern, Callable[[re.Match], str | None]]] = [
    (re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)"), lambda m: _iso(m[1], m[2], m[3])),
    (re.compile(r"(?<!\d)(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})(?!\d)"),
     lambda m: _iso(m[3], m[2], m[1])),
    (re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)"), lambda m: _iso(m[3], m[2], m[1])),
    (re.compile(rf"(?<!\d)(\d{{1,2}})\.?\s+({_MONTH_RE})\.?,?\s+(\d{{4}})(?!\d)"),
     lambda m: _iso(m[3], _MONTHS[m[2]], m[1])),
    (re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}}),?\s+(\d{{4}})(?!\d)"),
     lambda m: _iso(m[3], _MONTHS[m[1]], m[2])),
    (re.compile(rf"\b({_MONTH_RE})\.?\s+(\d{{4}})(?!\d)"), lambda m: _iso(m[2], _MONTHS[m[1]])),
    (re.compile(r"(?<!\d)(\d{4})-(\d{2})(?![\d-])"), lambda m: _iso(m[1], m[2])),
]  # fmt: skip

_SUPERSCRIPTS = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"
# "×10⁹", "x 10^9", "x10E9", "*10e12", "· 10^-3", and a bare "10^9" / "10E9" /
# "10⁹" (a unit like "10^9/L"): exponent notation, never a value.
_EXPONENT_RE = re.compile(
    rf"(?:[×xX*·]\s*)?(?<![\d.,])10\s*(?:\^\s*[-−+]?\d+|[eE]\s*[-−+]?\d+\b|[{_SUPERSCRIPTS}]+)",
)
_SUPERSCRIPT_RE = re.compile(f"[{_SUPERSCRIPTS}]+")
_MARKER_NAME_RE = re.compile(r"\bca[\s-]?\d{2,3}(?:\s?[-‑/]\s?\d{1,2})?\b")
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?")


def _norm_number(raw: str) -> str:
    value = float(raw.replace(",", "."))
    if value == int(value):
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _strip_notation(text: str) -> str:
    """Exponent notation and superscripts out, BEFORE folding: NFKD turns a
    superscript nine into a plain 9, so "10⁹" would fold to "109"."""
    text = _EXPONENT_RE.sub(" ", (text or "").replace("−", "-"))
    return _SUPERSCRIPT_RE.sub(" ", text)


def _dates_masked(text: str) -> tuple[str, list[str]]:
    """The folded text with notation, marker names and dates blanked out, and
    the normalised dates found (the first stage of ``tokens``)."""
    folded = _MARKER_NAME_RE.sub(" ", fold(_strip_notation(text)))
    out: list[str] = []
    for pattern, conv in _DATE_PATTERNS:

        def repl(m: re.Match, conv=conv) -> str:
            iso = conv(m)
            if iso is None:
                return m[0]
            out.append(iso)
            return " " * len(m[0])

        folded = pattern.sub(repl, folded)
    return folded, out


def tokens(text: str) -> list[str]:
    """Normalised numbers and dates of a text, in order (see the module docstring)."""
    folded, out = _dates_masked(text)
    for m in _NUMBER_RE.finditer(folded):
        num = _norm_number(m[0])
        if re.fullmatch(r"\d", num):
            continue
        out.append(num)
    return out


def pool(texts: Iterable[str]) -> set[str]:
    """Every token of the texts, plus the year, year-month, month and day of
    each date (an answer may say "15. júla" without the year)."""
    found: set[str] = set()
    for text in texts:
        for tok in tokens(text):
            found.add(tok)
            parts = tok.split("-")
            if len(parts) >= 2 and len(parts[0]) == 4:
                found.update({parts[0], f"{parts[0]}-{parts[1]}", str(int(parts[1]))})
                if len(parts) == 3:
                    found.add(str(int(parts[2])))
    return found


# #1071: the kind of an ungrounded token, for the scorecard (a code, never the
# token): which kind of value a model keeps inventing after the regeneration.
SHAPES = ("date", "month", "year", "integer", "decimal", "other")


def shape(tok: str) -> str:
    """The shape code of one normalised token (see ``SHAPES``)."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
        return "date"
    if re.fullmatch(r"\d{4}-\d{2}", tok):
        return "month"
    if re.fullmatch(r"(?:19|20)\d{2}", tok):
        return "year"
    if re.fullmatch(r"\d+", tok):
        return "integer"
    if re.fullmatch(r"\d+\.\d+", tok):
        return "decimal"
    return "other"


def _is_number(tok: str) -> bool:
    return bool(re.fullmatch(r"\d+(?:\.\d+)?", tok))


def _decimals(tok: str) -> int:
    return len(tok.split(".", 1)[1]) if "." in tok else 0


def computed_ok(value: str, grounded_numbers: list[str]) -> bool:
    """``value`` is a difference, sum or percent change of two grounded numbers
    that both appear in the same answer (rounded to ``value``'s decimals)."""
    if not _is_number(value):
        return False
    x = float(value)
    tol = 0.5 * 10 ** (-_decimals(value)) + 1e-9
    nums = [float(n) for n in dict.fromkeys(grounded_numbers) if _is_number(n)]
    for i, a in enumerate(nums):
        for b in nums[i + 1 :]:
            candidates = [abs(a - b), a + b]
            for base, other in ((a, b), (b, a)):
                if base:
                    candidates.append(abs((other - base) / base * 100))
            if any(abs(c - x) <= tol for c in candidates):
                return True
    return False


@dataclass
class Check:
    """Result of one grounding check (counts are reported, tokens never logged)."""

    checked: int = 0
    ungrounded: list[str] = field(default_factory=list)
    computed_allowed: int = 0

    @property
    def ok(self) -> bool:
        return not self.ungrounded


# a day and month without the year, written with a trailing dot ("4.3.",
# "12.10."), not part of a longer number or a full date (those are masked first)
_SHORT_DATE_RE = re.compile(r"(?<![\d.,])(\d{1,2})\.(\d{1,2})\.(?!\d)")


def short_dates(answer: str, found: set[str]) -> set[str]:
    """#1071 q12: the decimal tokens of ``answer`` that are really a day
    written without its year ("4.3." reads as 4.3) AND whose day and month
    is a full date in the pool ``found``. Only the short-date spelling with
    its trailing dot counts: a bare "4.3" (e.g. a lab value) never does."""
    days = {(int(t[8:10]), int(t[5:7])) for t in found if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t)}
    folded, _dates = _dates_masked(answer)
    out: set[str] = set()
    for m in _SHORT_DATE_RE.finditer(folded):
        d, mo = int(m[1]), int(m[2])
        if (d, mo) in days:
            out.add(_norm_number(f"{m[1]}.{m[2]}"))
    return out


def check(answer: str, sources: Iterable[str]) -> Check:
    """Which numbers and dates of ``answer`` appear in none of ``sources``."""
    return check_in(answer, pool(sources))


def check_in(answer: str, found: set[str]) -> Check:
    """``check`` against a pool that is already built."""
    toks = tokens(answer)
    allowed_short = short_dates(answer, found)
    grounded_numbers = [t for t in toks if t in found and _is_number(t)]
    result = Check(checked=len(toks))
    for tok in toks:
        if tok in found or tok in allowed_short:
            continue
        if computed_ok(tok, grounded_numbers):
            result.computed_allowed += 1
            continue
        if tok not in result.ungrounded:
            result.ungrounded.append(tok)
    return result


# ── #1020 prune: drop the offending line instead of regenerating the answer ──

# At most this many units may be dropped; a list (or table) with at least
# ``PRUNE_LONG_LIST_ROWS`` data rows may lose ``PRUNE_MAX_UNITS_LONG_LIST``
# rows (one bad row in six is still a mostly correct list; two in a short
# list is not).
PRUNE_MAX_UNITS = 1
PRUNE_MAX_UNITS_LONG_LIST = 2
PRUNE_LONG_LIST_ROWS = 6

_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_LIST_ROW_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
# A sentence ends at . ! ? followed by space and an upper-case letter or "["
# ("10. júna 2027" and "6. cyklus" never split; a date is checked again anyway).
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-ZÁÄČĎÉÍĹĽŇÓÔŔŠŤÚÝŽ\[])")


def sentence_breaks(line: str) -> Iterable[re.Match]:
    """The gaps after the finished sentences of a prose line."""
    return _SENTENCE_SPLIT_RE.finditer(line)


def is_list_row(line: str) -> bool:
    return bool(_LIST_ROW_RE.match(line))


_COUNT_RE = re.compile(r"(?<![\w.,])\d+(?![\w]|[.,]\d)")


@dataclass
class _Unit:
    line: int  # index of the line it belongs to
    text: str
    kind: str  # header | sep | row | prose
    table: int | None = None  # table id of a header / sep / row line


def _units(text: str) -> list[_Unit]:
    """Lines of a multi-line answer (list / table rows whole, prose lines split
    into sentences), or the sentences of a single-paragraph answer."""
    lines = text.split("\n")
    units: list[_Unit] = []
    table = None
    tables = 0
    for i, line in enumerate(lines):
        if not line.strip():
            table = None
            continue
        if line.lstrip().startswith("|") or _TABLE_SEP_RE.match(line):
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if _TABLE_SEP_RE.match(line) and "-" in line:
                units.append(_Unit(i, line, "sep", table))
            elif table is None and _TABLE_SEP_RE.match(nxt) and "-" in nxt:
                tables += 1
                table = tables
                units.append(_Unit(i, line, "header", table))
            else:
                units.append(_Unit(i, line, "row", table))
            continue
        table = None
        if _LIST_ROW_RE.match(line):
            units.append(_Unit(i, line, "row"))
            continue
        units.extend(_Unit(i, part, "prose") for part in _SENTENCE_SPLIT_RE.split(line) if part)
    return units


def _counts(text: str) -> list[int]:
    """Bare integers of two or more outside a date (e.g. the 3 of "3 documents")."""
    folded, _ = _dates_masked(text)
    return [int(m[0]) for m in _COUNT_RE.finditer(folded) if int(m[0]) >= 2]


def _recount(sentence: str, old: int, new: int) -> str | None:
    """``sentence`` with its one bare ``old`` integer outside a date replaced by
    ``new``, or None when there is not exactly one such integer."""
    # fold character by character so positions match the original text
    masked = "".join((fold(c) or " ")[0] for c in sentence)
    for pattern, conv in _DATE_PATTERNS:
        masked = pattern.sub(lambda m, conv=conv: " " * len(m[0]) if conv(m) else m[0], masked)
    hits = list(re.finditer(rf"(?<![\w.,]){old}(?![\w]|[.,]\d)", masked))
    if len(hits) != 1:
        return None
    start, end = hits[0].span()
    return sentence[:start] + str(new) + sentence[end:]


def prune(text: str, ungrounded: Iterable[str], sources: Iterable[str]) -> str | None:
    """``text`` without the line(s) / sentence(s) that hold an ungrounded token,
    or None when that is not safe (the caller then regenerates as before).

    Accepted only when: at most ``PRUNE_MAX_UNITS`` units are dropped
    (``PRUNE_MAX_UNITS_LONG_LIST`` for a list of ``PRUNE_LONG_LIST_ROWS``+ rows);
    no table header / separator and not the first prose sentence (the direct
    answer) is among them; a table keeps at least one data row; at least one
    grounded number or date remains; and the pruned text passes ``check``.

    Counts: when list rows are dropped, remaining prose that states a count (a
    bare integer of two or more outside a date) would mislead. When only rows
    are dropped and every such sentence holds exactly one count, equal to the
    ORIGINAL number of rows (the list's own count, "On 10 June 2027 there are
    3 documents:"), that integer is rewritten to the remaining row count when
    it is two or more (a one would break the plural); otherwise those
    sentences are dropped, the first one included, as long as a row remains.
    Any other count → None. The rewritten text still has to pass ``check``
    (single-digit integers are never checked; a larger new count must be in
    the sources). Uses the same ``tokens`` as ``check``; pure, no logging.
    """
    bad_tokens = set(ungrounded)
    sources = list(sources)
    units = _units(text)
    if not bad_tokens or not units:
        return None
    bad = [u for u in units if bad_tokens & set(tokens(u.text))]
    if not bad:
        return None
    rows = sum(1 for u in units if u.kind == "row")
    limit = PRUNE_MAX_UNITS_LONG_LIST if rows >= PRUNE_LONG_LIST_ROWS else PRUNE_MAX_UNITS
    if len(bad) > limit:
        return None
    if any(u.kind in ("header", "sep") for u in bad):
        return None
    dropped = {id(u) for u in bad}
    first_prose = next((u for u in units if u.kind == "prose"), None)
    if first_prose is not None and id(first_prose) in dropped:
        return None
    kept = [u for u in units if id(u) not in dropped]
    for t in {u.table for u in bad if u.table is not None}:
        if not any(u.kind == "row" and u.table == t for u in kept):
            return None
    edited: dict[int, str] = {}  # id(unit) → rewritten text
    if any(u.kind == "row" for u in bad):
        counted = [u for u in kept if u.kind == "prose" and _counts(u.text)]
        if counted:
            if not all(u.kind == "row" for u in bad):
                return None
            if any(_counts(u.text) != [rows] for u in counted):
                return None  # a count that is not the list's own
            remaining = rows - len(bad)
            if remaining < 1 or not any(u.kind == "row" for u in kept):
                return None
            rewritten = {id(u): _recount(u.text, rows, remaining) for u in counted}
            if remaining >= 2 and all(rewritten.values()):
                edited.update(rewritten)
            else:
                dropped |= {id(u) for u in counted}
    out_lines: list[str] = []
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if not line.strip():
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue
        parts = [u for u in units if u.line == i]
        if all(id(u) in dropped for u in parts):
            continue  # every unit of the line dropped
        if any(id(u) in dropped or id(u) in edited for u in parts):
            line = " ".join(edited.get(id(u), u.text) for u in parts if id(u) not in dropped)
        out_lines.append(line)
    pruned = "\n".join(out_lines).strip()
    if not pruned or not tokens(pruned):
        return None
    return pruned if check(pruned, sources).ok else None
