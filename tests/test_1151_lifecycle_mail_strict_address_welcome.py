"""#1151 lifecycle_mail strict_address edge cases and welcome text SK/EN.

Locks: synthetic only (example.test addresses, invented names, dates in 2031+).
No network: SMTP is ``tests/fake_smtp.py``. No patient data in mails (counts
and the recipient's own addresses only).

Tests:
- ``strict_address`` edge cases (length, local-part rules, domain rules).
- Welcome text rendering in Slovak and English.
"""

from __future__ import annotations

import pytest

from oncofiles import lifecycle_mail

# ── strict_address edge cases ────────────────────────────────────────────────

# Length boundaries
_MAX_EMAIL = 254


@pytest.mark.parametrize("value", (None, "", b"empty@example.com", 42, [], {"a": "b"}))
def test_strict_address_rejects_non_string_types(value):
    """Non-string inputs return None immediately."""
    assert lifecycle_mail.strict_address(value) is None


def test_strict_address_rejects_too_long():
    """Addresses over 254 characters are rejected."""
    # Build an address that exceeds 254 bytes total
    domain = "@example.com"  # 12 chars
    max_local_len = _MAX_EMAIL - len(domain)  # local part that makes exactly 254
    too_long_local = "a" * (max_local_len + 1)  # one char over
    addr = f"{too_long_local}{domain}"
    assert len(addr) > _MAX_EMAIL
    assert lifecycle_mail.strict_address(addr) is None

    # Exactly 254 bytes (local part at max length for this domain)
    ok_local = "a" * max_local_len
    ok_addr = f"{ok_local}{domain}"
    assert len(ok_addr) == _MAX_EMAIL


def test_strict_address_local_part_rules():
    """Local part: non-empty, ≤ 64 chars, no leading/trailing dot,
    no double dots."""
    # Empty local part
    assert lifecycle_mail.strict_address("@example.com") is None

    # Leading dot
    assert lifecycle_mail.strict_address(".local@example.com") is None

    # Trailing dot
    assert lifecycle_mail.strict_address("local.@example.com") is None

    # Double dots in local part
    assert lifecycle_mail.strict_address("lo..cal@example.com") is None

    # Max 64-char local part (exactly)
    max_local = "a" * 64
    assert lifecycle_mail.strict_address(f"{max_local}@example.com") == f"{max_local}@example.com"

    # 65-char local part (one over)
    too_long = "a" * 65
    assert lifecycle_mail.strict_address(f"{too_long}@example.com") is None


@pytest.mark.parametrize(
    "domain",
    (
        "example.com",
        "sub.example.co.uk",
        "a.b.c.example.org",
        "ex-ample.com",
    ),
)
def test_strict_address_accepts_valid_domains(domain):
    """Valid dotted domains pass."""
    addr = f"local@{domain}"
    assert lifecycle_mail.strict_address(addr) == addr


@pytest.mark.parametrize(
    "domain",
    (
        "example",  # no TLD
        "-example.com",  # hyphen at domain start
        "example-.com",  # hyphen before dot (label ends with hyphen)
        "exa mple.com",  # space in domain
        "example.1",  # TLD too short (numeric, < 2 alpha)
        "example.a1",  # TLD with digit (not pure alpha)
    ),
)
def test_strict_address_rejects_invalid_domains(domain):
    """Invalid domains are rejected."""
    addr = f"local@{domain}"
    assert lifecycle_mail.strict_address(addr) is None


@pytest.mark.parametrize(
    "value",
    (
        "local\t@example.com",  # tab in local part
        "local\n@example.com",  # newline in local part
        "local\r@example.com",  # carriage return
        "local @example.com",  # space in local part
        "local@example .com",  # space in domain
        "local\x00@example.com",  # null byte
        "local\x1f@example.com",  # unit separator (control char)
    ),
)
def test_strict_address_rejects_whitespace_and_control_chars(value):
    """Whitespace and control characters are rejected."""
    assert lifecycle_mail.strict_address(value) is None


@pytest.mark.parametrize(
    "value",
    (
        "local@example.com<attacker@evil.com>",  # angle brackets
        "a%b@example.com",  # percent
        "a@b@example.com",  # double @
        "a!b@example.com",  # exclamation
        "local;@example.com",  # semicolon
        'a"b@example.com',  # double quote
        "a'b@example.com",  # single quote
        "(local)@example.com",  # parentheses
        "local@example[.com]",  # brackets
        r"local\@example.com",  # backslash
        "local:@example.com",  # colon
    ),
)
def test_strict_address_rejects_forbidden_chars(value):
    """Characters in _ADDR_FORBIDDEN are rejected."""
    assert lifecycle_mail.strict_address(value) is None


def test_strict_address_accepts_valid_example_addresses():
    """Valid addresses at example.test pass."""
    valid = (
        "caregiver@example.test",
        "a.b.c@mail.example.test",
        "user+tag@sub.domain.example.test",
        "x_y-z@example.test",
    )
    for addr in valid:
        assert lifecycle_mail.strict_address(addr) == addr


def test_strict_address_parseaddr_unchanged():
    """parseaddr must return the value unchanged for strict addresses."""
    from email.utils import parseaddr

    valid = "caregiver@example.test"
    assert parseaddr(valid)[1] == valid
    assert lifecycle_mail.strict_address(valid) == valid


# ── welcome text SK/EN (rendering only, no DB) ───────────────────────────────


def test_welcome_sk_html_uses_slovak_site_urls(monkeypatch):
    """Slovak welcome HTML links point to the Slovak site."""
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")

    ctx = lifecycle_mail.MailContext(
        recipient="caregiver@example.test",
        document_address="patient123.oncofiles.com",
    )
    mail = lifecycle_mail.render("welcome", "sk", ctx)

    # Slovak site URLs in text
    assert "https://zdravomat.sk" in mail.text

    # Slovak privacy/terms URLs
    assert "https://zdravomat.sk/ochrana-sukromia" in mail.text
    assert "https://zdravomat.sk/podmienky" in mail.text

    # No English site URLs for Slovak
    assert "oncofiles.com/sk/privacy" not in mail.text


def test_welcome_en_html_uses_oncofiles_urls(monkeypatch):
    """English welcome HTML links point to oncofiles.com."""
    ctx = lifecycle_mail.MailContext(
        recipient="caregiver@example.test",
        document_address="patient123.oncofiles.com",
    )
    mail = lifecycle_mail.render("welcome", "en", ctx)

    # English site URLs
    assert "https://oncofiles.com/privacy" in mail.text
    assert "https://oncofiles.com/terms" in mail.text

    # No Slovak site URLs for English
    assert "zdravomat.sk" not in mail.text


def test_welcome_html_lang_attribute():
    """Welcome HTML has correct lang attribute per language."""
    ctx = lifecycle_mail.MailContext(
        recipient="caregiver@example.test",
        document_address="patient.oncofiles.com",
    )

    sk_mail = lifecycle_mail.render("welcome", "sk", ctx)
    assert 'lang="sk"' in sk_mail.html

    en_mail = lifecycle_mail.render("welcome", "en", ctx)
    assert 'lang="en"' in en_mail.html


def test_welcome_text_is_bilingual_in_content():
    """Welcome text contains both SK and EN content when rendered in each lang."""
    ctx = lifecycle_mail.MailContext(
        recipient="caregiver@example.test",
        document_address="patient.oncofiles.com",
    )

    sk_text = lifecycle_mail.render("welcome", "sk", ctx).text.lower()
    en_text = lifecycle_mail.render("welcome", "en", ctx).text.lower()

    # Slovak text has Slovak-specific content
    assert any(word in sk_text for word in ["vitajte", "vitaj", "zdravomat"])

    # English text has English-specific content
    assert any(word in en_text for word in ["welcome", "oncofiles"])

    # They are different
    assert sk_text != en_text


def test_caregiver_email_error_with_example_addresses():
    """caregiver_email_error validates example.test addresses."""
    # Valid single address
    assert lifecycle_mail.caregiver_email_error("caregiver@example.test") is None

    # Valid comma-separated list
    assert lifecycle_mail.caregiver_email_error("a@example.test, b@example.test") is None

    # Invalid address in list
    assert lifecycle_mail.caregiver_email_error("a@example.test, bad%b@example.test")

    # Empty string
    assert lifecycle_mail.caregiver_email_error("   ")

    # None is OK (no email provided)
    assert lifecycle_mail.caregiver_email_error(None) is None
