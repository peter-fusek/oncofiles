"""Edge cases for roman_month.normalise and month_number (#1168).

Covers: month_number() for every numeral I–XII (upper + lower), invalid numerals,
normalise() spacing variants, range dashes, two-digit years, glued numerals,
month_only toggles, None/empty input, and unchanged-text paths. Synthetic data
only (invented values and labels, dates 2031+)."""

from __future__ import annotations

import pytest

from oncofiles.curated import roman_month

# ── month_number(): every valid numeral, upper and lower case ──────────────


@pytest.mark.parametrize(
    ("numeral", "expected"),
    [
        ("I", 1),
        ("ii", 2),
        ("III", 3),
        ("iv", 4),
        ("V", 5),
        ("vi", 6),
        ("VII", 7),
        ("viii", 8),
        ("IX", 9),
        ("x", 10),
        ("XI", 11),
        ("xii", 12),
    ],
)
def test_month_number_valid_numerals_upper_lower(numeral, expected):
    assert roman_month.month_number(numeral) == expected


# ── month_number(): invalid / edge inputs return None ─────────────────────

INVALID_CASES = [
    "XIII",  # no month XIII
    "IIII",  # no month IIII (non-canonical)
    "VV",  # no month VV
    "",  # empty string
]


@pytest.mark.parametrize("numeral", INVALID_CASES)
def test_month_number_invalid_returns_none(numeral):
    assert roman_month.month_number(numeral) is None


def test_month_number_none_input_returns_none():
    assert roman_month.month_number(None) is None


# ── normalise(): spacing after dots (no spaces, one space, tabs) ──────────


@pytest.mark.parametrize(
    ("input_text", "expected"),
    [
        # no spaces after dots (compact)
        ("Odber 21.XI.2031", "Odber 21.11.2031"),
        # one space after dots
        ("Odber 21. XI. 2031", "Odber 21.11.2031"),
        # multiple spaces after dots
        ("Odber 21.  XI.   2031", "Odber 21.11.2031"),
        # tabs after dots
        ("Odber 21.\tXI.\t2031", "Odber 21.11.2031"),
    ],
)
def test_normalise_spacing_variants(input_text, expected):
    assert roman_month.normalise(input_text) == expected


def test_normalise_space_between_numeral_and_dot_unchanged():
    """Current regex allows [ \t]* before the Roman numeral but NOT between
    the Roman numeral and its following dot.  'XI .2031' (space before dot)
    is NOT rewritten."""
    text = "Odber 21. \t XI .\t 2031"
    assert roman_month.normalise(text) == text


# ── normalise(): range dashes (hyphen, en dash, em dash) ─────────────────

RANGE_DASHES = ["-", "–", "—"]  # hyphen, en dash, em dash


@pytest.mark.parametrize("dash", RANGE_DASHES)
def test_normalise_range_dash_after_day_month(dash):
    text = f"3.V.{dash}9.V.2031"
    result = roman_month.normalise(text)
    # The range dash is preserved; Roman months are rewritten to numbers
    assert result == f"3.5.{dash}9.5.2031", f"Failed with dash={repr(dash)}"


# ── normalise(): two-digit years ─────────────────────────────────────────

TWO_DIGIT_CASES = [
    ("12.vii.33", "12.7.33"),
    ("5.III.99", "5.3.99"),
]


@pytest.mark.parametrize(("input_text", "expected"), TWO_DIGIT_CASES)
def test_normalise_two_digit_years(input_text, expected):
    assert roman_month.normalise(input_text) == expected


# ── normalise(): Roman numeral glued inside a word (must not rewrite) ────

GLUED_CASES = [
    "Testovacia ambulancia II.",  # Roman numeral at end of sentence, no day/year
    "bod 2. I. kategória",  # enumeration, no year after it
    "Kontrola XIIV.2031",  # glued inside a word (no space before)
    "Zpráva o VIII-ročním jubileu",  # Roman numeral inside a word
    "IV. stupně",  # no day before, no year after
]


@pytest.mark.parametrize("text", GLUED_CASES)
def test_normalise_glued_numerals_unchanged(text):
    assert roman_month.normalise(text) == text


# ── normalise(): month_only=False vs True for a month on its own ─────────

MONTH_ONLY_CASES = [
    ("od XI.2031", "od XI.2031"),  # month_only=False: unchanged
    ("od XI.2031", "od 11.2031"),  # month_only=True: rewritten
    ("XI.31", "XI.31"),  # month_only=True: two-digit year, unchanged
    ("21.XI.2031", "21.11.2031"),  # full date: month_only=False rewrites
    ("21.XI.2031", "21.11.2031"),  # full date: month_only=True also rewrites (day+month first)
]


@pytest.mark.parametrize(
    ("input_text", "expected_false", "expected_true"),
    [
        ("od XI.2031", "od XI.2031", "od 11.2031"),
        ("XI.31", "XI.31", "XI.31"),  # two-digit year, month_only=True still unchanged
        ("21.XI.2031", "21.11.2031", "21.11.2031"),  # full date rewrites either way
    ],
)
def test_normalise_month_only_toggle(input_text, expected_false, expected_true):
    assert roman_month.normalise(input_text) == expected_false
    assert roman_month.normalise(input_text, month_only=True) == expected_true


# ── normalise(): None and empty input ────────────────────────────────────


def test_normalise_none_input():
    assert roman_month.normalise(None) == ""


def test_normalise_empty_string():
    assert roman_month.normalise("") == ""


# ── normalise(): text without any Roman month (byte-for-byte unchanged) ──

UNCHANGED_CASES = [
    "Kontrola 21.11.2031",  # already numeric month
    "Žiadny dátum v texte",  # no date at all
    "Hodnota CRP 15 mg/l",  # lab values, no date
    "Bod III. je dôležitý",  # Roman numeral not in date context
]


@pytest.mark.parametrize("text", UNCHANGED_CASES)
def test_normalise_no_roman_month_unchanged(text):
    assert roman_month.normalise(text) == text
