"""#1221: pin the inbound address key so MCP_BEARER_TOKEN can rotate.

Synthetic values only; no network, no DB.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging

import pytest

from oncofiles import inbound_email, inbound_secret_check, secrets_keys

BEARER = "synthetic-bearer-1221"
NEW_BEARER = "synthetic-rotated-bearer-1221"
PID = "00000000-0000-4000-8000-000000001221"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", BEARER)
    monkeypatch.delenv("INBOUND_ADDRESS_SECRET", raising=False)
    monkeypatch.delenv("MCP_CONSENT_SECRET", raising=False)


def _openssl_style_hex(bearer: str) -> str:
    # what infra computes in its shell:
    # printf %s oncofiles.inbound_address.v1 | openssl dgst -sha256 -hmac "$BEARER" -hex
    return hmac.new(bearer.encode(), b"oncofiles.inbound_address.v1", hashlib.sha256).hexdigest()


def test_pinned_key_keeps_every_address_and_hash_across_a_bearer_rotation(monkeypatch):
    tokens = {v: inbound_email.derive_token(PID, v) for v in (1, 2)}
    legacy = inbound_email.derive_token(PID, 1, length=inbound_email.LEGACY_TOKEN_LEN)
    hashes = {v: inbound_email.token_hash(t) for v, t in tokens.items()}

    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:" + _openssl_style_hex(BEARER))
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", NEW_BEARER)

    assert {v: inbound_email.derive_token(PID, v) for v in (1, 2)} == tokens
    assert inbound_email.derive_token(PID, 1, length=inbound_email.LEGACY_TOKEN_LEN) == legacy
    assert {v: inbound_email.token_hash(t) for v, t in tokens.items()} == hashes


def test_without_the_pin_a_rotation_changes_the_address(monkeypatch):
    before = inbound_email.derive_token(PID, 1)
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", NEW_BEARER)
    assert inbound_email.derive_token(PID, 1) != before


def test_pinned_prefix_tolerates_case_and_whitespace(monkeypatch):
    expected = secrets_keys.derived_inbound_address_key()
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex: " + _openssl_style_hex(BEARER).upper())
    assert secrets_keys.inbound_address_key() == expected


@pytest.mark.parametrize("bad", ["hex:", "hex:zz", "hex:abcd", "hex:" + "0" * 66])
def test_malformed_pin_raises_and_never_falls_back(monkeypatch, bad):
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", bad)
    with pytest.raises(secrets_keys.PinnedKeyFormatError) as exc:
        inbound_email.derive_token(PID, 1)
    assert bad[4:] not in str(exc.value) or not bad[4:]
    assert exc.value.__cause__ is None


def test_plain_string_override_keeps_its_meaning(monkeypatch):
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "synthetic-plain-override")
    assert secrets_keys.inbound_address_key() == b"synthetic-plain-override"


def test_fingerprint_is_short_stable_and_not_the_key():
    key = secrets_keys.derived_inbound_address_key()
    fp = secrets_keys.key_fingerprint(key)
    assert len(fp) == secrets_keys.FINGERPRINT_CHARS
    assert fp == secrets_keys.key_fingerprint(key)
    assert fp not in key.hex()
    assert fp != secrets_keys.key_fingerprint(b"x" * 32)


def test_check_report_before_and_after_pinning(monkeypatch):
    before = inbound_secret_check.report()
    assert before["inbound_address_secret_set"] is False
    assert before["matches_derived"] is True
    fp = before["effective_fingerprint"]
    assert fp == before["derived_fingerprint"]

    value = "hex:" + _openssl_style_hex(BEARER)
    cand = inbound_secret_check.report(candidate=value)
    assert cand["candidate_valid"] and cand["candidate_pinned"]
    assert cand["candidate_matches_derived"] is True
    assert cand["candidate_fingerprint"] == fp

    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", value)
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", NEW_BEARER)
    after = inbound_secret_check.report()
    assert after["inbound_address_secret_set"] and after["inbound_address_secret_pinned"]
    assert after["effective_fingerprint"] == fp  # addresses unchanged
    assert after["matches_derived"] is False  # the bearer moved on


def test_check_reports_wrong_and_malformed_candidates(monkeypatch):
    wrong = inbound_secret_check.report(candidate="hex:" + _openssl_style_hex(NEW_BEARER))
    assert wrong["candidate_valid"] and not wrong["candidate_matches_derived"]
    bad = inbound_secret_check.report(candidate="hex:nothex")
    assert bad["candidate_valid"] is False and bad["candidate_fingerprint"] is None
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:nothex")
    rep = inbound_secret_check.report()
    assert rep["effective_valid"] is False and rep["effective_fingerprint"] is None


def test_cli_prints_no_secret_material(monkeypatch, capsys):
    value = "hex:" + _openssl_style_hex(BEARER)
    monkeypatch.setattr("sys.stdin", io.StringIO(value + "\n"))
    assert inbound_secret_check.main(["--candidate-stdin"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["candidate_matches_derived"] is True
    for secret in (BEARER, value[4:], secrets_keys.derived_inbound_address_key().hex()):
        assert secret not in out


def test_consent_secret_flag(monkeypatch):
    assert secrets_keys.mcp_consent_override_set() is False
    monkeypatch.setenv("MCP_CONSENT_SECRET", "synthetic-consent-1221")
    assert secrets_keys.mcp_consent_override_set() is True
    assert secrets_keys.mcp_consent_key() == b"synthetic-consent-1221"


def test_startup_warning_names_only(monkeypatch, caplog):
    from oncofiles import server

    caplog.set_level(logging.WARNING, logger=server.logger.name)
    server._warn_bearer_bound_secrets()
    text = caplog.text
    assert "INBOUND_ADDRESS_SECRET unset" in text and "MCP_CONSENT_SECRET unset" in text
    assert BEARER not in text
    caplog.clear()
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:" + _openssl_style_hex(BEARER))
    monkeypatch.setenv("MCP_CONSENT_SECRET", "synthetic-consent-1221")
    server._warn_bearer_bound_secrets()
    assert "unset" not in caplog.text and "malformed" not in caplog.text
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:bad")
    server._warn_bearer_bound_secrets()
    assert "malformed" in caplog.text and "bad" not in caplog.text.replace("malformed", "")


def test_readiness_secrets_block_is_operator_only_booleans():
    import inspect

    from oncofiles import server

    src = inspect.getsource(server.readiness)
    operator_gate = src.index("_readiness_caller_is_operator(request)")
    block = src.index('result["secrets"]')
    assert block > operator_gate
    health_src = inspect.getsource(server.health)
    assert "secrets_keys" not in health_src and '"secrets"' not in health_src
