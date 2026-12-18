"""Table-driven tests for `plural` and `count_phrase` Slovak / English forms (#1381).

Synthetic only: invented reason codes and texts.
"""

from __future__ import annotations

from collections import Counter

import pytest

from oncofiles import mail_text

SK_FILES = mail_text.FILES["sk"]
EN_FILES = mail_text.FILES["en"]
ONE, FEW, MANY = SK_FILES

REASONS = {
    "code_alpha": ("dôvod alfa", "reason alpha"),
    "code_beta": ("dôvod beta", "reason beta"),
}


# ── plural: Slovak forms across ranges ────────────────────────────────────


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, MANY),  # zero takes the last (many) form
        (1, ONE),
        (2, FEW),
        (3, FEW),
        (4, FEW),
    ],
)
def test_slovak_plural_zero_one_two_to_four(n, expected):
    assert mail_text.plural("sk", n, SK_FILES) == expected


@pytest.mark.parametrize(
    "n",
    list(range(5, 22)) + list(range(22, 25)),
)
def test_slovak_plural_five_to_twenty_four(n):
    # 5–21 and 22–24 all take the many (last) form
    assert mail_text.plural("sk", n, SK_FILES) == MANY


@pytest.mark.parametrize(
    "n",
    list(range(100, 106)) + [1000],
)
def test_slovak_plural_hundred_to_thousand(n):
    # 100–105 and 1000 all take the many (last) form
    assert mail_text.plural("sk", n, SK_FILES) == MANY


# ── plural: English forms across ranges ───────────────────────────────────


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, EN_FILES[1]),  # English: zero → other
        (1, EN_FILES[0]),  # English: one → first form ("file")
        (2, EN_FILES[1]),  # English: two → other
    ],
)
def test_english_plural_zero_one_two(n, expected):
    assert mail_text.plural("en", n, EN_FILES) == expected


@pytest.mark.parametrize(
    "n",
    [11, 101],
)
def test_english_plural_eleven_hundred_one(n):
    # English: 11 and 101 → other (second form)
    assert mail_text.plural("en", n, EN_FILES) == EN_FILES[1]


# ── count_phrase: Slovak and English ──────────────────────────────────────


@pytest.mark.parametrize(
    ("lang", "n"),
    [
        ("sk", 0),
        ("sk", 1),
        ("sk", 2),
        ("sk", 3),
        ("sk", 4),
        ("sk", 5),
        ("sk", 21),
        ("sk", 22),
        ("sk", 100),
        ("sk", 105),
        ("sk", 1000),
        ("en", 0),
        ("en", 1),
        ("en", 2),
        ("en", 11),
        ("en", 101),
    ],
)
def test_count_phrase_formats_count_and_form(lang, n):
    phrase = mail_text.count_phrase(lang, n, mail_text.FILES)
    # The count must appear as an integer at the start
    assert phrase.startswith(f"{n} ")
    # The form part must be a valid Slovak or English noun form (no dots)
    assert "." not in phrase


# ── reason_lines: unknown code becomes 'other reason' text ───────────────


def test_reason_lines_unknown_code_becomes_other_text():
    skipped = Counter({"code_alpha": 4, "unknown_code_xyz": 3})
    lines = mail_text.reason_lines("en", skipped, REASONS)

    # Total line must sum all counts
    assert lines[0] == f"{mail_text.SKIPPED['en']}: {4 + 3}"

    # The known code must appear as its plain-text label
    assert f"  - reason alpha: {4}" in lines

    # The unknown code must NOT appear anywhere; instead the 'other reason'
    # text (English) must carry its count
    other_lines = [line for line in lines if mail_text.OTHER_REASON["en"] in line]
    assert other_lines == [f"  - {mail_text.OTHER_REASON['en']}: {3}"]

    # The raw code string must never appear in the output
    body = "\n".join(lines)
    assert "unknown_code_xyz" not in body


def test_reason_lines_unknown_code_becomes_other_text_slovak():
    skipped = Counter({"code_beta": 2, "unknown_code_abc": 5})
    lines = mail_text.reason_lines("sk", skipped, REASONS)

    assert lines[0] == f"{mail_text.SKIPPED['sk']}: {2 + 5}"
    assert f"  - dôvod beta: {2}" in lines

    other_lines = [line for line in lines if mail_text.OTHER_REASON["sk"] in line]
    assert other_lines == [f"  - {mail_text.OTHER_REASON['sk']}: {5}"]

    body = "\n".join(lines)
    assert "unknown_code_abc" not in body
