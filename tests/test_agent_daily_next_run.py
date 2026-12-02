"""#1086: edge cases of ``oncofiles.interval_job.daily_next_run``.

The slot rule shared by the daily jobs (the #868 access log retention,
the #856 erase retention): before today's slot it waits for the slot; at or
after the slot with no run yet in this process it runs now (the regular run,
or the catch-up after a restart past the slot); already run today it waits
for tomorrow's slot. Every comparison happens in UTC, whatever timezone the
caller's ``now`` carries.

Synthetic only: fixed times are in 2031, no patient data, no network.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from oncofiles.interval_job import daily_next_run, daily_slot

DAY = date(2031, 6, 14)
HOUR, MINUTE = 4, 35
BRATISLAVA = ZoneInfo("Europe/Bratislava")


def _at(hour: int, minute: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


# ── the slot rule: before / at / after, run or not ───────────────────────


def test_before_the_slot_returns_todays_slot():
    early = _at(1, 0)  # well before the 04:35 slot
    assert daily_next_run(early, None, HOUR, MINUTE) == _at(HOUR, MINUTE)
    # Even when it ran yesterday: before the slot it still waits for today's.
    assert daily_next_run(_at(4, 34), DAY - timedelta(days=1), HOUR, MINUTE) == _at(HOUR, MINUTE)


def test_exactly_at_the_slot_without_a_run_today_returns_now():
    now = _at(HOUR, MINUTE)
    assert daily_next_run(now, None, HOUR, MINUTE) == now


def test_after_the_slot_without_a_run_today_catches_up_now():
    # A restart well past the slot: run now, not tomorrow.
    now = _at(9, 12)
    assert daily_next_run(now, None, HOUR, MINUTE) == now


def test_already_run_today_waits_for_tomorrows_slot():
    tomorrow = DAY + timedelta(days=1)
    assert daily_next_run(_at(9, 12), DAY, HOUR, MINUTE) == _at(HOUR, MINUTE, tomorrow)
    # Even exactly at the slot: a run earlier today means tomorrow.
    assert daily_next_run(_at(HOUR, MINUTE), DAY, HOUR, MINUTE) == _at(HOUR, MINUTE, tomorrow)


def test_last_run_yesterday_after_the_slot_runs_now():
    now = _at(9, 12)
    assert daily_next_run(now, DAY - timedelta(days=1), HOUR, MINUTE) == now


# ── a non-UTC now is handled in UTC ───────────────────────────────────────


def test_bratislava_just_past_midnight_is_still_the_previous_utc_day():
    # 00:30 CEST on 2031-06-15 is 22:30 UTC on 2031-06-14 (CEST = UTC+2):
    # locally it is already the next day, in UTC still the previous one.
    now = datetime(2031, 6, 15, 0, 30, tzinfo=BRATISLAVA)
    assert now.utcoffset() == timedelta(hours=2)
    utc_now = now.astimezone(UTC)
    assert utc_now.date() == date(2031, 6, 14)
    # "Today" is the UTC day (2031-06-14): before its 23:00 slot → that day's
    # slot. A local-date implementation would return 2031-06-15's slot, a full
    # day later.
    assert daily_next_run(now, None, 23, 0) == datetime(2031, 6, 14, 23, 0, tzinfo=UTC)
    # One hour later (01:30 CEST = 23:30 UTC) the slot has passed → catch-up
    # now; and "already run today" compares against the UTC day too.
    later = datetime(2031, 6, 15, 1, 30, tzinfo=BRATISLAVA)
    assert daily_next_run(later, None, 23, 0) == later.astimezone(UTC)
    assert daily_next_run(later, date(2031, 6, 14), 23, 0) == datetime(
        2031, 6, 15, 23, 0, tzinfo=UTC
    )


def test_bratislava_evening_is_the_same_utc_day():
    # 23:30 CEST on 2031-06-15 is 21:30 UTC the same day (two hours earlier).
    now = datetime(2031, 6, 15, 23, 30, tzinfo=BRATISLAVA)
    assert now.utcoffset() == timedelta(hours=2)
    # Before the 23:00 UTC slot → that day's slot, in UTC.
    assert daily_next_run(now, None, 23, 0) == datetime(2031, 6, 15, 23, 0, tzinfo=UTC)


def test_bratislava_winter_offset_is_handled_in_utc_too():
    # 00:30 CET on 2031-01-15 is 23:30 UTC on 2031-01-14 (CET = UTC+1):
    # the conversion is generic, not pinned to a +2 offset.
    now = datetime(2031, 1, 15, 0, 30, tzinfo=BRATISLAVA)
    assert now.utcoffset() == timedelta(hours=1)
    utc_now = now.astimezone(UTC)
    assert utc_now.date() == date(2031, 1, 14)
    assert daily_next_run(now, None, 23, 0) == utc_now


# ── the slot at 23:59 and at midnight ─────────────────────────────────────


def test_daily_slot_builds_the_utc_instant():
    assert daily_slot(DAY, 23, 59) == _at(23, 59)
    assert daily_slot(DAY, 0, 0) == _at(0, 0)
    assert daily_slot(DAY, HOUR, MINUTE) == _at(HOUR, MINUTE)


def test_slot_at_2359():
    # Before the slot, on its own day.
    assert daily_next_run(_at(23, 58), None, 23, 59) == _at(23, 59)
    # Exactly at the slot: run now.
    assert daily_next_run(_at(23, 59), None, 23, 59) == _at(23, 59)
    # Ran at the slot: tomorrow's 23:59.
    assert daily_next_run(_at(23, 59), DAY, 23, 59) == _at(23, 59, DAY + timedelta(days=1))
    # One minute after the slot instant is the next UTC day: "today" has rolled
    # over and its 23:59 slot is still ahead → no catch-up across midnight.
    assert daily_next_run(_at(0, 0), None, 23, 59) == _at(23, 59)


def test_slot_at_midnight():
    # Past the midnight slot (23:59): no run yet → catch-up now.
    assert daily_next_run(_at(23, 59), None, 0, 0) == _at(23, 59)
    # Exactly midnight: the regular run.
    assert daily_next_run(_at(0, 0), None, 0, 0) == _at(0, 0)
    # Ran at midnight already: tomorrow's midnight, whatever the hour now.
    assert daily_next_run(_at(6, 0), DAY, 0, 0) == _at(0, 0, DAY + timedelta(days=1))
    assert daily_next_run(_at(23, 59), DAY, 0, 0) == _at(0, 0, DAY + timedelta(days=1))
