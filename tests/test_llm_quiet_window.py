"""Quiet window for background local-model work (``LOCAL_LLM_QUIET_WINDOW``).

Inside the window the curated loop starts no turn, the nightly sweep is held
until the window ends, the automatic extraction makes no pass (no attempt is
counted) and the trial holding reader waits. Default off.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from oncofiles import holding_extract
from oncofiles.curated import quiet_window as qw
from oncofiles.tools import curated as tool
from tests.test_1137_auto_extract import _states, env, seeded  # noqa: F401
from tests.test_one_scheduler_per_process import OPERATOR_TOKEN, _request

TZ = ZoneInfo("Europe/Bratislava")
PATIENTS = ["p1", "p2"]
TURN = {"settle_s": 0, "chunk": len(PATIENTS)}


def _at(hh: int, mm: int) -> datetime:
    return datetime(2031, 6, 14, hh, mm, tzinfo=TZ)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(qw.ENV, raising=False)
    monkeypatch.delenv("CHAT_TIMEZONE", raising=False)
    qw._reset_for_tests()


def test_off_by_default():
    assert qw.window() is None
    assert qw.active(_at(2, 0)) is False
    assert qw.state() == {"configured": False, "window": None, "active": False}


def test_a_window_across_midnight(monkeypatch):
    monkeypatch.setenv(qw.ENV, "23:30-05:30")
    assert qw.active(_at(23, 29)) is False
    assert qw.active(_at(23, 30)) is True
    assert qw.active(_at(2, 0)) is True
    assert qw.active(_at(5, 29)) is True
    assert qw.active(_at(5, 30)) is False
    assert qw.active(_at(12, 0)) is False


def test_a_daytime_window(monkeypatch):
    monkeypatch.setenv(qw.ENV, " 13:00 - 14:15 ")
    assert qw.active(_at(12, 59)) is False
    assert qw.active(_at(13, 0)) is True
    assert qw.active(_at(14, 15)) is False


def test_a_utc_instant_is_read_in_the_patient_zone(monkeypatch):
    monkeypatch.setenv(qw.ENV, "23:30-05:30")
    utc = datetime(2031, 6, 14, 22, 0, tzinfo=ZoneInfo("UTC"))  # 00:00 in Bratislava (CEST)
    assert qw.active(utc) is True


@pytest.mark.parametrize("raw", ["23:30", "25:00-01:00", "10:61-11:00", "abc", "05:00-05:00"])
def test_an_unreadable_value_is_off_with_one_warning(monkeypatch, caplog, raw):
    monkeypatch.setenv(qw.ENV, raw)
    with caplog.at_level(logging.WARNING, logger=qw.__name__):
        assert qw.active(_at(2, 0)) is False
        assert qw.active(_at(3, 0)) is False
    assert sum(qw.ENV in r.getMessage() for r in caplog.records) == 1
    assert raw not in caplog.text  # the value itself is not logged


def test_the_holding_reader_waits(monkeypatch):
    monkeypatch.setenv(qw.ENV, "00:00-23:59")
    assert holding_extract.lm_busy(now_mono=0.0) == qw.REASON


async def test_no_auto_extract_attempt_inside_the_window(seeded, env, monkeypatch):  # noqa: F811
    monkeypatch.setenv(qw.ENV, "00:00-23:59")
    out = await tool.auto_extract_pass(seeded)
    assert out[qw.REASON] == 1
    assert await _states(seeded) == {}  # no state row: no attempt, no backoff
    assert env["calls"] == [] and env["copies"] == []
    monkeypatch.delenv(qw.ENV)
    out = await tool.auto_extract_pass(seeded)
    assert out[qw.REASON] == 0 and await _states(seeded)


async def test_the_continuous_loop_probes_but_starts_no_turn(monkeypatch):
    probed: list[str] = []

    async def probe(db, pid, *, settle_s):
        probed.append(pid)
        return SimpleNamespace(canary=False), {"file-1"}

    async def no_onboarding(*a, **k):
        return None

    async def turn(*a, **k):  # pragma: no cover - must not run
        raise AssertionError("a turn ran inside the quiet window")

    monkeypatch.setattr(tool, "_probe_for_work", probe)
    monkeypatch.setattr(tool, "_note_onboarding", no_onboarding)
    monkeypatch.setattr(tool, "_run_turn", turn)
    monkeypatch.setenv(qw.ENV, "00:00-23:59")
    assert await tool.continuous_round(None, PATIENTS, **TURN) is False
    assert probed == PATIENTS


def _slot(**kw):
    base = {
        "enabled": True, "due": False, "daily": True, "slot": "2031-06-14",
        "last_night": "2031-06-13", "held_night": None, "quiet": False, "in_grace": False,
    }  # fmt: skip
    base.update(kw)
    return tool.nightly_slot(**base)


def test_nightly_slot_unchanged_without_a_window():
    assert _slot(due=True) == ("2031-06-14", None)
    assert _slot(due=True, last_night="2031-06-14") == (None, None)
    assert _slot(due=False) == (None, None)
    assert _slot(due=True, in_grace=True) == (None, None)
    assert _slot(due=True, enabled=False) == (None, None)


def test_a_nightly_sweep_inside_the_window_runs_after_it():
    run, held = _slot(due=True, quiet=True)
    assert (run, held) == (None, "2031-06-14")
    # still quiet, the hour has passed: keep holding
    assert _slot(due=False, quiet=True, held_night=held) == (None, held)
    # the window ended: the held sweep runs once
    assert _slot(due=False, held_night=held) == (held, None)
    assert _slot(due=False, held_night=held, last_night=held) == (None, None)


def test_hourly_mode_skips_quiet_hours_without_holding():
    assert _slot(daily=False, due=True, slot="2031-06-14T02", quiet=True) == (None, None)


async def test_only_the_operator_readiness_shows_the_window(monkeypatch):
    """#1578: infra checks it before it takes the local model for itself."""
    import oncofiles.server as server

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setattr(server, "get_rss_mb", lambda: 100.0)
    operator, _db = _request(operator=True)
    public, _db = _request(operator=False)

    monkeypatch.delenv(qw.ENV, raising=False)
    body = json.loads((await server.readiness(operator)).body)
    assert body["quiet_window"] == {"configured": False, "window": None, "active": False}

    monkeypatch.setenv(qw.ENV, "23:30-05:30")
    monkeypatch.setattr(qw, "active", lambda now=None: True)
    body = json.loads((await server.readiness(operator)).body)
    assert body["quiet_window"] == {"configured": True, "window": "23:30-05:30", "active": True}
    for answer in (await server.readiness(public), await server.health(public)):
        assert "quiet_window" not in json.loads(answer.body)
