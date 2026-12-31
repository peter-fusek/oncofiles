"""#1706: a date printed month first (an English letter) is found on the page.

Only when it has one reading: the day is above twelve and the year has four
digits. Invented dates only.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import classify


@pytest.mark.parametrize(
    "printed",
    ["11/23/2027 1:38 AM CST", "Date: 11/23/2027", "on 3/14/2028.", "03/14/2028"],
)
def test_a_month_first_date_with_one_reading_is_printed(printed):
    iso = "2027-11-23" if "2027" in printed else "2028-03-14"
    assert classify.date_in_text(iso, printed)


@pytest.mark.parametrize(
    ("iso", "printed"),
    [
        ("2027-05-04", "5/4/2027"),  # could be 4 May or 5 April: only the day-first reading
        ("2027-11-12", "11/12/2027"),
        ("2027-11-23", "11/23/27"),  # two-digit year
        ("2027-11-23", "111/23/2027"),
        ("2027-11-23", "11/23/20271"),
        ("2027-11-23", "11-23-2027"),
    ],
)
def test_other_month_first_tokens_are_not(iso, printed):
    assert not classify.date_in_text(iso, printed)


def test_the_day_first_reading_is_unchanged():
    assert classify.date_in_text("2027-04-05", "05/04/2027")
    assert classify.date_in_text("2027-11-23", "23/11/2027")
    assert not classify.date_in_text("2027-11-23", "23/12/2027")
