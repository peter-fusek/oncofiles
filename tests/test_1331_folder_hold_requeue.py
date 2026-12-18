"""A text source held only for a missing README §2 folder is re-queued once the
README has that folder (#1331).

A text source has no sidecar, so "already sent to review" lives in the
reviewed-text memory (``runner.text_review_key``). Before #1331 that key was
(id, modifiedTime, name) only, so a transcript held for ``transcript_no_folder``
stayed parked after the maintainer added the Transcript row, until the file
was renamed or re-uploaded. Now such a hold keys on the DocumentTypes it waits
for and ``runner.text_review_parked`` lifts it when the CURRENT contract has
them; any other hold (and an unrelated README change) is unchanged.

Synthetic only: the invented README and transcript of
``tests/test_transcript_document_type.py`` (dates 2031+), invented ids.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import review_codes, transcript, video
from oncofiles.curated.runner import (
    folder_hold_types,
    probe,
    text_review_key,
    text_review_parked,
)
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import INBOX
from tests.test_transcript_document_type import (
    FILED,
    FOLDER,
    NOW,
    README_T,
    VISIT_COMPACT,
    Model,
    _drive,
    _run,
    contract,
    talk,
)


@pytest.fixture(autouse=True)
def _no_file_day_fallback(monkeypatch):
    """These tests pin the rules before the last-resort file day (2026-12-17);
    ``tests/test_transcript_date_stamp_file_day.py`` covers that rule."""
    from oncofiles import config as _config

    monkeypatch.setattr(_config, "TRANSCRIPT_FILE_DAY", False)


PID = PRIMARY_TEST_UUID


def _memory(report) -> frozenset:
    tool._remember_text_reviews(PID, report.to_dict())
    return frozenset(tool._text_reviews[PID])


def _add_transcript_folder(d) -> None:
    d.items[d.find(d.root, "README.md")]["content"] = README_T.encode()
    d.folder[FOLDER] = d.add(FOLDER, d.root, folder=True)


def _touch_readme_elsewhere(d) -> None:
    """A README change outside §2 (an extra line at the end)."""
    rid = d.find(d.root, "README.md")
    d.items[rid]["content"] = d.items[rid]["content"] + b"\nPoznamka na koniec.\n"


# ── the rule ─────────────────────────────────────────────────────────────


def test_folder_hold_types_only_when_every_reason_is_a_folder_hold():
    assert folder_hold_types([transcript.NO_FOLDER_NOTE]) == frozenset({"Transcript"})
    assert folder_hold_types(["transcript_no_folder"]) == frozenset({"Transcript"})
    assert folder_hold_types([video.NO_FOLDER_NOTE]) == frozenset({"Video"})
    assert folder_hold_types([transcript.NO_FOLDER_NOTE, transcript.NO_DATE_NOTE]) is None
    assert folder_hold_types([transcript.NO_DATE_NOTE]) is None
    assert folder_hold_types([]) is None
    assert folder_hold_types(None) is None


def test_a_plain_hold_keeps_the_three_part_key():
    assert text_review_key("f", "t", "n") == ("f", "t", "n")
    assert text_review_key("f", "t", "n", needs_folders=None) == ("f", "t", "n")
    assert text_review_key("f", "t", "n", needs_folders=frozenset({"Transcript"})) == (
        "f",
        "t",
        "n",
        ("Transcript",),
    )


def test_every_folder_hold_code_is_a_known_review_code():
    from oncofiles.curated.runner import FOLDER_HOLD_CODES

    assert set(FOLDER_HOLD_CODES) <= set(review_codes.KNOWN_CODES)


def test_parked_follows_the_current_contract():
    class It:
        id, modified, name = "f", "t", "n.txt"

    held = frozenset({text_review_key("f", "t", "n.txt", frozenset({"Transcript"}))})
    without = contract(README_T.replace(f"| `{FOLDER}` | `Transcript` | Visit transcripts |\n", ""))
    assert text_review_parked(held, It, without)
    assert not text_review_parked(held, It, contract(README_T))
    assert text_review_parked(held, It, None)  # no contract read: stays parked (fail closed)
    # a plain hold of the same file wins whatever the contract says
    both = held | {text_review_key("f", "t", "n.txt")}
    assert text_review_parked(both, It, contract(README_T))


# ── the runner and the probe ─────────────────────────────────────────────


def test_a_transcript_held_for_the_missing_folder_is_filed_once_the_readme_has_it():
    d = _drive(with_folder=False)
    src = d.add(f"{VISIT_COMPACT}.txt", d.folder[INBOX], talk().encode())
    model = Model()
    first = _run(d, model)
    [doc] = first.documents
    assert review_codes.codes_of(doc["reasons"]) == ["transcript_no_folder"]
    reviewed = _memory(first)
    assert all(len(k) == 4 for k in reviewed)

    # parked while the README still lacks the folder, also after another README edit
    _touch_readme_elsewhere(d)
    assert probe(d, d.root, now=NOW, reviewed_text=reviewed).pending == {}
    parked = _run(d, model, reviewed_text=reviewed)
    assert parked.documents == [] and parked.awaiting_review and model.calls == 0

    # the README gains the Transcript row: the same file is work again, once
    _add_transcript_folder(d)
    assert src in probe(d, d.root, now=NOW, reviewed_text=reviewed).pending
    dry = _run(d, model, reviewed_text=reviewed, dry_run=True)
    assert [x["result"] for x in dry.documents] == ["filed"] and d.items[src]["name"] != FILED
    filed = _run(d, model, reviewed_text=reviewed)
    [doc] = filed.documents
    assert doc["result"] == "filed" and doc["to"] == f"{FOLDER}/{FILED}"
    assert d.items[src]["parent"] == d.folder[FOLDER]
    assert probe(d, d.root, now=NOW, reviewed_text=_memory(filed)).pending == {}


def test_a_transcript_held_for_no_date_stays_parked_after_a_readme_change():
    d = _drive()
    src = d.add("nahravka.txt", d.folder[INBOX], talk().encode())
    model = Model()
    first = _run(d, model)
    [doc] = first.documents
    assert review_codes.codes_of(doc["reasons"]) == ["transcript_no_date"]
    reviewed = _memory(first)
    assert reviewed == {
        text_review_key(
            src,
            d.items[src]["modified"],
            "nahravka.txt",
            date_rule_held=transcript.DATE_RULE_VERSION,
        )
    }

    _touch_readme_elsewhere(d)
    assert probe(d, d.root, now=NOW, reviewed_text=reviewed).pending == {}
    again = _run(d, model, reviewed_text=reviewed)
    assert again.documents == [] and again.awaiting_review and model.calls == 0
