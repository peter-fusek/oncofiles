"""Table-driven tests for `plural` and `count_phrase` Slovak / English forms (#1381).

Synthetic only: invented reason codes and texts, example.test domains.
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


# ── plural: Slovak forms for 0, 1, 2–4, 5–21, 22–24, 100–105, 1000 ──────────


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, MANY),  # zero takes the last form
        (1, ONE),
    ]
    + [(n, FEW) for n in range(2, 5)]
    + [(n, MANY) for n in list(range(5, 22)) + list(range(22, 25))]
    + [(n, MANY) for n in list(range(100, 106))]
    + [(1000, MANY)],
)
def test_slovak_plural_forms_for_counts(n: int, expected: str):
    assert mail_text.plural("sk", n, SK_FILES) == expected


# ── plural: English forms for 0, 1, 2, 11, 101 ─────────────────────────────


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (0, EN_FILES[1]),  # English: 0 → other
        (1, EN_FILES[0]),  # English: 1 → one
        (2, EN_FILES[1]),  # English: 2 → other
        (11, EN_FILES[1]),  # English: 11 → other
        (101, EN_FILES[1]),  # English: 101 → other
    ],
)
def test_english_plural_forms_for_counts(n: int, expected: str):
    assert mail_text.plural("en", n, EN_FILES) == expected


# ── count_phrase: Slovak and English for key counts ────────────────────────


@pytest.mark.parametrize(
    ("lang", "n", "expected"),
    [
        ("sk", 0, f"0 {MANY}"),
        ("sk", 1, f"1 {ONE}"),
        ("sk", 3, f"3 {FEW}"),
        ("sk", 5, f"5 {MANY}"),
        ("sk", 21, f"21 {MANY}"),
        ("sk", 22, f"22 {MANY}"),
        ("sk", 100, f"100 {MANY}"),
        ("sk", 105, f"105 {MANY}"),
        ("sk", 1000, f"1000 {MANY}"),
        ("en", 0, "0 files"),
        ("en", 1, "1 file"),
        ("en", 2, "2 files"),
        ("en", 11, "11 files"),
        ("en", 101, "101 files"),
    ],
)
def test_count_phrase(lang: str, n: int, expected: str):
    assert mail_text.count_phrase(lang, float(n), mail_text.FILES) == expected


# ── reason_lines: unknown codes become 'other reason' text, never the code ─


def test_reason_lines_unknown_code_uses_other_text():
    skipped = Counter({"code_alpha": 2, "unknown_one": 3, "unknown_two": 4})
    lines = mail_text.reason_lines("sk", skipped, REASONS)

    # Total line is correct
    assert lines[0] == f"{mail_text.SKIPPED['sk']}: {2 + 3 + 4}"

    # Known reason line
    assert lines[1] == "  - dôvod alfa: 2"

    # Unknown codes are summed into one 'other reason' line (never the raw code)
    other_lines = [line for line in lines if mail_text.OTHER_REASON["sk"] in line]
    assert other_lines == [f"  - {mail_text.OTHER_REASON['sk']}: {3 + 4}"]

    # No raw code appears in the output
    body = "\n".join(lines)
    for code in skipped:
        assert code not in body


def test_reason_lines_unknown_code_in_english():
    skipped = Counter({"code_alpha": 1, "unknown_x": 5})
    lines = mail_text.reason_lines("en", skipped, REASONS)

    assert lines[0] == f"{mail_text.SKIPPED['en']}: {1 + 5}"
    assert lines[1] == "  - reason alpha: 1"
    other_lines = [line for line in lines if mail_text.OTHER_REASON["en"] in line]
    assert other_lines == [f"  - {mail_text.OTHER_REASON['en']}: 5"]

    body = "\n".join(lines)
    assert "unknown_x" not in body


def test_reason_lines_only_unknown_codes():
    skipped = Counter({"unknown_a": 1, "unknown_b": 2})
    lines = mail_text.reason_lines("sk", skipped, REASONS)

    assert len(lines) == 2
    assert lines[0] == f"{mail_text.SKIPPED['sk']}: {1 + 2}"
    assert lines[1] == f"  - {mail_text.OTHER_REASON['sk']}: {1 + 2}"
