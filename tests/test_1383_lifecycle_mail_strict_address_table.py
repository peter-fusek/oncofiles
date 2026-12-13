"""#1383 lifecycle_mail strict_address rejection table.

Locks: synthetic only (example.test addresses, invented names, dates in 2031+).
No network: SMTP is ``tests/fake_smtp.py``. No patient data in mails (counts
and the recipient's own addresses only).

Tests:
- ``strict_address`` table-driven valid and rejected cases (one per shape /
  forbidden character).
"""

from __future__ import annotations

import pytest

from oncofiles import lifecycle_mail

# ── valid addresses: one per shape


@pytest.mark.parametrize(
    "value",
    (
        "caregiver@example.test",  # plain dotted domain
        "a.b.c@mail.example.test",  # subdomain
        "user+tag@sub.domain.example.test",  # plus-tagged + subdomain
        "x_y-z123@example.test",  # digits in local part
    ),
)
def test_strict_address_accepts_valid_shapes(value):
    """One valid address per recognised shape passes."""
    assert lifecycle_mail.strict_address(value) == value


# ── rejected addresses: one per forbidden character ──────────────────────────


@pytest.mark.parametrize(
    "value",
    (
        "local<attacker@example.test>",  # <
        "local>example.test",  # >
        "lo%cal@example.test",  # %
        "lo!cal@example.test",  # !
        "lo,cal@example.test",  # ,
        "lo;cal@example.test",  # ;
        'lo"cal@example.test',  # "
        "lo'cal@example.test",  # '
        "(local)@example.test",  # ( and )
        "local@example[.test]",  # [ and ]
        r"local\@example.test",  # backslash
        "local:@example.test",  # :
    ),
)
def test_strict_address_rejects_forbidden_chars(value):
    """Characters in _ADDR_FORBIDDEN are rejected."""
    assert lifecycle_mail.strict_address(value) is None


# ── rejected: whitespace and control characters ──────────────────────────────


@pytest.mark.parametrize(
    "value",
    (
        "local\t@example.com",  # tab
        "local\n@example.com",  # newline
        "local\r@example.com",  # carriage return
        "local @example.com",  # space
        "local\x00@example.com",  # null byte
    ),
)
def test_strict_address_rejects_whitespace(value):
    """Whitespace and control characters are rejected."""
    assert lifecycle_mail.strict_address(value) is None


# ── rejected: structural problems ───────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    (
        "a@b@c@example.test",  # two @
        "nodomain",  # no @ at all
        "@example.test",  # empty local part
        "local@nodot",  # undotted domain (no TLD)
    ),
)
def test_strict_address_rejects_structural_problems(value):
    """Structurally invalid addresses are rejected."""
    assert lifecycle_mail.strict_address(value) is None


# ── rejected: display-name form ─────────────────────────────────────────────


def test_strict_address_rejects_display_name_form():
    """Display-name form ``Name <a@b.test>`` is rejected (parseaddr strips
    the name, so the raw string does not match parseaddr's output)."""
    addr = "Caregiver Name <caregiver@example.test>"
    assert lifecycle_mail.strict_address(addr) is None
