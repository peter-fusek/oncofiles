"""The reviewed-text key, and probe and run agreeing on it (#1269, the code of #1265).

A text source has no sidecar, so "already sent to review" lives in a memory
keyed by ``runner.text_review_key`` and filled from run reports
(``tools.curated._remember_text_reviews`` / ``reviewed_text_sources``).

Synthetic only: an invented note without a date on the in-memory Drive of
``tests/test_curated_runner.py``, invented ids, file times in 2032.
"""

from __future__ import annotations

import unicodedata
from datetime import UTC, date, datetime, time, timedelta

import pytest

from oncofiles.curated.runner import RunOptions, RunReport, probe, run_curated, text_review_key
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import INBOX, FakeDrive, fake_extract

PID = PRIMARY_TEST_UUID
OTHER_PID = "another-patient"
FILE, FILE_B, FILE_C, FILE_D, FILE_E, FILE_X = (f"file-{letter}" for letter in "abcdex")
NOW = datetime.combine(date.fromisoformat("2032-04-06"), time(hour=6), tzinfo=UTC)
SEEN = (NOW - timedelta(days=4)).isoformat().replace("+00:00", "Z")  # Drive modifiedTime
LATER = (NOW - timedelta(days=3)).isoformat().replace("+00:00", "Z")
NAME = "poznámka z návštevy.txt"
NFC, NFD = (unicodedata.normalize(form, NAME) for form in ("NFC", "NFD"))
RENAMED = f"{(NOW - timedelta(days=4)).strftime('%Y%m%d')} {NFC}"
NOTE = "Poznámky z rozhovoru s lekárkou, bez dátumu.\nĎalší termín podľa výsledkov.\n".encode()


# ── the key ──────────────────────────────────────────────────────────────


def test_a_name_in_nfc_and_in_nfd_is_one_key():
    assert NFC != NFD  # the two spellings really are different strings
    assert text_review_key(FILE, SEEN, NFD) == text_review_key(FILE, SEEN, NFC)
    assert len({text_review_key(FILE, SEEN, NFD), text_review_key(FILE, SEEN, NFC)}) == 1


def test_no_name_and_an_empty_name_are_one_key():
    assert text_review_key(FILE, SEEN, None) == text_review_key(FILE, SEEN, "")
    assert text_review_key(FILE, SEEN, None) != text_review_key(FILE, SEEN, NFC)


@pytest.mark.parametrize(
    "other",
    [(FILE_B, SEEN, NFC), (FILE, LATER, NFC), (FILE, None, NFC), (FILE, SEEN, RENAMED)],
    ids=["another id", "another file time", "no file time", "another name"],
)
def test_another_id_file_time_or_name_is_another_key(other):
    assert text_review_key(*other) != text_review_key(FILE, SEEN, NFC)


# ── what a report leaves in the memory ───────────────────────────────────


def held(source: str = NFC, file_id: str = FILE, modified: str = SEEN) -> dict:
    """A report entry of a text source the run kept for review."""
    return {
        "source": source,
        "result": "review_needed",
        "stays_in": INBOX,
        "reasons": ["no valid clinical date"],
        "text_source": {"id": file_id, "modified": modified},
    }


def test_only_held_entries_with_a_text_source_are_remembered():
    report = {
        "documents": [
            held(),
            {**held("b.txt", FILE_B), "result": "filed"},  # a text source that was filed
            {**held("c.txt", FILE_C), "result": "skipped"},
            {"source": "sken.pdf", "result": "review_needed"},  # held by its sidecar instead
            {**held("d.md", FILE_D), "text_source": None},
            {**held("e.txt", FILE_E), "text_source": {}},
        ]
    }
    tool._remember_text_reviews(PID, report)
    assert tool._text_reviews == {PID: {text_review_key(FILE, SEEN, NFC)}}


def test_the_memory_is_kept_per_patient_and_grows_with_every_report():
    tool._remember_text_reviews(PID, {"documents": [held()]})
    tool._remember_text_reviews(OTHER_PID, {"documents": [held("x.txt", FILE_X)]})
    tool._remember_text_reviews(PID, {"documents": [held(RENAMED), held()]})
    assert tool._text_reviews[PID] == {
        text_review_key(FILE, SEEN, NFC),
        text_review_key(FILE, SEEN, RENAMED),
    }
    assert tool._text_reviews[OTHER_PID] == {text_review_key(FILE_X, SEEN, "x.txt")}


@pytest.mark.parametrize(
    "report",
    [None, {}, {"status": "aborted", "message": "crashed (RuntimeError)"}, {"documents": []}],
    ids=["no report", "an empty report", "a crashed run's report", "no documents"],
)
def test_a_report_without_documents_leaves_nothing_and_does_not_raise(report):
    tool._remember_text_reviews(PID, report)
    assert not tool._text_reviews.get(PID)


def test_an_entry_without_a_source_name_is_remembered_under_the_empty_name():
    entry = held()
    del entry["source"]
    tool._remember_text_reviews(PID, {"documents": [entry]})
    assert tool._text_reviews[PID] == {text_review_key(FILE, SEEN, None)}
    assert tool._text_reviews[PID] == {text_review_key(FILE, SEEN, "")}


# ── probe and run agree ──────────────────────────────────────────────────


def propose_undated(contract, text) -> dict:
    """A classifier that finds no date: the note goes to review."""
    return {"doc_type": "Report", "doc_date": None, "institution": "NOU", "confidence": 0.9}


def run(d: FakeDrive, **opts) -> RunReport:
    o = RunOptions(now=NOW, run_id="review-key-test", **{"dry_run": False, **opts})
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=propose_undated)


def drive_with_note() -> tuple[FakeDrive, str]:
    """A curated folder with one text note in the inbox, named in NFD as a
    Mac hands it over; the note's Drive id comes back too."""
    d = FakeDrive()
    return d, d.add(NFD, d.folder[INBOX], NOTE, modified=SEEN)


async def look_and_run(db, d: FakeDrive):
    """One round as the tool does it: the probe and the next real run get the
    same memory, and the run's report is remembered afterwards."""
    reviewed = await tool.reviewed_text_sources(db, PID)
    seen = probe(d, d.root, now=NOW, reviewed_text=reviewed)
    report = run(d, reviewed_text=reviewed)
    assert report.status == "ok", report.message
    tool._remember_text_reviews(PID, report.to_dict())
    return seen, report


async def held_note(db) -> tuple[FakeDrive, str]:
    """``drive_with_note`` after the real run that sent the note to review."""
    d, fid = drive_with_note()
    seen, first = await look_and_run(db, d)
    assert seen.pending == {fid: f"{INBOX}/{NFD}"}  # new work the first time
    [doc] = first.documents
    assert doc["result"] == "review_needed" and doc["stays_in"] == INBOX
    assert doc["text_source"] == {"id": fid, "modified": SEEN}
    return d, fid


CHANGES = {
    # what happened to the held file since: (its new name, its new file time, new work?)
    "unchanged": (None, None, False),
    "only the unicode form of the name changed": (NFC, None, False),
    "renamed": (RENAMED, None, True),  # Drive keeps modifiedTime on a rename
    "same name, a new file time": (None, LATER, True),
    "renamed and a new file time": (RENAMED, LATER, True),
}


@pytest.mark.parametrize(("name", "modified", "is_work"), CHANGES.values(), ids=list(CHANGES))
async def test_probe_and_run_agree_on_a_held_text_note(db, name, modified, is_work):
    d, fid = await held_note(db)
    if name:
        d.items[fid]["name"] = name
    if modified:
        d.items[fid]["modified"] = modified
    name, modified = d.items[fid]["name"], d.items[fid]["modified"]
    label = f"{INBOX}/{name}"

    seen, report = await look_and_run(db, d)
    assert seen.pending == ({fid: label} if is_work else {})
    assert [(e.id, e.review) for e in seen.inbox] == [(fid, not is_work)]  # the dashboard row
    assert report.awaiting_review == ([] if is_work else [label])
    assert [x["source"] for x in report.documents] == ([name] if is_work else [])
    if is_work:  # looked at again, and held under what it is now
        [doc] = report.documents
        assert doc["result"] == "review_needed"
        assert doc["text_source"] == {"id": fid, "modified": modified}

    # either way it waits for a person now: the next round has nothing to do
    seen, report = await look_and_run(db, d)
    assert seen.pending == {} and [e.review for e in seen.inbox] == [True]
    assert report.documents == [] and report.awaiting_review == [label]
    assert d.items[fid]["parent"] == d.folder[INBOX] and d.items[fid]["content"] == NOTE


# ── the memory after a restart: seeded from stored reports ───────────────


async def store_run(db, report: dict, *, dry_run: bool) -> None:
    row = await db.insert_curated_run(patient_id=PID, dry_run=dry_run, trigger="auto")
    await db.finish_curated_run(row, patient_id=PID, status="ok", message="", report=report)


async def test_a_real_runs_stored_report_brings_the_memory_back(db):
    d, fid = drive_with_note()
    first = run(d)
    await store_run(db, first.to_dict(), dry_run=False)
    # a new process: nothing was remembered in memory, the report is read back
    reviewed = await tool.reviewed_text_sources(db, PID)
    assert reviewed == frozenset({text_review_key(fid, SEEN, NFC)})  # from the NFD name
    assert probe(d, d.root, now=NOW, reviewed_text=reviewed).pending == {}
    again = run(d, reviewed_text=reviewed)
    assert again.documents == [] and again.awaiting_review == [f"{INBOX}/{NFD}"]


async def test_a_dry_runs_report_never_seeds_the_memory(db):
    d, fid = drive_with_note()
    preview = run(d, dry_run=True)
    [doc] = preview.documents  # the plan names the file exactly as a real run would
    assert doc["result"] == "review_needed" and doc["text_source"]["id"] == fid
    assert d.writes == []
    await store_run(db, preview.to_dict(), dry_run=True)
    reviewed = await tool.reviewed_text_sources(db, PID)
    assert reviewed == frozenset()
    # so the note is still work, and the real run after the preview looks at it
    assert probe(d, d.root, now=NOW, reviewed_text=reviewed).pending == {fid: f"{INBOX}/{NFD}"}
    real = run(d, reviewed_text=reviewed)
    assert [x["source"] for x in real.documents] == [NFD] and real.awaiting_review == []


async def test_only_the_real_runs_among_the_stored_rows_seed_the_memory(db):
    await store_run(db, {"documents": [held("a.txt", FILE)]}, dry_run=True)
    await store_run(db, {"documents": [held("b.txt", FILE_B)]}, dry_run=False)
    await store_run(db, {"documents": [held("c.txt", FILE_C)]}, dry_run=True)
    assert await tool.reviewed_text_sources(db, PID) == frozenset(
        {text_review_key(FILE_B, SEEN, "b.txt")}
    )
