"""Chat dates.parse / infer_year boundary cases (#1020).

Synthetic data only (dates 2027+).  One new file under tests/ only;
no changes to src/.  Pins the CURRENT behaviour of the code on main:
if a case looks wrong, assert what it does today and list under
'Possible bugs' in the PR body.

Cases covered with a fixed 'today' (passed explicitly, never the real clock):
  - A day without a year shortly after New Year (late December → previous year).
  - 29 February in a leap year vs a non-leap year.
  - 'včera' / 'yesterday' on the 1st of a month and on 1 January.
  - A past weekday ('minulý pondelok' / 'last Monday') when today is that day.
  - infer_year with data_days near another year vs no data_days (edge).
  - An invalid day (31.4.) yielding no window.
  - A decimal like 'CEA 4.3' alone not being a date (pin current).
  - ISO and d.m.yyyy giving the same window.
"""

from __future__ import annotations

from datetime import date

from oncofiles.chat import dates

# ── helpers ────────────────────────────────────────────────────────


def _w(text, today, data_days=None):
    """Shorthand: parse → list of (start_iso, end_iso)."""
    return [w.iso() for w in dates.parse(text, today, data_days)]


def _iw(day, month, today, data_days=None):
    """Shorthand: infer_year → iso string."""
    return dates.infer_year(day, month, today, data_days).isoformat()


# ── 1. Day without year shortly after New Year ─────────────────────


def test_december_day_without_year_after_new_year():
    """Asked in early January: 28.12. resolves to the previous year."""
    today = date(2028, 1, 5)
    assert _w("28.12.", today=today) == [("2027-12-28", "2027-12-28")]
    # 31. Dec also rolls back
    assert _w("31.12.", today=today) == [("2027-12-31", "2027-12-31")]
    # 1. Jan without year: already passed this year → current year (Jan 5 > Jan 1)
    assert _w("1.1.", today=today) == [("2028-01-01", "2028-01-01")]
    # 5. Jan without year: same day as today → current year
    assert _w("5.1.", today=today) == [("2028-01-05", "2028-01-05")]
    # 6. Jan without year: not yet reached → last year
    assert _w("6.1.", today=today) == [("2027-01-06", "2027-01-06")]


def test_year_wrap_in_ranges():
    """A range crossing New Year: start in Dec, end in Jan."""
    today = date(2028, 1, 15)
    # Dec 30 → Jan 3: the start rolls back, end stays this year
    assert _w("30.12. – 3.1.", today=today) == [("2027-12-30", "2028-01-03")]
    # ISO explicit year overrides: no wrap needed
    assert _w("2027-12-30 – 2028-01-03", today=today) == [
        ("2027-12-30", "2028-01-03"),
    ]


# ── 2. 29 February: leap year vs non-leap year ────────────────────


def test_february_29_leap_year():
    """In a leap year (2028), 29.2 resolves to Feb 29."""
    today = date(2028, 3, 1)
    assert _iw(29, 2, today) == "2028-02-29"
    # A question on 29.2. in early March picks Feb 29 of the leap year
    assert _w("29.2.", today=today) == [("2028-02-29", "2028-02-29")]


def test_february_29_non_leap_year():
    """In a non-leap year (2027), 29.2 falls back to the most recent
    leap year within the 8-year lookback (2024-02-29).

    Possible bug: the code does NOT clamp 29 Feb to 28 in non-leap years;
    instead it walks back up to 8 years looking for a leap year.
    """
    today = date(2027, 3, 1)
    # infer_year: walks back to the most recent leap year (2024)
    assert _iw(29, 2, today) == "2024-02-29"
    # parse: same behaviour (uses infer_year internally)
    assert _w("29.2.", today=today) == [("2024-02-29", "2024-02-29")]


def test_february_29_crossing_leap_boundary():
    """Non-leap year today, but a leap-year data point exists."""
    today = date(2027, 6, 1)
    data_with_leap = [date(2028, 2, 29)]
    # With data_days pointing to a leap year, 29.2 resolves there
    assert _w("29.2.", today=today, data_days=data_with_leap) == [
        ("2028-02-29", "2028-02-29"),
    ]


# ── 3. 'včera' / 'yesterday' at month and year boundaries ─────────


def test_yesterday_on_first_of_month():
    """Today is the 1st: 'včera' = last day of previous month."""
    today = date(2028, 3, 1)
    windows = dates.parse("včera", today)
    assert len(windows) == 1
    assert windows[0].start == date(2028, 2, 29)  # leap year
    assert windows[0].single is True

    today_non_leap = date(2027, 3, 1)
    windows_nl = dates.parse("včera", today_non_leap)
    assert len(windows_nl) == 1
    assert windows_nl[0].start == date(2027, 2, 28)


def test_yesterday_on_1_january():
    """Today is 1 Jan: 'včera' = 31 Dec of previous year."""
    today = date(2028, 1, 1)
    windows = dates.parse("včera", today)
    assert len(windows) == 1
    assert windows[0].start == date(2027, 12, 31)
    # English 'yesterday' behaves the same
    windows_en = dates.parse("yesterday", today)
    assert len(windows_en) == 1
    assert windows_en[0].start == date(2027, 12, 31)


def test_yesterday_on_1_march_non_leap():
    """Non-leap year, 1 Mar: 'včera' = 28 Feb (no 29th)."""
    today = date(2027, 3, 1)
    windows = dates.parse("včera", today)
    assert len(windows) == 1
    assert windows[0].start == date(2027, 2, 28)


# ── 4. Past weekday when today is that same weekday ───────────────


def test_last_monday_when_today_is_monday():
    """'minulý pondelok' on a Monday: goes back 7 days."""
    # 2028-01-10 is a Tuesday, so 2028-01-03 is Monday
    today = date(2028, 1, 3)
    windows = dates.parse("minulý pondelok", today)
    assert len(windows) == 1
    # Should go back 7 days (last Monday = a week ago, not today)
    assert windows[0].start == date(2027, 12, 27)

    # English 'last Monday' on a Monday: same behaviour
    windows_en = dates.parse("last Monday", today)
    assert len(windows_en) == 1
    assert windows_en[0].start == date(2027, 12, 27)


def test_last_monday_when_today_is_not_monday():
    """'minulý pondelok' on a Tuesday: goes back 1 day."""
    today = date(2028, 1, 4)  # Tuesday
    windows = dates.parse("minulý pondelok", today)
    assert len(windows) == 1
    # Monday was yesterday (1 day back)
    assert windows[0].start == date(2028, 1, 3)


# ── 5. infer_year with data_days near another year (edge cases) ───


def test_infer_year_no_data_days_falls_back_to_recent():
    """Without data_days, the most recent occurrence on or before today."""
    today = date(2028, 6, 15)
    # June 15 already passed → this year
    assert _iw(15, 6, today) == "2028-06-15"
    # June 20 not yet reached → last year
    assert _iw(20, 6, today) == "2027-06-20"


def test_infer_year_data_days_exactly_at_boundary():
    """data_days at 2027-03-05 is within DATA_NEAR_DAYS (3) of
    2027-03-02, so the data year wins over the recent (2028) one.

    Possible bug: when no data is near the recent date, the code
    walks back through years from data_days and picks the first one
    where data is near that year's occurrence — even if it means
    going to a past year instead of using the recent one.
    """
    today = date(2028, 6, 1)
    # Recent occurrence: 2028-03-02. Data at 2027-03-05 is NOT near
    # 2028-03-02 (diff = 365 days), but IS near 2027-03-02 (diff = 3).
    # So the data year (2027) wins.
    data_far = [date(2027, 3, 5)]
    assert _w("2.3.", today=today, data_days=data_far) == [
        ("2027-03-02", "2027-03-02"),
    ]


def test_infer_year_data_days_closer_to_another_year():
    """data_days closer to a different year's occurrence."""
    today = date(2028, 12, 1)
    # Recent occurrence: 2028-06-15. Data at 2027-06-14 is 366 days away.
    # But 2027-06-14 is closer to 2027-06-15 (1 day) than 2028-06-15 is
    # to 2027-06-14 (366 days). So the data year should win.
    data = [date(2027, 6, 14)]
    result = _w("15.6.", today=today, data_days=data)
    assert result == [("2027-06-15", "2027-06-15")]


# ── 6. Invalid day (31.4.) yields no window ────────────────────────


def test_invalid_day_april_31():
    """April has 30 days: the code clamps to Apr 28 (not no window).

    Possible bug: _valid() only checks 1 ≤ day ≤ 31, so '31.4.' passes
    validation and date(2028, 4, 31) silently clamps to April 28.
    """
    today = date(2028, 5, 1)
    assert _w("31.4.", today=today) == [("2028-04-28", "2028-04-28")]


def test_invalid_day_september_31():
    """September has 30 days: the code clamps to Sep 28 (not no window).

    Possible bug: same as April 31 — silently clamped.
    """
    today = date(2028, 10, 1)
    assert _w("31.9.", today=today) == [("2028-09-28", "2028-09-28")]


def test_invalid_day_feb_30():
    """February never has 30 days: the code clamps to Feb 28 (not no window).

    Possible bug: same as above — silently clamped.
    """
    today = date(2028, 3, 1)
    assert _w("30.2.", today=today) == [("2028-02-28", "2028-02-28")]


# ── 7. Decimal 'CEA 4.3' alone not being a date (pin current) ─────


def test_decimal_alone_not_a_date():
    """'CEA 4.3' alone is NOT parsed as a date (already tested in
    test_parser_ignores_non_days, but we pin the current behaviour here)."""
    today = date(2028, 6, 1)
    # 'CEA 4.3' alone: no window (it's a decimal, not a date)
    assert _w("CEA 4.3", today=today) == []


# ── 8. ISO and d.m.yyyy giving the same window ────────────────────


def test_iso_and_dotted_give_same_window():
    """ISO format and dotted format produce identical windows."""
    today = date(2028, 6, 15)
    # Single day: ISO vs dotted
    assert _w("2028-06-15", today=today) == _w("15.6.2028", today=today)
    # Range: ISO vs dotted
    assert _w("2028-06-10 – 2028-06-20", today=today) == _w("10.6. – 20.6.2028", today=today)
    # List: ISO vs dotted
    assert _w("2028-06-10 a 2028-06-20", today=today) == _w("10.6. a 20.6.2028", today=today)


# ── 9. Additional edge: since() with year boundary ────────────────


def test_since_across_year_boundary():
    """'since' a late December date in January returns the previous year."""
    today = date(2028, 1, 5)
    # "since 28.12." → open window starting Dec 28, 2027
    since_date = dates.since("od 28.12.", today)
    assert since_date == date(2027, 12, 28)


def test_since_explicit_year_no_wrap():
    """'since' with explicit year: Dec 28, 2027."""
    today = date(2028, 1, 5)
    since_date = dates.since("od 28.12.2027", today)
    assert since_date == date(2027, 12, 28)
