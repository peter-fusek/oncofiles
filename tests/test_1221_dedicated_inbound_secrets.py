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
    for env in (
        "INBOUND_ADDRESS_SECRET",
        "MCP_CONSENT_SECRET",
        "AUDIT_EMAIL_HASH_SECRET",
        "DASHBOARD_SESSION_SECRET",
        "OAUTH_STATE_SECRET",
    ):
        monkeypatch.delenv(env, raising=False)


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

    caplog.set_level(logging.INFO, logger=server.logger.name)
    server._warn_bearer_bound_secrets()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    # one WARNING per STORED key, none for the short-lived ones
    assert len(warnings) == 2
    assert any(m.startswith("INBOUND_ADDRESS_SECRET unset") for m in warnings)
    assert any(m.startswith("AUDIT_EMAIL_HASH_SECRET unset") for m in warnings)
    infos = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.INFO)
    for env in ("DASHBOARD_SESSION_SECRET", "OAUTH_STATE_SECRET", "MCP_CONSENT_SECRET"):
        assert env in infos
    assert BEARER not in caplog.text
    caplog.clear()
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:" + _openssl_style_hex(BEARER))
    monkeypatch.setenv("AUDIT_EMAIL_HASH_SECRET", "synthetic-audit-1221")
    monkeypatch.setenv("MCP_CONSENT_SECRET", "synthetic-consent-1221")
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "synthetic-session-1221")
    monkeypatch.setenv("OAUTH_STATE_SECRET", "synthetic-state-1221")
    server._warn_bearer_bound_secrets()
    assert "unset" not in caplog.text and "malformed" not in caplog.text
    for value in ("synthetic-audit-1221", "synthetic-session-1221"):
        assert value not in caplog.text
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


# --- every bearer-derived key (#1221 follow-up) -------------------------------

EMAIL = "caregiver.synthetic@example.test"
ALL_ENVS = {
    "inbound_address": "INBOUND_ADDRESS_SECRET",
    "audit_email_hash": "AUDIT_EMAIL_HASH_SECRET",
    "dashboard_session": "DASHBOARD_SESSION_SECRET",
    "oauth_state": "OAUTH_STATE_SECRET",
    "mcp_consent": "MCP_CONSENT_SECRET",
}


def _stored_hashes() -> dict:
    from oncofiles import account_prefs, google_link

    return {
        "caller": secrets_keys.caller_email_hash(EMAIL),
        "account_pref": account_prefs.account_hash(EMAIL),
        "google_account": google_link.email_hash(EMAIL),
        "inbound_hash": inbound_email.token_hash(inbound_email.derive_token(PID, 1)),
    }


def test_registry_covers_every_bearer_derived_key():
    import inspect
    import re

    assert {k.name: k.env for k in secrets_keys.BEARER_DERIVED_KEYS} == ALL_ENVS
    stored = {k.name for k in secrets_keys.BEARER_DERIVED_KEYS if k.stored}
    assert stored == {"inbound_address", "audit_email_hash"}
    # every purpose passed to _derive in the module is in the registry
    src = inspect.getsource(secrets_keys)
    used = set(re.findall(r"_derive\((_[A-Z_]+_PURPOSE)", src))
    assert {getattr(secrets_keys, n) for n in used} <= {
        k.purpose for k in secrets_keys.BEARER_DERIVED_KEYS
    }


def test_registry_effective_equals_each_keys_own_function(monkeypatch):
    funcs = {
        "inbound_address": secrets_keys.inbound_address_key,
        "audit_email_hash": secrets_keys.audit_email_hash_key,
        "dashboard_session": secrets_keys.dashboard_session_key,
        "oauth_state": secrets_keys.oauth_state_key,
        "mcp_consent": secrets_keys.mcp_consent_key,
    }
    for spec in secrets_keys.BEARER_DERIVED_KEYS:
        assert spec.effective() == funcs[spec.name]() == spec.derived()
    for env in ALL_ENVS.values():
        monkeypatch.setenv(env, f"synthetic-{env.lower()}")
    for spec in secrets_keys.BEARER_DERIVED_KEYS:
        assert spec.effective() == funcs[spec.name]() != spec.derived()


def test_stored_hashes_survive_a_rotation_with_the_envs_set(monkeypatch):
    # infra sets the envs to the keys currently in use, then rotates
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:" + _openssl_style_hex(BEARER))
    monkeypatch.setenv("AUDIT_EMAIL_HASH_SECRET", "synthetic-audit-1221")
    before = _stored_hashes()
    assert all(before.values())
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", NEW_BEARER)
    assert _stored_hashes() == before


def test_stored_hashes_change_on_a_rotation_without_the_envs(monkeypatch):
    before = _stored_hashes()
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", NEW_BEARER)
    after = _stored_hashes()
    assert all(before[k] != after[k] for k in before)


def test_readiness_flags_are_booleans_per_key(monkeypatch):
    flags = secrets_keys.bearer_derived_flags()
    assert all(isinstance(v, bool) for v in flags.values())
    for name in ALL_ENVS:
        assert flags[f"{name}_secret_set"] is False
    assert flags["bearer_rotation_ready"] is False
    for env in ALL_ENVS.values():
        monkeypatch.setenv(env, "synthetic-value")
    flags = secrets_keys.bearer_derived_flags()
    assert flags["bearer_rotation_ready"] is True
    assert flags["inbound_address_secret_pinned"] is False


def test_check_reports_every_key_and_rotation_readiness(monkeypatch):
    rep = inbound_secret_check.report()
    assert set(rep["keys"]) == set(ALL_ENVS)
    for name, k in rep["keys"].items():
        assert k["env"] == ALL_ENVS[name]
        assert k["set"] is False and k["matches_derived"] is True
        assert len(k["effective_fingerprint"]) == secrets_keys.FINGERPRINT_CHARS
    assert rep["keys"]["audit_email_hash"]["pinned"] is None  # takes no hex: pin
    assert rep["bearer_rotation_ready"] is False
    audit_fp = rep["keys"]["audit_email_hash"]["effective_fingerprint"]

    for env in ALL_ENVS.values():
        monkeypatch.setenv(env, "synthetic-value")
    monkeypatch.setenv("INBOUND_ADDRESS_SECRET", "hex:" + _openssl_style_hex(BEARER))
    rep = inbound_secret_check.report()
    assert rep["bearer_rotation_ready"] is True
    assert rep["keys"]["inbound_address"]["pinned"] is True
    assert rep["keys"]["audit_email_hash"]["effective_fingerprint"] != audit_fp


def test_candidate_for_a_non_pinnable_key_uses_its_plain_rule():
    audit = secrets_keys.BEARER_DERIVED_BY_NAME["audit_email_hash"]
    rep = inbound_secret_check.report(candidate="synthetic-audit-1221", key="audit_email_hash")
    assert rep["candidate_key"] == "audit_email_hash"
    assert rep["candidate_valid"] and rep["candidate_pinned"] is False
    assert rep["candidate_fingerprint"] == secrets_keys.key_fingerprint(b"synthetic-audit-1221")
    assert rep["candidate_matches_derived"] is False
    # a hex: value is NOT decoded for the audit key (its env takes no pin)
    value = "hex:" + audit.derived().hex()
    rep = inbound_secret_check.report(candidate=value, key="audit_email_hash")
    assert rep["candidate_valid"] and rep["candidate_matches_derived"] is False


def test_secret_check_cli_prints_no_key_material(monkeypatch, capsys):
    from oncofiles import secret_check

    for env in ALL_ENVS.values():
        monkeypatch.setenv(env, f"synthetic-{env.lower()}")
    monkeypatch.setattr("sys.stdin", io.StringIO("synthetic-candidate-value\n"))
    assert secret_check.main(["--candidate-stdin", "--key", "dashboard_session"]) == 0
    out = capsys.readouterr().out
    json.loads(out)
    leaks = [BEARER, "synthetic-candidate-value"] + [
        f"synthetic-{e.lower()}" for e in ALL_ENVS.values()
    ]
    leaks += [s.effective().hex() for s in secrets_keys.BEARER_DERIVED_KEYS]
    leaks += [s.derived().hex() for s in secrets_keys.BEARER_DERIVED_KEYS]
    for secret in leaks:
        assert secret not in out
