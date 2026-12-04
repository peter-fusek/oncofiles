"""A half-synced manual move must not abort a run (#600).

A person moves a pair (source + sidecar) through the Drive mount or the phone
app; Drive receives two separate operations, so for a moment a sidecar sits in
a folder without its source. Inside the settle window that is "folder not
settled yet": the run defers (nothing written, status ``deferred``, code
``sidecar_waiting_for_source``) and continuous mode retries at the next poll
without a failure backoff. Past the window the orphan blocks as before.

Synthetic data only (public repo).
"""

from datetime import timedelta

import pytest

from oncofiles.curated.runner import (
    CANARY,
    SIDECAR_WAITING_FOR_SOURCE,
    Probe,
    probe,
    waiting_sidecars,
    walk,
)
from oncofiles.tools import curated as tool
from tests.test_curated_runner import INBOX, LABS, NOW, FakeDrive, run

PID = "00000000-0000-4000-8000-000000060001"  # invented
CHUNK, MAX_RUNS, NO_GRACE = 4, 2, -1.0
SOURCE = "20260805-JanaNovakova-NOU-Labs-Kovacova-OKB.pdf"


def _ago(minutes: float) -> str:
    return (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("CURATED_SETTLE_S", raising=False)  # default 120 s
    tool._watch.clear()
    tool._probe_stats.clear()
    yield
    tool._watch.clear()
    tool._probe_stats.clear()


def _half_moved(sidecar_age_min: float) -> tuple[FakeDrive, str]:
    """A pair being moved inbox → labs, the sidecar first.

    The source is still in the inbox (old upload), its sidecar already arrived
    in labs. Returns the drive and the source's id."""
    d = FakeDrive()
    src = d.add(SOURCE, d.folder[INBOX], b"VYSLEDKY 05.08.2026", modified=_ago(600))
    d.add(SOURCE + ".md", d.folder[LABS], b"---\nsha256: x\n---\n", modified=_ago(sidecar_age_min))
    return d, src


def test_young_orphan_sidecar_defers_the_run_without_writing():
    d, _ = _half_moved(sidecar_age_min=0.5)
    r = run(d, dry_run=False)
    assert r.status == "deferred", r.message
    assert r.code == r.blocked == SIDECAR_WAITING_FOR_SOURCE
    assert r.waiting_for_source == 1
    assert d.writes == []  # no canary, no state files, nothing moved
    assert CANARY not in d.names(d.root)
    assert not r.actions and not r.documents
    gate = next(g for g in r.gates if g.name == SIDECAR_WAITING_FOR_SOURCE)
    assert gate.detail == "1 sidecar(s)" and gate.blocking is False  # a count, no names
    assert SOURCE not in r.message


def test_young_orphan_defers_a_dry_run_too():
    d, _ = _half_moved(sidecar_age_min=1)
    r = run(d)
    assert r.status == "deferred" and r.code == SIDECAR_WAITING_FOR_SOURCE


def test_old_orphan_still_blocks_the_run():
    d, _ = _half_moved(sidecar_age_min=30)
    r = run(d, dry_run=False)
    assert r.status == "aborted"
    assert "every sidecar has its source" in r.message
    assert r.code is None and r.blocked is None
    assert not [w for w in d.writes if w[0] == "move"]


def test_once_the_source_arrives_the_next_run_proceeds():
    d, src = _half_moved(sidecar_age_min=0.5)
    assert run(d, dry_run=False).status == "deferred"
    # the second half of the move lands
    d.items[src]["parent"] = d.folder[LABS]
    r = run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert r.code is None and r.waiting_for_source == 0


def test_quarantine_and_logs_are_never_waiting():
    from tests.test_curated_runner import DUPS, LOGS

    d = FakeDrive()
    d.add("x.pdf.md", d.folder[DUPS], b"", modified=_ago(0.5))
    d.add("y.pdf.md", d.folder[LOGS], b"", modified=_ago(0.5))
    assert waiting_sidecars(walk(d, d.root), NOW) == []
    r = run(d)
    assert r.status == "ok", r.message  # quarantined orphan: reported, never blocks


def test_window_follows_curated_settle_s(monkeypatch):
    d, _ = _half_moved(sidecar_age_min=3)
    assert waiting_sidecars(walk(d, d.root), NOW) == []  # 180 s > default 120 s
    monkeypatch.setenv("CURATED_SETTLE_S", "600")
    assert len(waiting_sidecars(walk(d, d.root), NOW)) == 1
    monkeypatch.setenv("CURATED_SETTLE_S", "0")  # off: every orphan blocks
    assert waiting_sidecars(walk(d, d.root), NOW) == []


def test_probe_reports_the_tree_as_not_settled():
    d, _ = _half_moved(sidecar_age_min=0.5)
    pr = probe(d, d.root, now=NOW)
    assert pr.waiting_for_source == 1
    assert pr.newest_age_s is not None and pr.newest_age_s < 120
    old, _ = _half_moved(sidecar_age_min=30)
    pr = probe(old, old.root, now=NOW)
    assert pr.waiting_for_source == 0 and pr.newest_age_s > 120


# ── continuous mode: wait, never back off ───────────────────────────


async def test_probe_with_a_waiting_sidecar_starts_no_turn(db, monkeypatch):
    async def fake_probe(db, pid, idle):
        return Probe(signature="s", pending={"f1": "inbox/a.pdf"}, newest_age_s=0.0,
                     waiting_for_source=1)  # fmt: skip

    monkeypatch.setattr(tool, "probe_patient", fake_probe)
    pr, work = await tool._probe_for_work(db, PID, settle_s=120)
    assert pr is None and work == {"f1"}


async def test_a_deferred_run_is_no_failure_and_no_backoff(db, monkeypatch):
    """A run that raced the probe and found the move half-synced: logged as
    blocked, no failure count, no backoff, nothing parked."""

    async def fake_seq(db, pid, **kw):
        return [{"dry_run": True, "status": "deferred", "code": SIDECAR_WAITING_FOR_SOURCE,
                 "blocked": SIDECAR_WAITING_FOR_SOURCE, "documents": [], "actions": [],
                 "held": [], "inbox_drained": False}]  # fmt: skip

    monkeypatch.setattr(tool, "nightly_for_patient", fake_seq)
    monkeypatch.setattr(tool, "run_block_reason", lambda pid: None)

    async def no_reason(db, pid):
        return None

    monkeypatch.setattr(tool, "_scheduling_reason", no_reason)
    pr = Probe(signature="s", pending={"f1": "inbox/a.pdf"}, newest_age_s=600.0)
    turn = {"chunk": CHUNK, "max_runs": MAX_RUNS, "grace_until": NO_GRACE}
    await tool._run_turn(db, PID, pr, {"f1"}, **turn)
    w = tool._watch[PID]
    assert w.failures == 0 and w.not_before == 0
    assert w.stuck == frozenset()
    assert tool._probe_stats[PID].last_blocked_reason == SIDECAR_WAITING_FOR_SOURCE
