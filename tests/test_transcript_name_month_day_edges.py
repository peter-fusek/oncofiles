"""Edge cases of the month-and-day transcript name rule (#1268, the code of #1263).

Synthetic only: invented speakers and sentences, every date in 2027 or later,
built from the constants below. The main cases are in
``tests/test_transcript_document_type.py``; none of them is repeated here.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from oncofiles.curated import review_codes, transcript
from oncofiles.curated.contract import Contract, parse_contract

README = (Path(__file__).parent / "fixtures" / "curated" / "README_oncology.md").read_text(
    encoding="utf-8"
)
FOLDER = "transcript — prepisy návštev"
README_T = README.replace(
    "| `other — ostatné` |",
    f"| `{FOLDER}` | `Transcript` | Visit transcripts |\n| `other — ostatné` |",
)


@pytest.fixture(autouse=True)
def _no_file_day_fallback(monkeypatch):
    """These tests pin the rules before the last-resort file day (2026-12-17);
    ``tests/test_transcript_date_stamp_file_day.py`` covers that rule."""
    from oncofiles import config as _config

    monkeypatch.setattr(_config, "TRANSCRIPT_FILE_DAY", False)


WINDOW = timedelta(days=transcript.NAME_MD_MAX_AGE_DAYS)
ONE_DAY = timedelta(days=1)
LEAP_DAY = date.fromisoformat("2028-02-29")
LEAP_YEAR = LEAP_DAY.year
BEFORE_LEAP, AFTER_LEAP = LEAP_YEAR - 1, LEAP_YEAR + 1
VISIT = date.fromisoformat("2033-05-17")  # as a pair only month-day is a real day
SEEN = VISIT + 3 * ONE_DAY  # the file's own day
TODAY = SEEN + 42 * ONE_DAY
PAIR = f"{VISIT.month:02d}-{VISIT.day:02d}"
FILE_CLOCK = time(hour=9, minute=20)
STAMPS = ("0:00:00", "0:00:20", "0:00:40")
SAID = ("Dobrý deň, posaďte sa.", "Ďakujem, cítim sa lepšie.", "Uvidíme sa o mesiac.")


def contract(text: str = README_T) -> Contract:
    return parse_contract(text)


def contract_born_on(day: date) -> Contract:
    """The fixture README with ``day`` as the patient's birth date."""
    [birth] = contract().birth_dates  # YYYYMMDD
    printed = datetime.strptime(birth, "%Y%m%d").strftime("%d.%m.%Y")
    assert printed in README_T
    return contract(README_T.replace(printed, day.strftime("%d.%m.%Y")))


def named(day: date, title: str = "Rozhovor") -> str:
    """A recording app's export name: month and day, then the title."""
    return f"{day.month:02d}-{day.day:02d} {title}.txt"


def file_time(day: date) -> str:
    """A Drive ``modifiedTime`` on that day, in Drive's own form."""
    moment = datetime.combine(day, FILE_CLOCK, tzinfo=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def seconds_of(stamp: str) -> int:
    """The seconds a printed stamp means (``h:mm:ss``, or ``m:ss`` without hours)."""
    *hours, minutes, seconds = (int(part) for part in stamp.split(":"))
    total = timedelta(hours=sum(hours), minutes=minutes, seconds=seconds)
    return int(total.total_seconds())


def talk(first: str | None = None) -> str:
    """A short recording; ``first``: a line above the first speaker."""
    lines = [first, ""] if first else []
    for n, (stamp, said) in enumerate(zip(STAMPS, SAID, strict=True)):
        lines += [f"Speaker {n % 2 + 1} {stamp}", said, ""]
    return "\n".join(lines)


def codes(assessment: transcript.Assessment) -> list[str]:
    return [review_codes.code_of(reason) for reason in assessment.reasons]


def _days_of(year: int):
    day = date(year, 1, 1)
    while day.year == year:
        yield day
        day += ONE_DAY


def test_the_helpers_build_what_they_say():
    assert file_time(SEEN) == f"{SEEN.isoformat()}T09:20:00.000Z"
    assert transcript.is_transcript("rozhovor.txt", talk())
    assert transcript.is_transcript("rozhovor.txt", talk("Dátum neuvedený"))


# ── a leap day in the name ───────────────────────────────────────────────

LEAP_NAMES = [
    f"{LEAP_DAY.month:02d}-{LEAP_DAY.day:02d} Kontrola.txt",  # month-day
    f"{LEAP_DAY.day:02d}-{LEAP_DAY.month:02d} Kontrola.txt",  # day-month
    f"{LEAP_DAY.day:02d}.{LEAP_DAY.month:02d}_kontrola.md",  # with a dot and an underscore
]


@pytest.mark.parametrize("name", LEAP_NAMES)
def test_a_leap_day_name_resolves_only_inside_its_window_in_the_leap_year(name):
    resolved = []
    for seen in _days_of(LEAP_YEAR):
        inside = timedelta(0) <= seen - LEAP_DAY <= WINDOW
        expected = LEAP_DAY.isoformat() if inside else None
        assert transcript.name_month_day(name, seen) == expected, seen
        resolved.append(inside)
    assert sum(resolved) == transcript.NAME_MD_MAX_AGE_DAYS + 1  # the day itself and the window


@pytest.mark.parametrize("name", LEAP_NAMES)
@pytest.mark.parametrize("year", [BEFORE_LEAP, AFTER_LEAP, AFTER_LEAP + 1])
def test_a_leap_day_name_gives_nothing_in_a_year_without_that_day(name, year):
    # also right after the leap year: its day is then ten months back, never "the" day
    assert all(transcript.name_month_day(name, seen) is None for seen in _days_of(year))


def test_assess_keeps_a_leap_day_name_for_review_in_a_year_without_that_day():
    name = LEAP_NAMES[0]
    leap = LEAP_DAY + ONE_DAY  # a file time the day after the leap day
    a = transcript.assess(contract(), name, talk(), today=leap, modified=file_time(leap))
    assert (a.doc_date, a.reasons, a.year_from_file_time) == (LEAP_DAY.isoformat(), (), True)
    seen = leap.replace(year=AFTER_LEAP)  # the same file time a year on: February was shorter
    a = transcript.assess(contract(), name, talk(), today=seen, modified=file_time(seen))
    assert a.doc_date is None and not a.year_from_file_time
    assert codes(a) == ["transcript_no_date"]


# ── what follows the pair ────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "counts"),
    [
        (f"{PAIR} rozhovor.txt", True),  # a space
        (f"{PAIR}_rozhovor.txt", True),  # an underscore
        (f"   {PAIR} rozhovor.txt", True),  # leading spaces before the pair
        (f" {PAIR}_rozhovor.txt", True),
        (f"{PAIR}-rozhovor.txt", False),  # a dash
        (f"{PAIR}.rozhovor.txt", False),  # a dot
        (f"{PAIR}.txt", False),  # the dot of the extension
        (f"{PAIR}r ozhovor.txt", False),  # a letter, then the space
        (f"{PAIR}ž.txt", False),  # a letter with a diacritic
    ],
)
def test_only_a_space_or_an_underscore_may_follow_the_pair(name, counts):
    expected = VISIT.isoformat() if counts else None
    assert transcript.name_month_day(name, SEEN) == expected


# ── the file's own day ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("modified", "expected"),
    [
        (file_time(SEEN), SEEN),  # as Drive writes it: milliseconds and a Z
        (f"{SEEN}T10:15:00Z", SEEN),
        (f"{SEEN}T12:00:00+02:00", SEEN),  # an explicit offset
        (f"{SEEN}T12:00:00-05:00", SEEN),
        (f"{SEEN}T10:15:00", SEEN),  # no time zone
        (f"{SEEN}", SEEN),  # a day without a time
        ("", None),
        (None, None),
        ("yesterday", None),  # garbage
        (SEEN.strftime("%d.%m.%Y"), None),  # a printed date is no file time
        (f"{SEEN}T24:60:00+00:00", None),  # no such time
        ("Z", None),
    ],
)
def test_the_file_day_of_a_modified_time(modified, expected):
    assert transcript._file_day(modified) == expected


# ── assess ───────────────────────────────────────────────────────────────


def test_a_file_time_after_today_counts_as_today():
    visit = TODAY - 3 * ONE_DAY
    wrong_clock = TODAY + 200 * ONE_DAY  # a file time later than today
    # taken as it is, that file time would put the visit too long ago to be sure
    assert transcript.name_month_day(named(visit), wrong_clock) is None
    a = transcript.assess(
        contract(), named(visit), talk(), today=TODAY, modified=file_time(wrong_clock)
    )
    assert (a.doc_date, a.reasons, a.year_from_file_time) == (visit.isoformat(), (), True)
    # exactly what a file time of today gives
    assert a == transcript.assess(
        contract(), named(visit), talk(), today=TODAY, modified=file_time(TODAY)
    )


@pytest.mark.parametrize("number", range(1, 13))
def test_a_pair_of_equal_numbers_is_one_reading_not_two(number):
    same = date(VISIT.year, number, number)  # month and day are the same number
    seen = same + 4 * ONE_DAY
    assert transcript.name_month_day(named(same), seen) == same.isoformat()
    a = transcript.assess(contract(), named(same), talk(), today=seen, modified=file_time(seen))
    assert (a.doc_date, a.reasons, a.year_from_file_time) == (same.isoformat(), (), True)


FIRST_LINE_DAY = date(VISIT.year, 4, 3)
LATER_DAY = TODAY + ONE_DAY


@pytest.mark.parametrize(
    ("name", "first", "doc_date", "code"),
    [
        # a readable date on the first line: that is the date
        (
            named(VISIT),
            f"Dátum: {FIRST_LINE_DAY.day}. {FIRST_LINE_DAY.month}. {FIRST_LINE_DAY.year}",
            FIRST_LINE_DAY.isoformat(),
            None,
        ),
        # ... also when it is then refused: the name is no second chance
        (named(VISIT), f"Date: {LATER_DAY.isoformat()}", None, "future_date"),
        # two dates on the first line are not "no date": the name does not decide
        (
            named(VISIT),
            f"{FIRST_LINE_DAY.isoformat()} a {VISIT.isoformat()}",
            None,
            "transcript_no_date",
        ),
        # a full date later in the name counts the same way
        (
            f"{PAIR} rozhovor {FIRST_LINE_DAY.strftime('%Y%m%d')}.txt",
            None,
            FIRST_LINE_DAY.isoformat(),
            None,
        ),
    ],
)
def test_with_a_readable_date_the_name_rule_is_never_used(monkeypatch, name, first, doc_date, code):
    def never(*args, **kwargs):
        raise AssertionError("the month-and-day name rule must not run")

    monkeypatch.setattr(transcript, "name_month_day", never)
    a = transcript.assess(contract(), name, talk(first), today=TODAY, modified=file_time(SEEN))
    assert a.doc_date == doc_date and not a.year_from_file_time
    assert codes(a) == ([code] if code else [])


def test_without_a_readable_date_the_same_file_does_use_the_name_rule():
    # the control of the test above: same name, same file time, no date line
    a = transcript.assess(contract(), named(VISIT), talk(), today=TODAY, modified=file_time(SEEN))
    assert (a.doc_date, a.reasons, a.year_from_file_time) == (VISIT.isoformat(), (), True)


TWO_WAYS = date(VISIT.year, 6, 7)  # read the other way round: a day a month later
OTHER_WAY = date(VISIT.year, TWO_WAYS.day, TWO_WAYS.month)
BOTH_FIT = OTHER_WAY + 2 * ONE_DAY  # a file day both readings are close enough to


@pytest.mark.parametrize(
    ("born", "name", "seen", "code"),
    [
        (None, named(TWO_WAYS), BOTH_FIT, "transcript_no_date"),  # two fitting readings
        (None, named(VISIT), VISIT + WINDOW + ONE_DAY, "transcript_no_date"),  # too long ago
        (VISIT, named(VISIT), SEEN, "birth_date"),  # the one reading is the birth date
    ],
)
def test_a_refused_or_missing_date_never_carries_the_file_time_flag(born, name, seen, code):
    readme = contract_born_on(born) if born else contract()
    a = transcript.assess(readme, name, talk(), today=seen, modified=file_time(seen))
    assert a.doc_date is None and not a.year_from_file_time
    assert codes(a) == [code]


def test_without_the_folder_and_without_a_date_there_are_two_reasons_and_no_flag():
    seen = VISIT + WINDOW + ONE_DAY  # the name's day is too long ago to be sure
    a = transcript.assess(
        contract(README), named(VISIT), talk(), today=seen, modified=file_time(seen)
    )
    assert a.doc_type == "Other" and a.doc_date is None and not a.year_from_file_time
    assert codes(a) == ["transcript_no_folder", "transcript_no_date"]


def test_the_two_readings_of_the_ambiguous_pair_do_each_fit():
    # the precondition of the first case above
    assert BOTH_FIT - TWO_WAYS <= WINDOW and BOTH_FIT - OTHER_WAY <= WINDOW
    assert transcript.name_month_day(named(TWO_WAYS), BOTH_FIT) is None
    # a file day only one of them is close enough to settles it
    assert transcript.name_month_day(named(TWO_WAYS), TWO_WAYS + ONE_DAY) == TWO_WAYS.isoformat()


# ── marker lines: the time first or the speaker first ────────────────────


@pytest.mark.parametrize("stamp", ["0:00:07", "1:02:03", "0:59:59", "10:00:00", "12:05", "0:00"])
def test_both_forms_of_a_marker_line_give_the_same_seconds(stamp):
    seconds = seconds_of(stamp)
    time_first = transcript.markers(f"{stamp} Speaker 2")
    speaker_first = transcript.markers(f"Speaker 2 {stamp}")
    assert time_first == speaker_first == [seconds]
    bom = chr(0xFEFF)  # a byte-order mark, spaces around and another case
    assert transcript.markers(f"{bom}  {stamp} speaker 12  ") == [seconds]


def test_the_seconds_of_a_stamp_are_hours_minutes_and_seconds():
    hour, minute = timedelta(hours=1).seconds, timedelta(minutes=1).seconds
    assert seconds_of("1:02:03") == hour + 2 * minute + 3
    assert seconds_of("12:05") == 12 * minute + 5
    assert seconds_of("01:02:03") == seconds_of("1:02:03")  # a padded hour is the same time
    assert transcript.markers("01:02:03 Speaker 1") == transcript.markers("1:02:03 Speaker 1")


@pytest.mark.parametrize("stamp", ["0:61:00", "0:00:60", "5:60"])
def test_an_impossible_time_is_no_marker_in_either_form(stamp):
    assert transcript.markers(f"{stamp} Speaker 1") == []
    assert transcript.markers(f"Speaker 1 {stamp}") == []


def _mixed(*stamps: str) -> tuple[str, list[int]]:
    """A recording whose marker lines alternate between the two forms (the
    time first on the first line); its text and the seconds in text order."""
    lines = []
    for n, (stamp, said) in enumerate(zip(stamps, SAID, strict=True)):
        who = f"Speaker {n % 2 + 1}"
        lines += [f"{who} {stamp}" if n % 2 else f"{stamp} {who}", said, ""]
    return "\n".join(lines), [seconds_of(stamp) for stamp in stamps]


def test_mixed_forms_in_one_file_must_still_be_in_order():
    text, seconds = _mixed("0:00:00", "0:00:15", "0:01:10")
    assert transcript.markers(text) == seconds == sorted(seconds)
    assert transcript.is_transcript("rozhovor.txt", text)

    back, seconds = _mixed("0:00:05", "0:00:02", "0:00:30")  # the second line goes back
    assert transcript.markers(back) == seconds != sorted(seconds)
    assert not transcript.is_transcript("rozhovor.txt", back)

    late, seconds = _mixed("0:01:01", "0:01:15", "0:01:40")  # a time-first start past a minute
    assert transcript.markers(late) == seconds == sorted(seconds)
    assert seconds[0] > transcript.FIRST_MARKER_MAX_S
    assert not transcript.is_transcript("rozhovor.txt", late)
