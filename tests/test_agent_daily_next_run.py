"""Edge-case tests for ``oncofiles.interval_job.daily_next_run`` (#1086)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

from oncofiles.interval_job import daily_next_run

# ── helpers ───────────────────────────────────────────────────────────────

_EET = timezone(timedelta(hours=1))
_EEST = timezone(timedelta(hours=2))


# ── 1. before today's slot → returns today's slot ────────────────────────


def test_before_slot_returns_today():
    now = datetime(2031, 5, 10, 8, 0, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=9, minute=0)
    assert result == datetime(2031, 5, 10, 9, 0, tzinfo=UTC)


# ── 2. exactly at the slot with no run today → returns now ───────────────


def test_at_slot_no_run_returns_now():
    now = datetime(2031, 5, 10, 9, 0, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=9, minute=0)
    assert result == now


# ── 3. after the slot, no run today (catch-up) → returns now ─────────────


def test_after_slot_no_run_returns_now():
    now = datetime(2031, 5, 10, 14, 30, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=9, minute=0)
    assert result == now


# ── 4. already run today → tomorrow's slot ───────────────────────────────


def test_already_run_today_returns_tomorrow():
    now = datetime(2031, 5, 10, 14, 30, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=date(2031, 5, 10), hour=9, minute=0)
    expected = datetime(2031, 5, 11, 9, 0, tzinfo=UTC)
    assert result == expected


# ── 5. last_run_day = yesterday, after the slot → now ────────────────────


def test_last_run_yesterday_after_slot_returns_now():
    now = datetime(2031, 5, 11, 14, 30, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=date(2031, 5, 10), hour=9, minute=0)
    assert result == now


# ── 6. timezone-aware now in Europe/Bratislava ───────────────────────────


def test_europe_bratislava_next_utc_day():
    """2031-05-10 10:30 EET = 09:30 UTC — already past the 09:00 slot."""
    now = datetime(2031, 5, 10, 10, 30, tzinfo=_EET)
    result = daily_next_run(now, last_run_day=None, hour=9, minute=0)
    # now in UTC is 09:30, which is >= slot 09:00 → returns now (UTC)
    assert result == now.astimezone(UTC)


def test_europe_bratislava_still_previous_utc_day():
    """2031-05-10 09:30 EET = 08:30 UTC — before the 09:00 slot."""
    now = datetime(2031, 5, 10, 9, 30, tzinfo=_EET)
    result = daily_next_run(now, last_run_day=None, hour=9, minute=0)
    # UTC time is 08:30, before slot → returns today's slot (UTC)
    expected = datetime(2031, 5, 10, 9, 0, tzinfo=UTC)
    assert result == expected


# ── 7. slot at 23:59 and at 00:00 ────────────────────────────────────────


def test_slot_23_59_before():
    now = datetime(2031, 5, 10, 20, 0, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=23, minute=59)
    assert result == datetime(2031, 5, 10, 23, 59, tzinfo=UTC)


def test_slot_23_59_after():
    now = datetime(2031, 5, 10, 23, 59, 30, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=23, minute=59)
    assert result == now


def test_slot_00_00_before():
    """23:30 UTC on May 9 — past today's (May 9) 00:00 slot, no run yet."""
    now = datetime(2031, 5, 9, 23, 30, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=0, minute=0)
    # today (UTC) is May 9; the slot for May 9 at 00:00 has passed,
    # and no run was done today → returns now.
    assert result == now


def test_slot_00_00_after():
    now = datetime(2031, 5, 10, 6, 0, tzinfo=UTC)
    result = daily_next_run(now, last_run_day=None, hour=0, minute=0)
    assert result == now
