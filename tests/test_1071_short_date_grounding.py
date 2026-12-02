"""A day without its year ("4.3.") is grounded by a date in the data (#1071 q12).

Production scorecards: the documents-on-a-date answer said a day as "4.3."
(no year); it tokenises as the decimal 4.3, which no tool result held, so the
sentence was pruned in four of twelve cards. A full date in the pool now
also grounds its day.month form. A value that matches no date stays
ungrounded. Synthetic dates only.
"""

from __future__ import annotations

from oncofiles.chat import grounding as g

YEAR = 2033  # invented
FIRST, SECOND = f"{YEAR}-07-21", f"{YEAR}-11-14"
ROWS = f"{FIRST} | report | Vzorova sprava\n{SECOND} | labs | Vzorovy panel"


def test_short_date_of_a_source_date_is_grounded():
    check = g.check("Dokument z 21.7. je správa, panel zo 14.11. tiež.", [ROWS])
    assert check.ok, check.ungrounded


def test_short_date_without_a_source_date_stays_ungrounded():
    check = g.check("Dokument z 22.7. je správa.", [ROWS])
    assert check.ungrounded == ["22.7"]


def test_a_value_unrelated_to_any_date_stays_ungrounded():
    check = g.check("Hodnota bola 6,6 jednotky.", [ROWS])
    assert check.ungrounded == ["6.6"]


def test_full_dates_and_day_numbers_still_work():
    assert g.check("Správa 21. 7. 2033 a panel 14. novembra 2033.", [ROWS]).ok


def test_a_bare_decimal_with_the_digits_of_a_date_stays_ungrounded():
    # macmini review of #1089: "21.7" as a value (no trailing dot) is never a date
    assert g.check("Hodnota bola 21.7 jednotky.", [ROWS]).ungrounded == ["21.7"]
    assert g.check("Hodnota bola 21,7.", [ROWS]).ungrounded == ["21.7"]
    assert "21.7" not in g.pool([ROWS])
