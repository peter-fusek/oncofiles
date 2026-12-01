"""#1073 G5: a re-filed document keeps its sidecar's fact review journal (#1052).

When a document that already has a sidecar goes through the pipeline again
(e.g. a filed document moved back into the inbox), the runner rewrites the
sidecar with a fresh render. The current sidecar's ``fact_review:`` journal is
merged in (``fact_review_journal.carry``), so a rebuild from an empty DB still
finds a person's verifications. Synthetic data only; dates 2031 or later.
"""

import hashlib
import json
from datetime import UTC, date, datetime

import pytest

from oncofiles.curated import confirm_review, normalise
from oncofiles.curated import fact_review_journal as fj
from oncofiles.curated.extract import Extraction
from oncofiles.curated.runner import (
    RunOptions,
    _override_blocked_sidecar,
    run_curated,
    stale_review_cleared,
    stale_review_with_codes,
)
from tests.test_1052_fact_review_journal import (  # noqa: F401 (fixtures)
    _Ctx,
    _fact,
    _fresh_db,
    _hash_key,
    _no_curated_state,
    caller,
    lab_env,
)
from tests.test_curated_runner import INBOX, LABS, FakeDrive

NOW = datetime(2031, 6, 10, 6, 30, tzinfo=UTC)
CONTENT = b"VYSLEDKY 05.03.2031"
TRUNC = "classification failed: local LLM answer truncated: reasoning used the whole budget"
GOOD = {
    "doc_date": "2031-03-05",
    "doc_type": "Labs",
    "institution": "NOU",
    "doctor": "MUDr. Jana Kovacova",
    "hospital": "OKB",
    "confidence": 0.95,
    "summary": "Krvny obraz.",
}
FILED_NAME = "20310305-JanaNovakova-NOU-Labs-Kovacova-OKB.pdf"


def _entry(**kw) -> dict:
    base = {"fact_id": "abcdefab-cdef-fabc-adef-abcdefabcdef", "code": "HGB",
            "day": "2031-03-05", "action": "verified", "at": "2031-05-01T10:00:00Z",
            "by": "abcdefabcdef"}  # fmt: skip
    base.update(kw)
    return base


def _review_sidecar(journal: list[dict] | None) -> str:
    sha = hashlib.sha256(CONTENT).hexdigest()
    text = (
        f'---\nreview_needed: true\nsha256: "{sha}"\n'
        f"review_reasons: {json.dumps([TRUNC])}\n---\n\nVYSLEDKY 05.03.2031\n"
    )
    return fj.with_entries(text, journal) if journal else text


def _extract(name, content, mime="", *, min_text_chars=100):
    return Extraction(text=content.decode(), method="text_layer", pages=1, engine="test")


class _CountingDrive(FakeDrive):
    def __init__(self):
        super().__init__()
        self.downloads: list[str] = []

    def download(self, fid):
        self.downloads.append(self.items[fid]["name"])
        return super().download(fid)


def _drive(sidecar_text: str):
    d = _CountingDrive()
    d.add("scan_7.pdf", d.folder[INBOX], CONTENT)
    side = d.add("scan_7.pdf.md", d.folder[INBOX], sidecar_text.encode())
    return d, side


def _run(d, **opts):
    o = RunOptions(now=NOW, run_id="test-run", **opts)
    return run_curated(d, d.root, o, extract_fn=_extract, propose_fn=lambda c, t: dict(GOOD))


def _plain_render(d_journal_free_text: str) -> str:
    """What the runner writes for the same document when the old sidecar has
    no journal: the reference render."""
    d, side = _drive(d_journal_free_text)
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    return d.items[side]["content"].decode()


def test_refile_keeps_the_journal_and_the_rest_is_the_new_render():
    entries = [_entry(), _entry(fact_id="bcdefabc-defa-bcde-fabc-defabcdefabc", code="WBC",
                                action="unverified", at="2031-05-02T10:00:00Z")]  # fmt: skip
    d, side = _drive(_review_sidecar(entries))
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert d.items[side]["name"] == FILED_NAME + ".md"
    assert d.items[side]["parent"] == d.folder[LABS]
    written = d.items[side]["content"].decode()
    assert fj.entries_of(written) == fj.entries_of(_review_sidecar(entries))
    assert len(fj.entries_of(written)) == 2
    # everything but the journal line is exactly what the runner renders anyway
    plain = _plain_render(_review_sidecar(None))
    assert "fact_review:" not in plain
    assert [ln for ln in written.split("\n") if not ln.startswith("fact_review:")] == (
        plain.split("\n")
    )
    assert "review_needed: false" in written and TRUNC not in written


def test_refile_without_a_journal_writes_the_plain_render_byte_for_byte():
    old = _review_sidecar(None)
    d, side = _drive(old)
    r = _run(d, dry_run=False)
    assert r.status == "ok", r.message
    written = d.items[side]["content"].decode()
    assert "fact_review:" not in written
    # the same output as the pre-#1073 render (no journal to carry)
    assert written == fj.carry(old, written)
    assert written == _plain_render(old)


def test_dry_run_reads_the_sidecar_once_for_planning_and_never_for_the_write():
    d, side = _drive(_review_sidecar([_entry()]))
    before = d.items[side]["content"]
    r = _run(d, dry_run=True)
    assert r.status == "ok", r.message
    assert d.writes == []
    assert d.items[side]["content"] == before
    # the planning read (awaiting-review / override check) is unchanged; the
    # write path adds no download in a dry run
    planning_reads = d.downloads.count("scan_7.pdf.md")
    assert planning_reads == 1
    d2, _ = _drive(_review_sidecar([_entry()]))
    _run(d2, dry_run=False)
    # a real run adds exactly the read inside the action
    assert d2.downloads.count("scan_7.pdf.md") - planning_reads == 1


def test_a_failed_read_of_the_old_sidecar_aborts_the_action():
    d, side = _drive(_review_sidecar([_entry()]))
    calls = {"n": 0}
    orig = d.download

    def flaky(fid):
        if d.items[fid]["name"] == "scan_7.pdf.md":
            calls["n"] += 1
            if calls["n"] == 2:  # the read inside update_sidecar
                raise OSError("simulated Drive error")
        return orig(fid)

    d.download = flaky
    before = d.items[side]["content"]
    r = _run(d, dry_run=False)
    assert r.status != "ok"
    assert d.items[side]["content"] == before  # nothing written, journal intact
    act = next(a for a in r.actions if a["action"] == "update_sidecar")
    assert act.get("status") == "failed"


# ── the key-only sidecar edits keep the journal line byte for byte ────


JOURNALED = fj.with_entries(
    '---\ndoc_date: "2031-03-05"\nreview_needed: true\nreview_reasons: ["x"]\n---\n\nBODY\n',
    [_entry()],
)


def _journal_line(text: str) -> str:
    return next(ln for ln in text.split("\n") if ln.startswith("fact_review:"))


@pytest.mark.parametrize(
    "edit",
    [
        lambda t: _override_blocked_sidecar(t, ["hard reason"]),
        lambda t: stale_review_cleared(t, date(2031, 6, 10)),
        lambda t: stale_review_with_codes(t, ["no_date"]),
        lambda t: normalise.with_month_keys(t, "2031-03"),
    ],
    ids=["override_blocked", "stale_cleared", "stale_codes", "month_keys"],
)
def test_key_only_edits_keep_the_journal(edit):
    out = edit(JOURNALED)
    assert out is not None and out != JOURNALED
    assert _journal_line(out) == _journal_line(JOURNALED)
    assert fj.entries_of(out) == [fj.entries_of(JOURNALED)[0]]
    assert out.endswith("\n---\n\nBODY\n")


def test_confirm_review_keeps_the_journal():
    text = fj.with_entries(
        '---\nreview_needed: true\nreview_reasons: ["no_date"]\n---\n\nBODY\n', [_entry()]
    )
    out, _codes = confirm_review.plan(text, date(2031, 6, 10))
    assert _journal_line(out) == _journal_line(text)
    assert fj.entries_of(out) == fj.entries_of(text)


# ── round trip: verify, re-file, rebuild from an empty DB ─────────────


async def test_refile_then_empty_db_reindex_restores_the_verification(db, lab_env, caller):  # noqa: F811
    from oncofiles.curated.runner import _front_value, _split_sidecar
    from oncofiles.tools import curated as tool
    from oncofiles.tools import fact_review as fr
    from tests.helpers import PRIMARY_TEST_UUID

    d, src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    out = json.loads(await fr.verify_fact(_Ctx(db), wbc["id"]))
    assert out["drive_journal"] == "written"
    old = d.items[side]["content"].decode()
    assert len(fj.entries_of(old)) == 1

    # the filed pair goes back into the inbox and through the pipeline again
    for fid in (src, side):
        d.items[fid]["parent"] = d.folder[INBOX]
    front, body = _split_sidecar(old)
    doc_date = _front_value(front, "doc_date")  # the fixture's own date

    def extract(name, content, mime="", *, min_text_chars=100):
        return Extraction(text=body.strip(), method="vision", pages=1, engine="qwen3.8-27b-mlx")

    fields = {**GOOD, "doc_date": doc_date}
    o = RunOptions(now=NOW, run_id="test-run", dry_run=False)
    r = run_curated(d, d.root, o, extract_fn=extract, propose_fn=lambda c, t: dict(fields))
    assert r.status == "ok", r.message
    assert r.documents and r.documents[0]["result"] == "filed", r.documents
    written = d.items[side]["content"].decode()
    assert "processed_by:" in written  # a fresh render, not the old text
    assert fj.entries_of(written) == fj.entries_of(old)

    fresh = await _fresh_db()
    try:
        await tool.index_patient(fresh, PRIMARY_TEST_UUID)
        again = await _fact(fresh, "WBC")
        assert again["fhir_id"] == wbc["fhir_id"]
        assert again["verification"] == "verified"
    finally:
        await fresh.close()
