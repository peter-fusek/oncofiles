"""#1052: the chat core's "today" is the patient-zone date, not the UTC date."""

from __future__ import annotations

import ast
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from oncofiles.chat import clock, core, scorecard
from oncofiles.chat import tools as chat_tools

CHAT_DIR = Path(__file__).resolve().parents[1] / "src" / "oncofiles" / "chat"


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv(clock.ENV, raising=False)
    clock._warned.clear()


def test_winter_late_utc_evening_is_next_day_in_bratislava():
    # 23:40 UTC = 00:40 CET (UTC+1)
    assert clock.today(datetime(2031, 2, 11, 23, 40, tzinfo=UTC)) == "2031-02-12"
    assert clock.today(datetime(2031, 2, 11, 22, 58, tzinfo=UTC)) == "2031-02-11"


def test_summer_dst_offset_is_two_hours():
    # CEST (UTC+2): 22:30 UTC is already the next day, 21:59 UTC is not
    assert clock.today(datetime(2027, 7, 14, 22, 30, tzinfo=UTC)) == "2027-07-15"
    assert clock.today(datetime(2027, 7, 14, 21, 59, tzinfo=UTC)) == "2027-07-14"


def test_dst_switch_day():
    # 2027-03-28: clocks go 02:00 CET -> 03:00 CEST at 01:00 UTC
    assert clock.today(datetime(2027, 3, 27, 23, 0, tzinfo=UTC)) == "2027-03-28"
    assert clock.today(datetime(2027, 3, 28, 21, 59, tzinfo=UTC)) == "2027-03-28"
    assert clock.today(datetime(2027, 3, 28, 22, 0, tzinfo=UTC)) == "2027-03-29"


def test_naive_now_is_taken_as_utc():
    assert clock.today(datetime(2031, 2, 11, 23, 40)) == "2031-02-12"


def test_env_selects_zone(monkeypatch):
    monkeypatch.setenv(clock.ENV, "UTC")
    assert clock.today(datetime(2031, 2, 11, 23, 40, tzinfo=UTC)) == "2031-02-11"


def test_invalid_env_falls_back_with_one_warning(monkeypatch, caplog):
    monkeypatch.setenv(clock.ENV, "Mars/Olympus_Mons")
    with caplog.at_level(logging.WARNING, logger="oncofiles.chat.clock"):
        assert clock.today(datetime(2031, 2, 11, 23, 40, tzinfo=UTC)) == "2031-02-12"
        assert clock.today(datetime(2031, 2, 11, 23, 40, tzinfo=UTC)) == "2031-02-12"
    warnings = [r for r in caplog.records if clock.ENV in r.getMessage()]
    assert len(warnings) == 1


def test_core_today_uses_clock(monkeypatch):
    monkeypatch.setattr(clock, "today", lambda now=None: "2027-05-06")
    assert core._today() == "2027-05-06"


def test_fallbacks_of_tools_and_scorecard_use_clock(monkeypatch):
    monkeypatch.setattr(clock, "today", lambda now=None: "2027-05-06")
    # scorecard: the newest document on or before the patient-zone today
    got = scorecard._date_question([("2027-05-06", 1), ("2027-05-07", 2)], None)
    assert got is not None and got[1] == 1
    # tools: relative-date normalisation anchors on the same day
    assert "clock.today()" in Path(chat_tools.__file__).read_text(encoding="utf-8")


def _naive_now_calls(tree: ast.AST) -> list[int]:
    bad = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if not isinstance(node.func.value, ast.Name):
            continue
        owner, attr = node.func.value.id, node.func.attr
        naive_now = (
            owner == "datetime"
            and (attr == "utcnow" or (attr == "now" and not node.args))
            and not any(k.arg == "tz" for k in node.keywords)
        )
        if naive_now or (attr == "today" and owner in {"date", "datetime"}):
            bad.append(node.lineno)
    return bad


def test_no_naive_today_or_now_under_chat():
    offenders = {}
    for path in sorted(CHAT_DIR.glob("*.py")):
        lines = _naive_now_calls(ast.parse(path.read_text(encoding="utf-8")))
        if lines:
            offenders[path.name] = lines
    assert offenders == {}, f"use chat.clock.today(): {offenders}"


def test_lock_catches_naive_calls():
    src = "date.today()\ndatetime.now()\ndatetime.utcnow()\ndatetime.now(UTC)\n"
    assert len(_naive_now_calls(ast.parse(src))) == len(src.splitlines()) - 1
