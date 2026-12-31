"""Roman-numeral months: the table of printed forms (#1470, module of #1168).

Every date is invented and built from its parts.
"""

from __future__ import annotations

import re

import pytest

from oncofiles.curated import roman_month as rm

D = "4"
Y = "2033"
SHORT = Y[-2:]
NUMERALS = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII"]


@pytest.mark.parametrize("number, numeral", list(enumerate(NUMERALS, start=1)))
def test_every_numeral_reads_as_its_month(number, numeral):
    for form in (numeral, numeral.lower(), f" {numeral} "):
        assert rm.month_number(form) == number
    # longest first: VIII is never read as V
    assert rm.normalise(f"{D}.{numeral}.{Y}") == f"{D}.{number}.{Y}"


@pytest.mark.parametrize("numeral", ["xiii", "", None, "IIII"])
def test_anything_else_is_no_month(numeral):
    assert rm.month_number(numeral) is None


@pytest.mark.parametrize(
    "printed, expected",
    [
        (f"{D}. IV. {Y}", f"{D}.4.{Y}"),
        (f"{D}.xi.{Y}", f"{D}.11.{Y}"),
        (f"{D}.XI.{SHORT}", f"{D}.11.{SHORT}"),
        (f"Kontrola {D}.IX.{Y} o týždeň", f"Kontrola {D}.9.{Y} o týždeň"),
    ],
)
def test_a_day_with_a_roman_month(printed, expected):
    assert rm.normalise(printed) == expected
    assert re.search(rm.DAY_DATE, printed)


@pytest.mark.parametrize("dash", ["-", "–", "—"])
def test_both_days_of_a_range(dash):
    last = "9"
    assert rm.normalise(f"{D}.V.{dash}{last}.V.{Y}") == f"{D}.5.{dash}{last}.5.{Y}"


@pytest.mark.parametrize(
    "text",
    [
        "bez dátumu",
        f"{D}.11.{Y}",
        "odsek VI bez bodiek",
        "časť IV. bez dňa",
        f"{D}.XIII.{Y}",
        f"XI.{Y}",  # a month on its own needs month_only
    ],
)
def test_text_without_a_roman_day_date_stays(text):
    assert rm.normalise(text) == text


def test_no_text_is_an_empty_string():
    assert rm.normalise(None) == ""


def test_a_month_on_its_own_needs_a_four_digit_year():
    assert rm.normalise(f"XI.{Y}", month_only=True) == f"11.{Y}"
    assert rm.normalise(f"XI.{SHORT}", month_only=True) == f"XI.{SHORT}"
    assert re.search(rm.MONTH_YEAR, f"XI.{Y}")
    assert not re.search(rm.MONTH_YEAR, f"XI.{SHORT}")


@pytest.mark.parametrize("before", ["a", "."])
def test_a_month_never_starts_inside_a_word_or_after_a_dot(before):
    assert not re.search(rm.MONTH_YEAR, f"{before}XI.{Y}")
