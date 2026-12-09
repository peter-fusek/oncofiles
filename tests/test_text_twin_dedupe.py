"""Duplicates go to the quarantine first, and a text source with the same text
is a duplicate (maintainer request 2026-12-09).

Synthetic only: invented speakers, lines and dates (2031).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from oncofiles.curated import text_twin, transcript
from oncofiles.curated.runner import (
    MATCH_TEXT,
    RunOptions,
    probe,
    run_curated,
    text_review_key,
)
from tests.test_curated_runner import DUPS, GOOD, INBOX, LABS, REPORT, FakeDrive, fake_extract

NOW = datetime(2032, 1, 15, 6, 30, tzinfo=UTC)
LONGER_AGO, RECENTLY = 9, 8  # days before NOW two files of one batch were uploaded
VISIT = "14.03.2031"
SAID = (
    f"Dobrý deň, dnes je {VISIT}, ako sa cítite?",
    "Lepšie, ďakujem, únava ustúpila.",
    "Kontrola znova o mesiac, výsledky prineste so sebou.",
)
FILED_NAME = "20310314-JanaNovakova-NOU-Labs-Kovacova-OKB.txt"


def export(order: str, *, shift: int = 0, crlf: bool = False, bom: bool = False) -> bytes:
    """One recording exported two ways: ``speaker`` first or ``time`` first,
    times ``shift`` seconds apart."""
    lines: list[str] = []
    for n, said in enumerate(SAID):
        stamp = f"00:00:{12 * n + shift:02d}"
        who = f"Speaker {n % 2 + 1}"
        lines += [f"{who} {stamp}" if order == "speaker" else f"{stamp} {who}", said, ""]
    text = ("\r\n" if crlf else "\n").join(lines)
    return ((chr(0xFEFF) if bom else "") + text).encode()


def propose(contract, text):
    return {**GOOD, "doc_date": "2031-03-14"}


def never(contract, text):
    raise AssertionError("a duplicate must not reach the model")


def run(d, propose_fn=never, **opts):
    o = RunOptions(now=NOW, run_id="twin-test", **{"dry_run": False, **opts})
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=propose_fn)


def filed_drive() -> tuple[FakeDrive, str]:
    d = FakeDrive()
    survivor = d.add(FILED_NAME, d.folder[LABS], export("speaker"))
    return d, survivor


# ── the fingerprint ──────────────────────────────────────────────────────


def test_two_exports_of_one_recording_have_one_fingerprint():
    base = text_twin.fingerprint(export("speaker"))
    assert base and len(base) == 64
    assert text_twin.fingerprint(export("time")) == base  # the line written the other way
    assert text_twin.fingerprint(export("time", shift=1)) == base  # times a second apart
    assert text_twin.fingerprint(export("speaker", crlf=True, bom=True)) == base
    spaced = export("speaker").replace(b"ako sa", b"ako  sa \t").replace(b"\n", b"  \n")
    assert text_twin.fingerprint(spaced) == base


def test_other_words_are_another_text():
    base = text_twin.fingerprint(export("speaker"))
    assert text_twin.fingerprint(export("speaker").replace(b"mesiac", b"rok")) != base
    assert text_twin.fingerprint(export("speaker").upper()) != base  # case is content
    swapped = export("speaker").replace(b"Speaker 2", b"Speaker 3")  # another speaker
    assert text_twin.fingerprint(swapped) != base


def test_nothing_to_compare_gives_no_fingerprint():
    assert text_twin.fingerprint(b"") is None
    assert text_twin.fingerprint(b" \n\t\r\n") is None
    assert text_twin.fingerprint(None) is None
    assert text_twin.fingerprint(b"a" * (text_twin.MAX_BYTES + 1)) is None


def test_canonical_marker_is_only_for_speaker_lines():
    assert transcript.canonical_marker("Speaker 2 00:01:15") == "speaker 2"
    assert transcript.canonical_marker("00:01:15 speaker 02") == "speaker 2"
    assert transcript.canonical_marker("00:01:60 Speaker 2") == "speaker 2"  # a rounding artefact
    for line in ("Speaker 2 00:01:15 dobre", "00:01:15", "Speaker 2", "[00:15] Dobrý deň", ""):
        assert transcript.canonical_marker(line) is None


def test_size_close_only_filters_what_cannot_match():
    assert text_twin.size_close(1000, 1080) and text_twin.size_close(1000, 950)
    assert not text_twin.size_close(1000, 1300)
    assert text_twin.size_close(10, 60)  # tiny files: the byte slack
    assert text_twin.size_close(0, 5000)  # unknown size is compared


# ── the run ──────────────────────────────────────────────────────────────


SAME, LATER, LATEST = range(3)  # seconds the second export's times are shifted by


@pytest.mark.parametrize("variant", [("time", SAME), ("time", LATER), ("speaker", LATEST)])
def test_a_second_export_of_a_filed_text_goes_to_the_duplicates(variant):
    order, shift = variant
    d, survivor = filed_drive()
    src = d.add("12-02 Kontrola-transcript.txt", d.folder[INBOX], export(order, shift=shift))
    r = run(d)
    assert r.status == "ok", r.message
    [doc] = r.documents
    assert doc["result"] == "quarantined" and doc["match"] == MATCH_TEXT
    assert doc["survivor"] == f"{LABS}/{FILED_NAME}"
    assert d.items[src]["parent"] == d.folder[DUPS]
    assert d.items[survivor]["parent"] == d.folder[LABS]  # the filed one is untouched
    journal = [
        json.loads(line)
        for line in d.items[d.find(d.root, "_actions.jsonl")]["content"].decode().splitlines()
    ]
    [act] = [a for a in journal if a.get("action") == "quarantine_duplicate"]
    assert act["match"] == MATCH_TEXT and act["undo"]["op"] == "move"
    changelog = d.items[d.find(d.root, "_changelog.md")]["content"].decode()
    assert "same text as" in changelog


def test_a_copy_already_left_for_review_is_still_a_duplicate():
    d, _ = filed_drive()
    src = d.add("kontrola-transcript.txt", d.folder[INBOX], export("time", shift=1))
    item = d._item(src)
    parked = frozenset({text_review_key(item.id, item.modified, item.name)})
    r = run(d, reviewed_text=parked)
    [doc] = r.documents
    assert doc["result"] == "quarantined" and r.awaiting_review == []
    assert d.items[src]["parent"] == d.folder[DUPS]


def test_the_dry_run_plans_the_move_and_writes_nothing():
    d, _ = filed_drive()
    src = d.add("kontrola-transcript.txt", d.folder[INBOX], export("time"))
    r = run(d, dry_run=True)
    [doc] = r.documents
    assert doc["result"] == "quarantined" and doc["match"] == MATCH_TEXT
    assert d.items[src]["parent"] == d.folder[INBOX]


def test_another_text_of_the_same_size_is_processed_normally():
    d, _ = filed_drive()
    other = export("time").replace(b"mesiac", "týždeň".encode()[:6])
    src = d.add("ina-navsteva.txt", d.folder[INBOX], other)
    r = run(d, propose_fn=propose)
    [doc] = r.documents
    assert doc["result"] != "quarantined"
    assert d.items[src]["parent"] != d.folder[DUPS]


def test_a_text_sidecar_or_a_file_outside_the_filed_folders_is_no_survivor():
    d = FakeDrive()
    # the same text only as a sidecar of a filed scan, and as a file in the logs
    d.add("20310314-JanaNovakova-NOU-Labs-Kovacova-OKB.pdf", d.folder[LABS], b"scan")
    d.add("20310314-JanaNovakova-NOU-Labs-Kovacova-OKB.pdf.md", d.folder[LABS], export("speaker"))
    src = d.add("kontrola.txt", d.folder[INBOX], export("time"))
    r = run(d, propose_fn=propose)
    assert all(x["result"] != "quarantined" for x in r.documents)
    assert d.items[src]["parent"] != d.folder[DUPS]


def test_the_same_note_saved_twice_in_one_batch_is_filed_once():
    d = FakeDrive()
    note = f"Laboratórny nález\nDátum: {VISIT}\nKontrola o mesiac.\n"
    again = (chr(0xFEFF) + note.replace("\n", "  \r\n")).encode()  # another editor saved it
    earlier, later = ((NOW - timedelta(days=n)).isoformat() for n in (LONGER_AGO, RECENTLY))
    first = d.add("a.txt", d.folder[INBOX], note.encode(), modified=earlier)
    second = d.add("b.txt", d.folder[INBOX], again, modified=later)
    r = run(d, propose_fn=propose)
    results = {x["source"]: x["result"] for x in r.documents}
    assert results == {"a.txt": "filed", "b.txt": "quarantined"}
    assert d.items[first]["parent"] == d.folder[LABS]
    assert d.items[second]["parent"] == d.folder[DUPS]


def test_an_exact_copy_held_by_its_sidecar_is_quarantined_with_it():
    d = FakeDrive()
    scan = b"SCAN BYTES OF ONE REPORT"
    d.add("20310314-JanaNovakova-NOU-Report-Kovacova-OKB.pdf", d.folder[REPORT], scan)
    src = d.add("scan_007.pdf", d.folder[INBOX], scan)
    held = '---\nreview_needed: true\nreview_reasons: ["no valid clinical date"]\n---\n\ntext\n'
    side = d.add("scan_007.pdf.md", d.folder[INBOX], held.encode())
    assert probe(d, d.root, now=NOW).pending  # a held copy is work for the next run
    r = run(d)
    [doc] = r.documents
    assert doc["result"] == "quarantined" and "match" not in doc  # the same bytes, as before
    assert r.awaiting_review == []
    assert d.items[src]["parent"] == d.folder[DUPS] == d.items[side]["parent"]


def test_a_held_file_that_is_no_copy_still_waits():
    d = FakeDrive()
    src = d.add("scan_008.pdf", d.folder[INBOX], b"ANOTHER SCAN")
    held = '---\nreview_needed: true\nreview_reasons: ["no valid clinical date"]\n---\n\ntext\n'
    d.add("scan_008.pdf.md", d.folder[INBOX], held.encode())
    assert probe(d, d.root, now=NOW).pending == {}
    r = run(d)
    assert r.documents == [] and len(r.awaiting_review) == 1
    assert d.items[src]["parent"] == d.folder[INBOX]


def test_a_held_text_twin_is_work_for_the_next_run():
    # continuous mode only runs on pending work: a text twin parked for review
    # must count, or it would wait for the nightly sweep
    d, _ = filed_drive()
    src = d.add("kontrola-transcript.txt", d.folder[INBOX], export("time", shift=1))
    item = d._item(src)
    parked = frozenset({text_review_key(item.id, item.modified, item.name)})
    pending = probe(d, d.root, now=NOW, reviewed_text=parked).pending
    assert pending[src].endswith("(duplicate)")


def test_a_held_text_that_is_no_twin_is_not_work():
    d, _ = filed_drive()
    other = export("time").replace(b"mesiac", b"rok")
    src = d.add("ina.txt", d.folder[INBOX], other)
    item = d._item(src)
    parked = frozenset({text_review_key(item.id, item.modified, item.name)})
    assert src not in probe(d, d.root, now=NOW, reviewed_text=parked).pending
