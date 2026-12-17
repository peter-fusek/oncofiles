"""Table-driven tests for pure helpers in verifier_exercise."""

from __future__ import annotations

import pytest

from oncofiles.curated.verifier_exercise import (
    clean_quote,
    hms,
    parse_offset,
    split_pieces,
)

# ── parse_offset ───────────────────────────────────────────────────────────

_PARSE_OFFSET_CASES = [
    # (input, expected_seconds)
    ("00:01:15", 75),
    ("01:15", 75),
    ("[00:01:15]", 75),
    ("[01:15]", 75),
    ("1:02:03", 3723),
    # invalid inputs → None
    ("00:61:00", None),  # seconds ≥ 60
    ("00:00:60", None),  # seconds ≥ 60
    ("", None),  # empty string
    ("abc", None),  # no match
    (None, None),  # non-str → None
    (75, None),  # int → None
    ("1:2:3:4", None),  # too many parts
]


@pytest.mark.parametrize("value, expected", _PARSE_OFFSET_CASES)
def test_parse_offset(value: object, expected: int | None) -> None:
    assert parse_offset(value) == expected


# ── hms ────────────────────────────────────────────────────────────────────

_HMS_CASES = [
    (0, "00:00:00"),
    (59, "00:00:59"),
    (60, "00:01:00"),
    (3599, "00:59:59"),
    (3600, "01:00:00"),
    (36000, "10:00:00"),
]


@pytest.mark.parametrize("seconds, expected", _HMS_CASES)
def test_hms(seconds: int, expected: str) -> None:
    assert hms(seconds) == expected


_ROUND_TRIP_SECONDS = [0, 75, 3663, 12345]


@pytest.mark.parametrize("seconds", _ROUND_TRIP_SECONDS)
def test_parse_offset_hms_roundtrip(seconds: int) -> None:
    assert parse_offset(hms(seconds)) == seconds


# ── split_pieces ───────────────────────────────────────────────────────────

_SPLIT_PIECES_CASES = [
    (None, []),
    ("", []),
    ("hello ... world", ["hello", "world"]),
    ("hello … world", ["hello", "world"]),  # Unicode ellipsis
    ("... leading", ["leading"]),  # leading ... → no empty piece
    ("trailing ...", ["trailing"]),  # trailing ... → no empty piece
    ("a ... b ... c", ["a", "b", "c"]),  # multiple separators
    ("single passage", ["single passage"]),  # no separator → one piece
    ("  spaced   ...  out  ", ["spaced", "out"]),  # whitespace collapsed
]


@pytest.mark.parametrize("evidence, expected", _SPLIT_PIECES_CASES)
def test_split_pieces(evidence: str | None, expected: list[str]) -> None:
    assert split_pieces(evidence) == expected


# ── clean_quote ────────────────────────────────────────────────────────────

_CLEAN_QUOTE_CASES = [
    # (input, expected)
    ("[00:01:15] Speaker 2: hello world", "hello world"),
    ("[00:01] Speaker 2: hello world", "hello world"),
    ("[01:15] Speaker 2: hello world", "hello world"),
    ("[00:01:15] Jana: hello world", "hello world"),
    ("[00:01:15] Dr. Smith: hello", "hello"),
    # NOTE: mm:ss alone (no hh:mm:ss) does not match the second alternative;
    # "Jana" is a label word but requires full time in that branch.
    ("01:15 Jana hello world", "01:15 Jana hello world"),
    # NOTE: only "Speaker 2:" is removed (alternative 5), the time remains.
    ("Speaker 2:01:15 hello", "01:15 hello"),
    ("hello world", "hello world"),  # no marker → unchanged (ws)
    (None, ""),  # non-str → ""
    (42, ""),  # int → ""
]


@pytest.mark.parametrize("text, expected", _CLEAN_QUOTE_CASES)
def test_clean_quote(text: object, expected: str) -> None:
    assert clean_quote(text) == expected
