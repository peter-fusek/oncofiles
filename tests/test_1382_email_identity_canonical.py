"""Table-driven edge cases for `canonical_email` (#1382).

Gmail dots removed, ``+tag`` dropped, case folded,
googlemail.com = gmail.com, dot-only or plus-only local part,
surrounding whitespace, non-Gmail passthrough, double/missing ``@``.
"""

from __future__ import annotations

import pytest

from oncofiles.email_identity import canonical_email

# ---------------------------------------------------------------------------
# Gmail: dots removed, +tag dropped, case folded, googlemail.com aliasing
# ---------------------------------------------------------------------------

_GMAIL_CASES: list[tuple[str, str]] = [
    # Basic dot removal
    ("jana.example@gmail.com", "janaexample@gmail.com"),
    # Plus-tag stripping (everything after + removed)
    ("jana.example+shopping@gmail.com", "janaexample@gmail.com"),
    # Case folding (mixed case → lower)
    ("Jana.Example+Tag@Gmail.Com", "janaexample@gmail.com"),
    # googlemail.com → gmail.com (no dots/tags)
    ("janatest@googlemail.com", "janatest@gmail.com"),
    # googlemail.com + dots + tags all at once
    ("Jana.Test+Work@GoogleMail.Com", "janatest@gmail.com"),
    # Multiple dots in local part
    ("a.b.c.d.e@gmail.com", "abcde@gmail.com"),
    # Multiple +tags (only first + matters; split("+", 1) keeps rest of local
    # before the first +, so "a+b+c" → "a")
    ("a+b+c@gmail.com", "a@gmail.com"),
]


@pytest.mark.parametrize("input,expected", _GMAIL_CASES)
def test_gmail_dots_tags_case_googlemail(input: str, expected: str):
    assert canonical_email(input) == expected


# ---------------------------------------------------------------------------
# Surrounding whitespace (stripped before processing)
# ---------------------------------------------------------------------------

_WHITESPACE_CASES: list[tuple[str, str]] = [
    ("  jana@example.test  ", "jana@example.test"),
    # Tab-padded Gmail: strip → ".jana+tag@gmail.com" → local=".jana" (split
    # by +) → "jana" (dot removed)
    ("\t.jana+tag@gmail.com\t", "jana@gmail.com"),
    ("  ", ""),  # whitespace-only → empty string after strip
]


@pytest.mark.parametrize("input,expected", _WHITESPACE_CASES)
def test_surrounding_whitespace(input: str, expected: str):
    assert canonical_email(input) == expected


# ---------------------------------------------------------------------------
# Non-Gmail: only lowercased, dots and +tags kept as-is
# ---------------------------------------------------------------------------

_NON_GMAIL_CASES: list[tuple[str, str]] = [
    ("User.Name@Example.Test", "user.name@example.test"),
    ("user+tag@outlook.example.com", "user+tag@outlook.example.com"),
    ("A.B+C@Example.Test", "a.b+c@example.test"),
]


@pytest.mark.parametrize("input,expected", _NON_GMAIL_CASES)
def test_non_gmail_only_lowercased(input: str, expected: str):
    assert canonical_email(input) == expected


# ---------------------------------------------------------------------------
# Dot-only or plus-only local part (Gmail → empty after stripping)
# ---------------------------------------------------------------------------


def test_dot_only_local_part_gmail():
    """Local part is a single dot: '.@gmail.com' → '' (empty after strip)."""
    assert canonical_email(".@gmail.com") == ""


def test_plus_only_local_part_gmail():
    """Local part is a single plus: '+tag@gmail.com' → '' (empty after strip)."""
    assert canonical_email("+tag@gmail.com") == ""


# ---------------------------------------------------------------------------
# Two @ (double-at) or no @: document what happens
# ---------------------------------------------------------------------------


def test_double_at_returns_passthrough():
    """Two @ signs: rpartition picks the last one; treated as non-Gmail."""
    result = canonical_email("a@b@c@gmail.com")
    assert result == "a@b@c@gmail.com"


def test_no_at_returns_empty():
    """No @ sign: rpartition yields at='' → returns '' (empty string)."""
    assert canonical_email("not-an-address") == ""


# ---------------------------------------------------------------------------
# None / empty string inputs
# ---------------------------------------------------------------------------


def test_none_input_returns_empty():
    assert canonical_email(None) == ""


def test_empty_string_input_returns_empty():
    assert canonical_email("") == ""
