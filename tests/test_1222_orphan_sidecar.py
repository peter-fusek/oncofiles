"""#1222: an inbox sidecar whose source is gone no longer stops every run.

An inbox sidecar written by this pipeline, whose source is missing and whose
recorded sha256 matches no file anywhere in the tree, is moved (journaled
``move_rename`` inside the tree) into the logs folder as
``_orphan-sidecar-<date>-<name>``; anything else still aborts for a human.

Synthetic data only (public repo): invented names, dates from 2027.
"""

import hashlib
import json
from datetime import UTC, datetime

from oncofiles.curated.runner import CANARY, PROCESSED_BY, RunOptions, probe, run_curated
from tests.test_curated_runner import INBOX, LABS, LOGS, FakeDrive, fake_extract, fake_propose

NOW = datetime(2027, 9, 23, 14, 10, tzinfo=UTC)
GONE = b"BYTES OF A FILE THE PERSON REMOVED"
GONE_SHA = hashlib.sha256(GONE).hexdigest()
ORPHAN = "holiday_photos_2027.zip.md"
TARGET = f"_orphan-sidecar-2027-09-23-{ORPHAN}"


def _sidecar(processed_by=PROCESSED_BY, sha=GONE_SHA) -> bytes:
    lines = ['source_file: "holiday_photos_2027.zip"', 'extraction: "none"']
    if sha is not None:
        lines.append(f"sha256: {json.dumps(sha)}")
    lines.append("review_needed: true")
    lines.append('review_reasons: ["unsupported file type"]')
    if processed_by is not None:
        lines.append(f"processed_by: {json.dumps(processed_by)}")
    return ("---\n" + "\n".join(lines) + "\n---\n\n(no text extracted)\n").encode()


def _drive(sidecar=None, folder=INBOX) -> FakeDrive:
    d = FakeDrive()
    d.add(
        "inbox_note_zz.pdf", d.folder[INBOX], b"INVENTED NOTE TEXT", modified="2027-10-02T08:15:00Z"
    )
    d.add(ORPHAN, d.folder[folder], sidecar if sidecar is not None else _sidecar())
    return d


def _run(d, **opts):
    o = RunOptions(now=NOW, run_id="test-1222", **opts)
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=fake_propose)


def test_ours_gone_no_sha_match_is_moved_to_logs_and_the_run_continues():
    d = _drive()
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert ORPHAN not in d.names(d.folder[INBOX])
    assert TARGET in d.names(d.folder[LOGS])  # moved, never deleted
    assert not [w for w in d.writes if w[0] == "trash" and w[1] != CANARY]
    assert r.orphan_sidecars["moved"] == [{"from": f"{INBOX}/{ORPHAN}", "to": f"{LOGS}/{TARGET}"}]
    assert r.orphan_sidecars["count"] == 1
    # the rest of the inbox was processed in the same run
    assert any(x["source"] == "inbox_note_zz.pdf" for x in r.documents)
    # the orphan was never treated as a document
    assert not any(ORPHAN in x["source"] for x in r.documents)
    actions = [a for a in r.actions if a["action"] == "move_orphan_sidecar"]
    (moved,) = actions
    assert moved["status"] == "done"
    assert moved["undo"]["op"] == "move"
    changelog = d.download(d.find(d.root, "_changelog.md")).decode()
    assert TARGET in changelog and "#1222" in changelog
    logged = d.download(d.find(d.root, "_actions.jsonl")).decode()
    assert "move_orphan_sidecar" in logged
    assert CANARY not in d.names(d.root)


def test_the_next_run_is_clean_after_the_move():
    d = _drive()
    assert _run(d, dry_run=False).status == "ok"
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert r.orphan_sidecars["count"] == 0


def test_dry_run_plans_the_move_and_writes_nothing():
    d = _drive()
    before = json.dumps(d.items, default=str, sort_keys=True)
    r = _run(d)
    assert r.status == "ok", r.message
    assert d.writes == []
    assert json.dumps(d.items, default=str, sort_keys=True) == before
    assert r.orphan_sidecars["planned"] == [{"from": f"{INBOX}/{ORPHAN}", "to": f"{LOGS}/{TARGET}"}]
    assert r.orphan_sidecars["moved"] == []
    assert not any(ORPHAN in x["source"] for x in r.documents)
    assert any(x["source"] == "inbox_note_zz.pdf" for x in r.documents)


def test_source_moved_elsewhere_in_the_tree_still_aborts():
    d = _drive()
    d.add("20270101-Renamed-Somewhere.zip", d.folder[LABS], GONE)  # same bytes, moved
    r = _run(d, dry_run=False)
    assert r.status == "aborted" and "every sidecar has its source" in r.message
    assert ORPHAN in d.names(d.folder[INBOX])
    assert not [w for w in d.writes if w[0] == "move"]


def test_source_moved_into_a_nested_subfolder_still_aborts():
    d = _drive()
    sub = d.add("Old-Scans", d.folder[LABS], folder=True)
    d.add("holiday_photos_2027.zip", sub, GONE)
    r = _run(d)
    assert r.status == "aborted" and "every sidecar has its source" in r.message


def test_foreign_sidecar_still_aborts():
    for side in (_sidecar(processed_by="someone else"), _sidecar(processed_by=None)):
        d = _drive(side)
        r = _run(d, dry_run=False)
        assert r.status == "aborted" and "every sidecar has its source" in r.message
        assert ORPHAN in d.names(d.folder[INBOX])
        assert not [w for w in d.writes if w[0] == "move"]


def test_unreadable_or_unverifiable_sidecar_still_aborts():
    for side in (b"no front matter at all\n", _sidecar(sha=None), _sidecar(sha="not-a-hash")):
        d = _drive(side)
        r = _run(d)
        assert r.status == "aborted" and "every sidecar has its source" in r.message


def test_orphan_outside_the_inbox_still_aborts():
    d = _drive(folder=LABS)
    r = _run(d, dry_run=False)
    assert r.status == "aborted" and "every sidecar has its source" in r.message
    assert ORPHAN in d.names(d.folder[LABS])


class JournalFirstDrive(FakeDrive):
    def move_rename(self, fid, new_name, from_parent, to_parent, **kw):
        if new_name == TARGET:
            journal = self.download(self.find(self.root, CANARY)).decode()
            assert "move_orphan_sidecar" in journal and TARGET in journal
            self.journaled_first = True
        super().move_rename(fid, new_name, from_parent, to_parent, **kw)


def test_the_move_is_journaled_in_the_canary_before_it_runs():
    d = _drive()
    d.__class__ = JournalFirstDrive
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert getattr(d, "journaled_first", False)


def test_action_budget_defers_the_move_without_aborting():
    d = _drive()
    r = _run(d, dry_run=False, max_actions=0)
    assert r.status == "ok", r.message
    assert r.orphan_sidecars["deferred"] == [{"from": f"{INBOX}/{ORPHAN}"}]
    assert ORPHAN in d.names(d.folder[INBOX])
    assert not any(ORPHAN in x["source"] for x in r.documents)


def test_a_taken_target_name_gets_a_number():
    d = _drive()
    d.add(TARGET, d.folder[LOGS], b"an earlier orphan")
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert f"_orphan-sidecar-2027-09-23-2-{ORPHAN}" in d.names(d.folder[LOGS])
    assert TARGET in d.names(d.folder[LOGS])


class JournalRecordingDrive(FakeDrive):
    def move_rename(self, fid, new_name, from_parent, to_parent, **kw):
        if new_name == TARGET:
            self.journal_at_move = self.download(self.find(self.root, CANARY)).decode()
        super().move_rename(fid, new_name, from_parent, to_parent, **kw)


def test_the_journal_line_alone_is_enough_to_undo():
    d = _drive()
    d.__class__ = JournalRecordingDrive
    side_id = d.find(d.folder[INBOX], ORPHAN)
    assert _run(d, dry_run=False).status == "ok"
    line = next(
        json.loads(x) for x in d.journal_at_move.splitlines()[1:] if "move_orphan_sidecar" in x
    )
    assert line["id"] == side_id
    assert line["from_parent"] == d.folder[INBOX] and line["to_parent"] == d.folder[LOGS]
    logged = [
        json.loads(x) for x in d.download(d.find(d.root, "_actions.jsonl")).decode().splitlines()
    ]
    undo = next(a for a in logged if a["action"] == "move_orphan_sidecar")["undo"]
    assert undo["id"] == side_id
    assert undo["from_parent"] == d.folder[LOGS] and undo["to_parent"] == d.folder[INBOX]


def test_probe_does_not_count_our_sourceless_sidecar_as_pending():
    d = _drive()
    p = probe(d, d.root, now=NOW)
    pending = set(p.pending.values())
    assert f"{INBOX}/inbox_note_zz.pdf" in pending
    assert not any(ORPHAN in v for v in pending)
    assert not any(e.name == ORPHAN for e in p.inbox)


def test_probe_still_lists_a_foreign_sourceless_sidecar():
    d = _drive(_sidecar(processed_by="someone else"))
    p = probe(d, d.root, now=NOW)
    assert any(ORPHAN in v for v in p.pending.values())
