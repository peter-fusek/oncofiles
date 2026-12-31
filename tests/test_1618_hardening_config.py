"""Configuration hardening (#1618): the admin list, loosened switches, child
processes without a ``.env``, the identity of the play database."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from oncofiles import cells, config, play_server, security_switches
from oncofiles import server as srv
from oncofiles.curated import pdf_child, reocr_child

DOCUMENTED, OLDER = "DASHBOARD_ADMIN_EMAILS", "DASHBOARD_ALLOWED_EMAILS"


def _admins(tmp_path, **env) -> list[str]:
    """The list a fresh process reads (no ``.env``, no import side effects here)."""
    base = {k: v for k, v in os.environ.items() if k not in (DOCUMENTED, OLDER)}
    out = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from oncofiles import config; "
            "print(json.dumps(config.DASHBOARD_ADMIN_EMAILS))",
        ],
        env={**base, "ONCOFILES_NO_DOTENV": "1", "ONCOFILES_DATA_DIR": str(tmp_path), **env},
        capture_output=True,
        check=True,
    )
    return json.loads(out.stdout)


def test_nobody_is_an_admin_by_default(tmp_path):
    assert _admins(tmp_path) == []


def test_the_documented_name_wins_and_the_older_one_still_works(tmp_path):
    new, old = "New@example.invalid", "old@example.invalid"
    assert _admins(tmp_path, **{OLDER: old}) == [old]
    for nobody in ("", " ", ",", " , ,"):
        assert _admins(tmp_path, **{DOCUMENTED: nobody, OLDER: old}) == [old]
    assert _admins(tmp_path, **{DOCUMENTED: f"{new}, ", OLDER: old}) == [new.lower()]


@pytest.mark.parametrize("child", [pdf_child, reocr_child])
def test_a_child_never_reads_a_dotenv_file(child, tmp_path):
    """``config`` skips ``load_dotenv`` when the parent's marker is set."""
    env = child.child_env()
    assert env["ONCOFILES_NO_DOTENV"] == "1"
    code = (
        "import dotenv; dotenv.load_dotenv = lambda *a, **k: print('read'); import oncofiles.config"
    )
    paths = {"ONCOFILES_DATA_DIR": str(tmp_path)}

    def run(child_env: dict) -> bytes:
        full = {**child_env, **paths}
        return subprocess.run(
            [sys.executable, "-c", code], env=full, capture_output=True, check=True
        ).stdout

    assert run(env) == b""
    env.pop("ONCOFILES_NO_DOTENV")
    assert run(env) == b"read\n"


def test_an_in_process_child_never_limits_its_caller(monkeypatch, capsys):
    """Tests call ``reocr_child.main`` directly: a limit set there would stay on
    the test process, which then could not start a thread (seen on x86-64)."""
    import resource

    kinds = (resource.RLIMIT_AS, resource.RLIMIT_CPU)
    before = [resource.getrlimit(kind) for kind in kinds]
    monkeypatch.setattr(sys, "argv", ["reocr_child", "--probe"])
    assert reocr_child.main() == 0
    assert "cloud_forbidden" in capsys.readouterr().out
    assert [resource.getrlimit(kind) for kind in kinds] == before


@pytest.fixture
def defaults(monkeypatch):
    for name in (
        "RATE_LIMIT_ENABLED",
        "TRUSTED_PROXIES",
        "PDF_RENDER_ISOLATION",
        "OPERATOR_TOKEN_PUBLIC",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "MCP_OAUTH_ALLOW_UNBOUND": False,
        "MCP_OAUTH_EXTRA_REDIRECT_URIS": (),
        "CLOUD_AI_ENABLED": False,
        "LOCAL_LLM_ALLOWED_HOSTS": "",
        "REOCR_SECOND_PASS_TILES": 2,
    }.items():
        monkeypatch.setattr(config, name, value)


def test_default_switches_are_not_reported(defaults):
    assert security_switches.status()["weaker_than_default"] == []


LOOSENED = {
    "RATE_LIMIT_ENABLED": "false",
    "TRUSTED_PROXIES": "127.0.0.1/32, 0.0.0.0/0",
    "PDF_RENDER_ISOLATION": "off",
    "OPERATOR_TOKEN_PUBLIC": "true",
    "MCP_OAUTH_ALLOW_UNBOUND": True,
    "MCP_OAUTH_EXTRA_REDIRECT_URIS": ("https://agent.example.invalid/cb",),
    "CLOUD_AI_ENABLED": True,
    "LOCAL_LLM_ALLOWED_HOSTS": "model.example.invalid",
    "REOCR_SECOND_PASS_TILES": 1,
}


@pytest.mark.parametrize(
    ("base_url", "allowed", "reported"),
    [
        ("http://model-proxy:4000/v1", "model-proxy", False),
        ("http://model-proxy:4000/v1", " Model-Proxy. ,", False),
        ("http://model-proxy:4000/v1", "model-proxy,other", True),
        ("http://model-proxy:4000/v1", "other", True),
        ("https://model.example.invalid/v1", "model.example.invalid", True),
        ("http://8.8.8.8/v1", "8.8.8.8", True),
        ("http://134744072/v1", "134744072", True),  # an address written as one number
        ("", "model-proxy", True),
    ],
)
def test_the_docker_name_in_use_is_no_loosened_switch(
    defaults, monkeypatch, base_url, allowed, reported
):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", base_url)
    monkeypatch.setattr(config, "LOCAL_LLM_ALLOWED_HOSTS", allowed)
    named = security_switches.status()["weaker_than_default"]
    assert named == (["LOCAL_LLM_ALLOWED_HOSTS"] if reported else [])


def test_every_switch_has_a_case():
    assert set(LOOSENED) == {s.env for s in security_switches.SWITCHES}


@pytest.mark.parametrize("name", LOOSENED)
def test_a_loosened_switch_is_named_without_its_value(defaults, monkeypatch, caplog, name):
    value = LOOSENED[name]
    if isinstance(value, str) and name.isupper() and name not in vars(config):
        monkeypatch.setenv(name, value)
    else:
        monkeypatch.setattr(config, name, value)
    assert security_switches.status()["weaker_than_default"] == [name]
    monkeypatch.setattr(srv, "DASHBOARD_ADMIN_EMAILS", ["admin@example.invalid"])
    with caplog.at_level(logging.WARNING, logger=srv.logger.name):
        srv._warn_security_switches()
    (record,) = caplog.records
    assert name in record.getMessage() and "example.invalid" not in record.getMessage()


def test_an_empty_admin_list_is_said_at_startup(defaults, monkeypatch, caplog):
    monkeypatch.setattr(srv, "DASHBOARD_ADMIN_EMAILS", [])
    with caplog.at_level(logging.WARNING, logger=srv.logger.name):
        srv._warn_security_switches()
    assert "nobody is an admin" in caplog.text


def test_the_play_cell_refuses_both_names_of_the_admin_list():
    assert cells.is_forbidden_env_name(DOCUMENTED) and cells.is_forbidden_env_name(OLDER)


async def test_the_play_db_must_hold_the_seeded_patient(tmp_path):
    """One active patient is not enough: a copy of another record is refused."""
    import aiosqlite

    from oncofiles.demo_seed import SEED_PATIENT_ID, SEED_SLUG

    async with aiosqlite.connect(tmp_path / "play.db") as conn:
        await conn.execute("CREATE TABLE patients (patient_id, is_active, slug)")
        await conn.execute("INSERT INTO patients VALUES (?, 1, ?)", (SEED_PATIENT_ID, SEED_SLUG))
        assert await play_server.verify_play_db(SimpleNamespace(db=conn)) == SEED_PATIENT_ID
        for column, other in (("slug", "someone-else"), ("patient_id", "other-id")):
            await conn.execute("UPDATE patients SET patient_id = ?, slug = ?",
                               (SEED_PATIENT_ID, SEED_SLUG))  # fmt: skip
            await conn.execute(f"UPDATE patients SET {column} = ?", (other,))  # noqa: S608
            with pytest.raises(cells.CellConfigError, match="play_db_identity"):
                await play_server.verify_play_db(SimpleNamespace(db=conn))
