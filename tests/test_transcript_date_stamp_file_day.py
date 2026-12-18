"""Transcript dates from a recorder's export stamp and, as a last resort, the
file's own day (maintainer decision 2026-12-17, "deň nahrávky").

Production finding: a name made of a street, a house number glued by a dash
to the recorder's month-day, a clock time and two words was held with a
far-future "date" read from the house number. Synthetic only: invented
street, speakers and dates (2031+).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from oncofiles import config
from oncofiles.curated import review_codes, transcript
from oncofiles.curated.runner import (
    DATE_HOLD_CODES,
    date_hold,
    probe,
    text_review_key,
    text_review_parked,
)
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import INBOX
from tests.test_transcript_document_type import (
    FOLDER,
    NOW,
    Model,
    _drive,
    _run,
    contract,
    talk,
)

TODAY = NOW.date()
VISIT = TODAY - timedelta(days=5)  # the recording day
MD = f"{VISIT.month:02d}-{VISIT.day:02d}"
# a house number glued to the recorder's month-day, then the clock time
GLUED = f"Lipova 7130-10-{MD} 18_32_10 konzultacia-onkologia.txt"
UPLOADED = f"{(VISIT + timedelta(days=1)).isoformat()}T14:38:00.896Z"
PID = PRIMARY_TEST_UUID


def codes(a: transcript.Assessment) -> list[str]:
    return [review_codes.code_of(r) for r in a.reasons]


# ── the name rules ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        GLUED,
        "Lipova 7130-10-12.txt",  # a year outside NAME_YEARS
        "x 2031-12-02-07 y.txt",  # a further dash-digit group after the date
        "x 4-2031-12-02 y.txt",  # a digit-dash group before it
        "x 20311202.5 y.txt",  # a dot-digit group after the compact form
    ],
)
def test_a_glued_or_implausible_number_is_no_name_date(name):
    assert transcript.filename_dates(name) == set()


@pytest.mark.parametrize(
    "name",
    ["nahravka 2031-12-02.txt", "20311202 nahravka.txt", "2031-12-02_18-32 nahravka.txt"],
)
def test_a_real_name_date_still_counts(name):
    assert transcript.filename_dates(name) == {"2031-12-02"}


def test_the_recorder_stamp_gives_the_recording_day():
    a = transcript.assess(contract(), GLUED, talk(), today=TODAY, modified=UPLOADED)
    assert a.doc_date == VISIT.isoformat() and a.reasons == ()
    assert a.year_from_file_time and not a.day_from_file_time


@pytest.mark.parametrize(
    "name",
    [
        f"x {MD} 25_32_10 y.txt",  # no real time
        f"x {MD} 18_32_10 a {MD} 19_00_00 b.txt",  # two stamps: never a pick
    ],
)
def test_a_stamp_without_a_real_single_time_is_no_stamp(name):
    not_after = date.fromisoformat(UPLOADED[:10])
    assert transcript.name_stamp_day(name, not_after) is None


def test_a_stamp_outside_the_window_is_no_stamp():
    old = (VISIT - timedelta(days=transcript.NAME_MD_MAX_AGE_DAYS + 5)).strftime("%m-%d")
    late = date.fromisoformat(UPLOADED[:10])
    assert transcript.name_stamp_day(f"x {old} 18_32_10 y.txt", late) is None


# ── the last resort: the file's own day ─────────────────────────────────


def test_no_date_anywhere_takes_the_file_day_in_bratislava():
    # 23:30 UTC in winter is the next calendar day in Europe/Bratislava
    late = f"{VISIT.isoformat()}T23:30:00Z"
    a = transcript.assess(contract(), "nahravka.txt", talk(), today=TODAY, modified=late)
    assert a.doc_date == (VISIT + timedelta(days=1)).isoformat() and a.reasons == ()
    assert a.day_from_file_time and not a.year_from_file_time
    cls = transcript.classify(contract(), {}, talk(), doc_date=a.doc_date, day_from_file_time=True)
    assert transcript.FILE_DAY_FLAG in cls.flags and not cls.review_needed


def test_the_file_day_is_never_later_than_today_and_needs_a_time():
    future = f"{(TODAY + timedelta(days=2)).isoformat()}T10:00:00Z"
    for modified in (future, "", None, "yesterday"):
        a = transcript.assess(contract(), "nahravka.txt", talk(), today=TODAY, modified=modified)
        assert a.doc_date is None and codes(a) == ["transcript_no_date"]


def test_the_file_day_never_overrides_a_printed_date_or_a_conflict():
    printed = transcript.assess(
        contract(), "nahravka 2031-12-02.txt", talk(), today=TODAY, modified=UPLOADED
    )
    assert printed.doc_date == "2031-12-02" and not printed.day_from_file_time
    two = transcript.assess(
        contract(), "a 2031-12-02 b 2031-12-03.txt", talk(), today=TODAY, modified=UPLOADED
    )
    assert two.doc_date is None and codes(two) == ["transcript_no_date"]


def test_the_off_switch_keeps_the_old_hold(monkeypatch):
    monkeypatch.setattr(config, "TRANSCRIPT_FILE_DAY", False)
    a = transcript.assess(contract(), "nahravka.txt", talk(), today=TODAY, modified=UPLOADED)
    assert a.doc_date is None and codes(a) == ["transcript_no_date"]


# ── files held before this change are read again once ──────────────────


def test_date_hold_only_when_every_reason_is_a_date_reason():
    assert date_hold(["date 7130-10-12 is in the future"])
    assert date_hold([transcript.NO_DATE_NOTE])
    assert not date_hold([transcript.NO_DATE_NOTE, transcript.NO_FOLDER_NOTE])
    assert not date_hold([]) and not date_hold(None)
    assert DATE_HOLD_CODES <= review_codes.KNOWN_CODES


def _held(source_id: str, modified: str, name: str, rule=None) -> dict:
    entry = {
        "source": name,
        "result": "review_needed",
        "reasons": ["date 7130-10-12 is in the future"],
        "text_source": {"id": source_id, "modified": modified},
    }
    if rule is not None:
        entry["date_rule"] = rule
    return {"documents": [entry]}


def test_an_old_date_hold_is_lifted_and_a_current_one_stays_parked():
    d = _drive()
    src = d.add(GLUED, d.folder[INBOX], talk().encode(), modified=UPLOADED)
    item = next(i for i in d.list_children(d.folder[INBOX]) if i.id == src)
    tool._text_reviews.pop(PID, None)
    tool._remember_text_reviews(PID, _held(src, UPLOADED, GLUED))  # before the versions
    old = frozenset(tool._text_reviews[PID])
    assert old == {text_review_key(src, UPLOADED, GLUED, date_rule_held=1)}
    assert not text_review_parked(old, item, contract())
    tool._text_reviews.pop(PID, None)
    tool._remember_text_reviews(PID, _held(src, UPLOADED, GLUED, transcript.DATE_RULE_VERSION))
    current = frozenset(tool._text_reviews[PID])
    assert text_review_parked(current, item, contract())
    tool._text_reviews.pop(PID, None)


def test_the_held_production_shape_is_filed_on_the_next_run():
    d = _drive()
    src = d.add(GLUED, d.folder[INBOX], talk().encode(), modified=UPLOADED)
    tool._text_reviews.pop(PID, None)
    tool._remember_text_reviews(PID, _held(src, UPLOADED, GLUED))
    reviewed = frozenset(tool._text_reviews[PID])
    tool._text_reviews.pop(PID, None)
    assert src in probe(d, d.root, now=NOW, reviewed_text=reviewed).pending
    report = _run(d, Model(), reviewed_text=reviewed)
    [doc] = report.documents
    assert doc["result"] == "filed", doc.get("reasons")
    assert doc["to"].startswith(f"{FOLDER}/{VISIT.isoformat().replace('-', '')}")
    assert d.items[src]["parent"] == d.folder[FOLDER]


def test_a_new_date_hold_records_the_rule_version(monkeypatch):
    monkeypatch.setattr(config, "TRANSCRIPT_FILE_DAY", False)
    d = _drive()
    d.add("nahravka.txt", d.folder[INBOX], talk().encode(), modified=UPLOADED)
    [doc] = _run(d, Model()).documents
    assert doc["result"] == "review_needed"
    assert doc["date_rule"] == transcript.DATE_RULE_VERSION


def test_the_fixture_dates_are_synthetic():
    assert VISIT.year >= 2027 and datetime.fromisoformat(UPLOADED[:10]).year >= 2027
