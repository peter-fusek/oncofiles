"""Roman-numeral months in printed dates (#1168).

Older Slovak and Czech documents print a date with its month as a Roman
numeral: ``21.XI.2031``, ``3. IV. 2032``, ``12.vii.33``. This module is the
ONE place that knows that form; every date reader that reads a dotted
day.month.year date calls it, so a Roman month reads exactly like its numeric
month (``21.XI.2031`` == ``21.11.2031``, ``12.vii.33`` == ``12.7.33``) and
every existing rule (two-digit years only where anchored, birth dates, ranges)
applies to it unchanged. Data, not layout: only the numerals I to XII,
case-insensitive, with optional spaces after the dots.

* ``normalise(text)`` rewrites a day + Roman month (``D.ROMAN.``, followed by
  a 2- or 4-digit year, or by a range dash: ``3.V.–9.V.2031``) to the compact
  numeric form ``D.M.``. The text gets shorter, so a caller that needs the
  ORIGINAL positions (evidence, blanking) uses the patterns below instead.
* ``normalise(text, month_only=True)`` also rewrites a month and year printed
  on their own (``XI.2031`` → ``11.2031``, four-digit year only), for the
  readers that already accept a numeric month/year (the #919 month-precision
  rule, the clinical verifier's month dates).
* ``DAY_DATE`` / ``MONTH_YEAR`` are regex fragments of the printed forms (in
  their original spelling) for readers that blank or locate dates in place.
"""

from __future__ import annotations

import re

ROMAN_MONTHS = {
    "i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6,
    "vii": 7, "viii": 8, "ix": 9, "x": 10, "xi": 11, "xii": 12,
}  # fmt: skip
# longest first, so "VIII" is never read as "V"
ROMAN = r"(?i:xii|xi|x|ix|viii|vii|vi|v|iv|iii|ii|i)"
_DASH = "[-–—]"  # hyphen, en dash, em dash

# a printed day + Roman month + year, as printed (for blanking in place)
DAY_DATE = rf"(?<!\d)\d{{1,2}}\.[ \t]*{ROMAN}\.[ \t]*(?:\d{{4}}|\d{{2}})(?!\d)"
# a printed Roman month + four-digit year on their own
MONTH_YEAR = rf"(?<![\w.]){ROMAN}\.[ \t]*\d{{4}}(?!\d)"

_DAY_ROMAN = re.compile(
    rf"(?<!\d)(\d{{1,2}})\.[ \t]*({ROMAN})\.[ \t]*(?=(?:\d{{4}}|\d{{2}})(?!\d)|{_DASH})"
)
_MONTH_ROMAN = re.compile(rf"(?<![\w.])({ROMAN})\.[ \t]*(?=\d{{4}}(?!\d))")
_ANY_ROMAN = re.compile(r"[ivxIVX]\s*\.")


def month_number(numeral: str) -> int | None:
    """1–12 for a Roman numeral month (any case), else None."""
    return ROMAN_MONTHS.get((numeral or "").strip().lower())


def normalise(text: str | None, *, month_only: bool = False) -> str:
    """``text`` with every printed Roman month rewritten to its number (see the
    module docstring). Text without a Roman month comes back unchanged."""
    if not text or not _ANY_ROMAN.search(text):
        return text or ""
    out = _DAY_ROMAN.sub(lambda m: f"{m.group(1)}.{month_number(m.group(2))}.", text)
    if month_only:
        out = _MONTH_ROMAN.sub(lambda m: f"{month_number(m.group(1))}.", out)
    return out
