"""Small in-memory maps do not grow for ever (#1618)."""

from __future__ import annotations

import pytest

from oncofiles import server
from oncofiles.chat import core


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1_900_000_000.0}
    monkeypatch.setattr(server.time, "time", lambda: now["t"])
    monkeypatch.setattr(server, "_rate_limits", {})
    monkeypatch.setattr(server, "_rate_limits_swept_at", 0.0)
    monkeypatch.setattr(server, "_bug_reports", {})
    monkeypatch.setattr(server, "_bug_reports_global", [])
    return now


def test_idle_rate_buckets_are_dropped_and_live_ones_stay(clock):
    server._rate_limits.update({f"patients:{n}": [clock["t"]] for n in range(50)})
    clock["t"] += server._RATE_WINDOW + 1
    server._rate_limits["patients:live"] = [clock["t"] - 1]
    assert server._check_rate_limit("patients") is None
    assert set(server._rate_limits) == {"patients:live", "patients"}


def test_the_sweep_never_resets_a_running_limit(clock):
    limit = server._RATE_LIMITS["patients"]
    for _ in range(limit):
        assert server._check_rate_limit("patients") is None
        clock["t"] += 1
    assert server._check_rate_limit("patients").status_code == 429


def test_bug_report_counts_older_than_a_day_are_dropped(clock):
    assert server._bug_report_allowed("first@example.invalid")
    clock["t"] += 86_401
    assert server._bug_report_allowed("second@example.invalid")
    assert len(server._bug_reports) == 1


async def test_chat_turn_counts_keep_only_today(monkeypatch):
    class _Db:
        async def count_chat_turns_on_day(self, **_kw):
            return 0

    yesterday, today = ("p", "2027-03-04", "chat"), ("p", "2027-03-05", "chat")
    monkeypatch.setattr(core, "_turns", {yesterday: 7, today: 3})
    monkeypatch.setattr(core, "_seeded", {yesterday})
    await core._seed_turns(_Db(), today)
    assert core._turns == {today: 3} and core._seeded == {today}
