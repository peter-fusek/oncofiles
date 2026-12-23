"""#1618: root secrets shorter than 32 characters are reported (never a value)."""

from __future__ import annotations

import logging

import pytest

from oncofiles import config, secret_check, secrets_keys

LONG = "x" * secrets_keys.ROOT_VALUE_MIN_CHARS
SHORT = "short-synthetic-value"


@pytest.fixture
def clean_env(monkeypatch):
    for env in secrets_keys.ROOT_ENV_NAMES:
        if env != "MCP_BEARER_TOKEN":
            monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(config, "MCP_BEARER_TOKEN", LONG)
    return monkeypatch


def test_long_or_unset_secrets_pass(clean_env):
    clean_env.setenv("HOLDING_STORE_SECRET", LONG)
    clean_env.setenv("INBOUND_ADDRESS_SECRET", "hex:" + "ab" * 32)
    assert secrets_keys.short_root_env_names() == []
    assert secrets_keys.root_value_flags() == {
        "root_values_long_enough": True,
        "short_root_value_count": 0,
    }


def test_short_secrets_are_named(clean_env):
    clean_env.setattr(config, "MCP_BEARER_TOKEN", SHORT)
    clean_env.setenv("HOLDING_STORE_SECRET", SHORT)
    clean_env.setenv("DASHBOARD_SESSION_SECRET", SHORT)
    short = secrets_keys.short_root_env_names()
    assert set(short) == {"MCP_BEARER_TOKEN", "HOLDING_STORE_SECRET", "DASHBOARD_SESSION_SECRET"}
    flags = secrets_keys.root_value_flags()
    assert flags == {"root_values_long_enough": False, "short_root_value_count": 3}


def test_every_bearer_derived_env_is_a_root_secret():
    for spec in secrets_keys.BEARER_DERIVED_KEYS:
        assert spec.env in secrets_keys.ROOT_ENV_NAMES


def test_startup_logs_env_names_only(clean_env, caplog):
    from oncofiles import server

    clean_env.setenv("INBOUND_JOBS_SECRET", SHORT)
    with caplog.at_level(logging.ERROR):
        server._warn_bearer_bound_secrets()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert any("INBOUND_JOBS_SECRET" in r.getMessage() for r in errors)
    assert SHORT not in caplog.text


def test_secret_check_reports_names_only(clean_env):
    clean_env.setenv("SIGNAL_SECRET", SHORT)
    out = secret_check.report()
    assert out["short_root_env_names"] == ["SIGNAL_SECRET"]
    assert out["root_values_long_enough"] is False
    assert SHORT not in str(out)


def test_readiness_carries_the_flags():
    import inspect

    from oncofiles import server

    assert "root_value_flags()" in inspect.getsource(server.readiness)


def test_root_env_names_match_the_env_constants():
    expected = {
        "MCP_BEARER_TOKEN",
        "INBOUND_BREVO_TOKEN",
        "INBOUND_MIME_HMAC_SECRET",
        secrets_keys.HOLDING_STORE_SECRET_ENV,
        secrets_keys.INBOUND_JOBS_SECRET_ENV,
        secrets_keys.SIGNAL_SECRET_ENV,
        secrets_keys.CHAT_HISTORY_SECRET_ENV,
        secrets_keys.BUILDER_KEY_SECRET_ENV,
        *(k.env for k in secrets_keys.BEARER_DERIVED_KEYS),
    }
    assert set(secrets_keys.ROOT_ENV_NAMES) == expected
    assert len(secrets_keys.ROOT_ENV_NAMES) == len(expected)
