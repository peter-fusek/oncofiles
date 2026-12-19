"""#1052 option A: fact reviews are journaled into the curated Drive sidecar.

verify_fact / unverify_fact / correct_fact on a curated fact write one
front-matter line (``fact_review``) into the source document's sidecar
(through drive_ops, inside contract_writes, the body byte for byte), queued in
``fact_review_outbox`` so a Drive failure or a busy patient never loses it;
a re-index (also from an empty DB) restores the reviews from the sidecar.

Synthetic data only: invented names, institutions and dates in 2027+.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oncofiles.curated import fact_review_journal as fj
from oncofiles.curated import indexer
from oncofiles.database import Database
from oncofiles.models import ActivityLogQuery
from oncofiles.persistent_oauth import (
    _verified_caller_email,
    _verified_caller_is_admin,
    _verified_patient_id,
)
from oncofiles.tools import curated as tool
from oncofiles.tools import fact_review as fr
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_facts import BORY_SIDECAR, FILED
from tests.test_curated_runner import LABS, FakeDrive

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
CARER = "carer@example.com"
FACT_ID = "abcdefab-cdef-fabc-adef-abcdefabcdef"
AT1 = "2027-05-01 10:00:00Z"  # space form, normalised to T...Z
AT2 = "2027-05-02 10:00:00Z"


def _entry(**kw) -> dict:
    base = {"fact_id": FACT_ID, "code": "HGB", "day": "2027-04-14", "action": "verified",
            "at": AT1, "by": "abcdefabcdef"}  # fmt: skip
    base.update(kw)
    return base


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture(autouse=True)
def _hash_key(monkeypatch):
    monkeypatch.setenv("AUDIT_EMAIL_HASH_SECRET", "test-audit-key")


@pytest.fixture
def caller():
    tokens = (
        _verified_caller_is_admin.set(False),
        _verified_caller_email.set(CARER),
        _verified_patient_id.set(PRIMARY_TEST_UUID),
    )
    yield
    _verified_caller_is_admin.reset(tokens[0])
    _verified_caller_email.reset(tokens[1])
    _verified_patient_id.reset(tokens[2])


@pytest.fixture
def lab_env():
    d = FakeDrive()
    src = d.add(FILED, d.folder[LABS], b"%PDF", modified="2027-04-15 00:00:00Z")
    side = d.add(FILED + ".md", d.folder[LABS], BORY_SIDECAR.encode(),
                 modified="2027-04-15 00:00:01Z")  # fmt: skip
    gdrive = MagicMock()
    gdrive.dedicated_copy.return_value = MagicMock()
    with (
        patch(
            "oncofiles.server._create_patient_clients",
            AsyncMock(return_value=(gdrive, None, None, d.root)),
        ),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    ):
        yield d, src, side


@pytest.fixture(autouse=True)
def _no_curated_state():
    yield
    for reg in (tool._runs, tool._restoring, tool._reocr_jobs):
        reg.pop(PRIMARY_TEST_UUID, None)


async def _fact(db, code: str) -> dict:
    async with db.db.execute(
        "SELECT * FROM clinical_records WHERE patient_id = ? AND code = ? AND deleted_at IS NULL",
        (PRIMARY_TEST_UUID, code),
    ) as cur:
        return dict(await cur.fetchone())


def _journal_line(text: str) -> str:
    return next(ln for ln in text.split("\n") if ln.startswith("fact_review:"))


def _body(text: str) -> str:
    return text.split("\n---", 1)[1]


def _front_without_journal(text: str) -> list[str]:
    front = text.split("\n---", 1)[0]
    return [ln for ln in front.split("\n") if not ln.startswith("fact_review:")]


# ── pure: the journal line ────────────────────────────────────────────


def test_with_entries_adds_one_line_and_keeps_every_other_byte():
    new = fj.with_entries(BORY_SIDECAR, [_entry()])
    assert _body(new) == _body(BORY_SIDECAR)
    assert _front_without_journal(new) == _front_without_journal(BORY_SIDECAR)
    assert len(new.split("\n")) == len(BORY_SIDECAR.split("\n")) + 1
    assert fj.entries_of(new) == [fj.clean_entry(_entry())]
    # the same entry again changes nothing
    assert fj.with_entries(new, [_entry()]) is None


def test_newer_at_wins_and_the_first_day_is_kept():
    first = fj.with_entries(BORY_SIDECAR, [_entry()])
    corrected = _entry(action="corrected", value_num=110.0, unit="g/l", at=AT2,
                       day="2027-04-20")  # fmt: skip
    second = fj.with_entries(first, [corrected])
    (e,) = fj.entries_of(second)
    assert (
        e["action"] == "corrected" and e["value_num"] == 110.0 and e["at"] == fj.normalise_at(AT2)
    )
    assert e["day"] == "2027-04-14"  # the extractor's day stays the match key
    # an OLDER entry never overwrites a newer one
    assert fj.with_entries(second, [_entry(action="unverified", at=AT1)]) is None


def test_hash_is_escaped_and_the_index_parser_reads_the_line():
    e = _entry(action="corrected", value_text="pozit. #2", at=AT2)
    text = fj.with_entries(BORY_SIDECAR, [e])
    line = _journal_line(text)
    assert "#" not in line and ', "' not in line and '": ' not in line.split(": ", 1)[1]
    assert fj.entries_of(text)[0]["value_text"] == "pozit. #2"
    front, pages = indexer.parse_sidecar(text)
    assert front["fact_review"][0]["value_text"] == "pozit. #2"
    assert pages == indexer.parse_sidecar(BORY_SIDECAR)[1]


@pytest.mark.parametrize(
    "bad",
    [
        {"by": "carer@example.com"},
        {"action": "corrected", "value_text": "mail carer@example.com"},
        {"action": "corrected"},  # restores nothing
        {"fact_id": "x"},
        {"action": "deleted"},
        {"at": "yesterday"},
        {"action": "corrected", "value_text": "line\nbreak"},
    ],
)
def test_invalid_entries_are_dropped(bad):
    assert fj.clean_entry(_entry(**bad)) is None


def test_by_is_a_hash_prefix_or_a_credential_kind_never_an_email():
    assert fj.by_of("user:0123456789abcdef0123") == "0123456789ab"
    assert fj.by_of("mcp-bearer:operator") == "operator"
    assert fj.by_of("mcp-bearer:patient") == "patient"
    assert fj.by_of("local") == "local"
    assert fj.by_of("carer@example.com") == "unknown"
    assert fj.by_of("user:unkeyed") == "unkeyed"


def test_content_sha_leaves_the_journal_line_out():
    raw = BORY_SIDECAR.encode()
    assert fj.content_sha(raw) == hashlib.sha256(raw).hexdigest()  # no line: unchanged
    with_line = fj.with_entries(BORY_SIDECAR, [_entry()]).encode()
    assert fj.content_sha(with_line) == hashlib.sha256(raw).hexdigest()


def test_carry_keeps_reviews_across_a_rewrite():
    old = fj.with_entries(BORY_SIDECAR, [_entry()])
    rewritten = BORY_SIDECAR.replace("Krvny obraz", "Krvny obraz (re-OCR)")
    out = fj.carry(old, rewritten)
    assert fj.entries_of(out) == fj.entries_of(old)
    assert _body(out) == _body(rewritten)
    assert fj.carry(BORY_SIDECAR, rewritten) == rewritten  # nothing to carry
    assert fj.carry(old, "no front matter") == "no front matter"


def test_refusals():
    with pytest.raises(fj.JournalRefusedError) as exc:
        fj.with_entries("no front matter\n", [_entry()])
    assert exc.value.code == "no_front_matter"
    broken = BORY_SIDECAR.replace("summary:", "fact_review: [not json\nsummary:")
    with pytest.raises(fj.JournalRefusedError) as exc:
        fj.with_entries(broken, [_entry()])
    assert exc.value.code == "journal_unreadable"


# ── the write path through the MCP tools ──────────────────────────────


async def test_verify_writes_the_journal_into_the_sidecar(db, lab_env, caller):
    d, src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    original, old_side = d.items[src]["content"], d.items[side]["content"].decode()
    d.writes.clear()

    out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["status"] == "verified" and out["drive_journal"] == "written"
    assert d.writes == [("update", FILED + ".md")]  # only the sidecar
    assert d.items[src]["content"] == original
    new_side = d.items[side]["content"].decode()
    assert _body(new_side) == _body(old_side)
    assert _front_without_journal(new_side) == _front_without_journal(old_side)
    (e,) = fj.entries_of(new_side)
    assert e["fact_id"] == hgb["fhir_id"] and e["action"] == "verified"
    assert e["code"] == "HGB" and e["day"] == hgb["occurred_at"][:10]
    # no PII in the journal: no e-mail, no name, no evidence text
    line = _journal_line(new_side)
    assert CARER not in line and "@" not in line
    assert "NOVAKOVA" not in line.upper() and "Testova" not in line
    assert hgb["evidence"] not in line
    assert await db.fact_review_outbox_counts(patient_id=PRIMARY_TEST_UUID) == {"written": 1}


async def test_correct_and_unverify_are_journaled(db, lab_env, caller):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb, wbc = await _fact(db, "HGB"), await _fact(db, "WBC")
    out = json.loads(await fr.correct_fact(_Ctx(db), hgb["id"], reason="typo", value_num=111.0))
    assert out["drive_journal"] == "written"
    await fr.verify_fact(_Ctx(db), wbc["id"])
    out = json.loads(await fr.unverify_fact(_Ctx(db), wbc["id"]))
    assert out["drive_journal"] == "written"
    entries = {e["code"]: e for e in fj.entries_of(d.items[side]["content"].decode())}
    assert entries["HGB"]["action"] == "corrected" and entries["HGB"]["value_num"] == 111.0
    assert entries["HGB"]["unit"] == "g/l" and "occurred_at" not in entries["HGB"]
    assert entries["HGB"]["fact_id"] == hgb["fhir_id"]
    assert entries["WBC"]["action"] == "unverified"  # replaced the verification
    # the next index re-reads the changed sidecar: DB and journal already agree
    doc_id = hgb["source_document_id"]
    await tool.index_patient(db, PRIMARY_TEST_UUID, force_ids={doc_id})
    n_hgb, n_wbc = await _fact(db, "HGB"), await _fact(db, "WBC")
    assert n_hgb["verification"] == "corrected" and n_hgb["value_num"] == 111.0
    assert n_hgb["version_id"] == 2  # not corrected a second time
    assert n_wbc["verification"] == "machine"


async def test_legacy_row_is_untouched(db, caller):
    """A fact on a non-curated row: no outbox row, no Drive, no new key."""
    from tests.test_fact_review import _lab, _seed

    ids = await _seed(db, facts=[_lab("HGB", 120.0)])
    with patch("oncofiles.server._create_patient_clients", AsyncMock()) as clients:
        out = json.loads(await fr.verify_fact(_Ctx(db), ids["HGB"]))
    assert out["status"] == "verified" and "drive_journal" not in out
    clients.assert_not_called()
    assert await db.fact_review_outbox_counts(patient_id=PRIMARY_TEST_UUID) == {}


async def test_drive_failure_goes_to_the_outbox_and_is_drained_later(db, lab_env, caller):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    d.fail_on.add("update_text")
    out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["status"] == "verified" and out["drive_journal"] == "pending"
    assert fj.entries_of(d.items[side]["content"].decode()) == []
    (row,) = await db.pending_fact_reviews(patient_id=PRIMARY_TEST_UUID)
    assert row["attempts"] == 1
    d.fail_on.clear()
    await tool.drain_fact_review_outboxes(db)  # the curated loop's idle pass
    assert fj.entries_of(d.items[side]["content"].decode())[0]["fact_id"] == hgb["fhir_id"]
    assert await db.pending_fact_reviews(patient_id=PRIMARY_TEST_UUID) == []


async def test_no_write_during_an_active_run(db, lab_env, caller):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    d.writes.clear()
    tool._runs[PRIMARY_TEST_UUID] = {"state": "running"}
    out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["drive_journal"] == "pending"
    await tool.drain_fact_review_outboxes(db)  # still busy: skipped
    assert d.writes == []
    async with tool.patient_lock(PRIMARY_TEST_UUID):  # a held lock blocks too
        tool._runs.pop(PRIMARY_TEST_UUID)
        assert (await tool.drain_fact_review_outbox(db, PRIMARY_TEST_UUID))["status"] == "busy"
    assert d.writes == []
    await tool.drain_fact_review_outboxes(db)
    assert d.writes == [("update", FILED + ".md")]
    assert fj.entries_of(d.items[side]["content"].decode())[0]["action"] == "verified"


async def test_the_drain_counts_in_run_active(db, lab_env, caller):
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb = await _fact(db, "HGB")
    seen = []
    real = fj.write

    def spy(ops, sidecar_id, entries):
        seen.append(tool.run_active())
        return real(ops, sidecar_id, entries)

    with patch.object(fj, "write", spy):
        await fr.verify_fact(_Ctx(db), hgb["id"])
    assert seen == [True]
    assert not tool.run_active()


# ── the read path: a re-index restores the reviews ────────────────────


async def _fresh_db():
    fresh = Database(":memory:")
    await fresh.connect()
    await fresh.migrate()
    return fresh


async def test_reindex_from_an_empty_db_restores_verified_and_corrected(db, lab_env, caller):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    hgb, wbc, glu = await _fact(db, "HGB"), await _fact(db, "WBC"), await _fact(db, "GLU")
    await fr.verify_fact(_Ctx(db), wbc["id"])
    await fr.correct_fact(_Ctx(db), hgb["id"], reason="typo", value_num=111.0)
    await fr.correct_fact(_Ctx(db), glu["id"], reason="date", occurred_at="2027-04-13")
    assert len(fj.entries_of(d.items[side]["content"].decode())) == 3

    fresh = await _fresh_db()
    try:
        await tool.index_patient(fresh, PRIMARY_TEST_UUID)
        n_wbc, n_hgb, n_glu = [await _fact(fresh, c) for c in ("WBC", "HGB", "GLU")]
        assert n_wbc["verification"] == "verified" and n_wbc["fhir_id"] == wbc["fhir_id"]
        assert n_hgb["verification"] == "corrected" and n_hgb["value_num"] == 111.0
        assert n_hgb["fhir_id"] == hgb["fhir_id"]
        assert n_glu["verification"] == "corrected" and n_glu["occurred_at"] == "2027-04-13"
        # the restore is audited like a review, by the journal's keyed author
        async with fresh.db.execute(
            "SELECT agent_user FROM provenance WHERE patient_id = ? AND activity IN "
            "('verify', 'correct')",
            (PRIMARY_TEST_UUID,),
        ) as cur:
            agents = {r[0] for r in await cur.fetchall()}
        assert agents and all(a.startswith("journal:") for a in agents)
        assert all("@" not in a for a in agents)
        # a second index converges: nothing restored twice, nothing written to Drive
        d.writes.clear()
        await tool.index_patient(fresh, PRIMARY_TEST_UUID, force_ids=None)
        async with fresh.db.execute(
            "SELECT COUNT(*) FROM clinical_records WHERE patient_id = ? AND code = 'HGB' "
            "AND deleted_at IS NULL",
            (PRIMARY_TEST_UUID,),
        ) as cur:
            assert (await cur.fetchone())[0] == 1
        assert d.writes == []
        assert await fresh.fact_review_outbox_counts(patient_id=PRIMARY_TEST_UUID) == {}
    finally:
        await fresh.close()


async def test_conflicts_are_resolved_by_at(db, lab_env):
    d, src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    # the DB verified it NOW; the sidecar says "unverified" at an older time
    # (relative to the test clock: an instant, not a fixture date)
    await db.verify_fact(wbc["id"], patient_id=PRIMARY_TEST_UUID, agent_user="local")
    before = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old = _entry(fact_id=wbc["fhir_id"], code="WBC", action="unverified", at=before)
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[old]
    )
    assert res["kept_newer"] == 1 and (await _fact(db, "WBC"))["verification"] == "verified"
    # a NEWER journal entry wins over the DB state
    new = _entry(fact_id=wbc["fhir_id"], code="WBC", action="unverified",
                 at="2099-01-01 00:00:00Z")  # fmt: skip
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[new]
    )
    assert res["unverified"] == 1 and (await _fact(db, "WBC"))["verification"] != "verified"
    # within one journal the newer entry per fact wins (here: verified after unverified)
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id,
        journal=[new, _entry(fact_id=wbc["fhir_id"], code="WBC", at="2099-01-02 00:00:00Z",
                             value_num=wbc["value_num"])],
    )  # fmt: skip
    assert res["verified"] == 1


async def test_a_pending_outbox_entry_beats_the_stale_sidecar(db, lab_env):
    """An unverify still waiting for Drive must not be undone by a re-index
    that reads the older "verified" entry from the sidecar."""
    _d, src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    sidecar_entry = _entry(fact_id=wbc["fhir_id"], code="WBC", at=AT1)
    await db.enqueue_fact_review(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id,
        entry=_entry(fact_id=wbc["fhir_id"], code="WBC", action="unverified", at=AT2),
    )  # fmt: skip
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[sidecar_entry]
    )
    assert res["verified"] == 0 and (await _fact(db, "WBC"))["verification"] == "machine"


async def test_code_and_day_fallback_needs_a_single_match(db, lab_env):
    _d, src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    e = _entry(fact_id="00000000-0000-5000-8000-00000000abcd", code="WBC",
               day=wbc["occurred_at"][:10], value_num=wbc["value_num"])  # fmt: skip
    # the fallback never crosses writer families: an llm-lab entry finds no rule row
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[{**e, "family": "llm-lab"}]
    )
    assert res["unmatched"] == 1 and (await _fact(db, "WBC"))["verification"] == "machine"
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[e]
    )
    assert res["verified"] == 1
    gone = _entry(fact_id="00000000-0000-5000-8000-00000000abce", code="XYZ")
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[gone]
    )
    assert res["unmatched"] == 1


async def test_reocr_restore_carries_the_journal(db, lab_env):
    """restore_sidecar merges the CURRENT journal into the restored backup."""
    from datetime import datetime

    from oncofiles.curated import reocr

    d, _src, side = lab_env
    d.items[side]["content"] = fj.with_entries(BORY_SIDECAR, [_entry()]).encode()
    backup = d.add(f"_reocr-backup-20270501-{FILED}.md", d.folder["98-logs — logy a archív"],
                   BORY_SIDECAR.replace("Krvny", "Stary").encode())  # fmt: skip
    out = reocr.restore_sidecar(
        d, d.root, {"document_id": 1, "filename": FILED, "sidecar_id": side}, backup,
        dry_run=False, now=datetime(2027, 5, 3), logs_id=d.folder["98-logs — logy a archív"],
    )  # fmt: skip
    assert out["result"] == "restored"
    text = d.items[side]["content"].decode()
    assert "Stary obraz" in text and fj.entries_of(text) == [fj.clean_entry(_entry())]


async def test_a_verification_never_lands_on_a_changed_value(db, lab_env):
    """A verified entry carries the value: a row with another value under the
    same fact id (a re-OCR, a new parser) is not verified."""
    _d, src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    other = _entry(fact_id=wbc["fhir_id"], code="WBC", value_num=wbc["value_num"] + 1)
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[other]
    )
    assert res["value_changed"] == 1 and (await _fact(db, "WBC"))["verification"] == "machine"
    unit = _entry(fact_id=wbc["fhir_id"], code="WBC", value_num=wbc["value_num"], unit="mmol/l")
    res = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id, journal=[unit]
    )
    assert res["value_changed"] == 1


async def test_rewrite_then_empty_db_reindex_does_not_verify_the_new_value(db, lab_env, caller):
    """The review scenario: verify, a re-OCR rewrite carries the journal but
    reads another value, a re-index from an empty DB must not verify it."""
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    await fr.verify_fact(_Ctx(db), wbc["id"])
    old = d.items[side]["content"].decode()
    rewritten = fj.carry(old, BORY_SIDECAR.replace("...11.42", "...11.47"))
    assert fj.entries_of(rewritten)[0]["value_num"] == wbc["value_num"]
    d.items[side]["content"] = rewritten.encode()
    fresh = await _fresh_db()
    try:
        await tool.index_patient(fresh, PRIMARY_TEST_UUID)
        n_wbc = await _fact(fresh, "WBC")
        assert n_wbc["value_num"] != wbc["value_num"]
        assert n_wbc["verification"] == "machine"
    finally:
        await fresh.close()


async def test_a_stale_stored_journal_never_undoes_a_newer_written_unverify(db, lab_env):
    """journal=None reads the last-indexed journal; a WRITTEN outbox row with a
    newer unverify must still win."""
    _d, src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    wbc = await _fact(db, "WBC")
    verified = _entry(fact_id=wbc["fhir_id"], code="WBC", value_num=wbc["value_num"], at=AT1)
    meta = json.loads(doc.structured_metadata or "{}")
    meta.setdefault("curated", {})["fact_review"] = [fj.clean_entry(verified)]
    await db.update_structured_metadata(doc.id, json.dumps(meta))
    row = await db.enqueue_fact_review(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id,
        entry=_entry(fact_id=wbc["fhir_id"], code="WBC", action="unverified", at=AT2),
    )  # fmt: skip
    await db.mark_fact_reviews_written([row], patient_id=PRIMARY_TEST_UUID)
    res = await db.apply_fact_review_journal(patient_id=PRIMARY_TEST_UUID, document_id=doc.id)
    assert res["verified"] == 0 and (await _fact(db, "WBC"))["verification"] == "machine"
    # without the outbox row the stored journal alone would verify it
    assert (await db.stored_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=doc.id))[0]["action"] == "verified"  # fmt: skip


async def test_an_unreadable_journal_is_counted_never_silent(db, lab_env, caller, caplog):
    d, _src, side = lab_env
    broken = BORY_SIDECAR.replace("summary:", "fact_review: [not json\nsummary:")
    d.items[side]["content"] = broken.encode()
    stats = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert stats["journal_unreadable"] == 1
    hgb = await _fact(db, "HGB")
    with caplog.at_level("WARNING"):
        out = json.loads(await fr.verify_fact(_Ctx(db), hgb["id"]))
    assert out["drive_journal"] == "pending"  # refused: the row ended failed
    assert d.items[side]["content"] == broken.encode()  # never rewritten
    overview = await db.fact_review_outbox_overview()
    assert overview["failed"] == 1 and overview["journal_unreadable"] == 1
    assert any("journal_unreadable" in r.getMessage() for r in caplog.records)


async def test_outbox_overview_counts_pending_and_age(db, lab_env, caller):
    d, _src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    d.fail_on.add("update_text")
    await fr.verify_fact(_Ctx(db), (await _fact(db, "HGB"))["id"])
    overview = await db.fact_review_outbox_overview()
    assert overview["pending"] == 1 and overview["failed"] == 0
    assert isinstance(overview["oldest_pending_age_s"], int)
    assert set(overview) == {"pending", "written", "failed", "oldest_pending_age_s",
                             "journal_unreadable", "not_journalable"}  # fmt: skip


# ── the backfill ──────────────────────────────────────────────────────


async def test_backfill_dry_run_and_real_run(db, lab_env):
    d, src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    hgb, wbc = await _fact(db, "HGB"), await _fact(db, "WBC")
    # reviews made BEFORE the journal existed (straight in the DB)
    await db.verify_fact(wbc["id"], patient_id=PRIMARY_TEST_UUID,
                         agent_user="user:0123456789abcdef")  # fmt: skip
    await db.correct_fact(hgb["id"], patient_id=PRIMARY_TEST_UUID, agent_user="local",
                          reason="typo", value_num=99.0)  # fmt: skip
    d.writes.clear()

    dry = await tool.fact_review_backfill(db, PRIMARY_TEST_UUID, dry_run=True)
    assert dry["result"] == "previewed"
    assert dry["documents"] == [{"document_id": doc.id, "verified": 1, "corrected": 1,
                                 "already_journaled": 0}]  # fmt: skip
    assert d.writes == [] and await db.fact_review_outbox_counts(patient_id=PRIMARY_TEST_UUID) == {}

    tool._runs[PRIMARY_TEST_UUID] = {"state": "running"}
    busy = await tool.fact_review_backfill(db, PRIMARY_TEST_UUID, dry_run=False)
    assert busy["error"] == "busy" and d.writes == []
    tool._runs.pop(PRIMARY_TEST_UUID)

    real = await tool.fact_review_backfill(db, PRIMARY_TEST_UUID, dry_run=False,
                                           caller_hash="hash-abc")  # fmt: skip
    assert real["enqueued"] == 2 and real["drain"]["written"] == 2
    assert real["remaining_documents"] == 0
    assert d.writes == [("update", FILED + ".md")]
    entries = {e["code"]: e for e in fj.entries_of(d.items[side]["content"].decode())}
    assert entries["WBC"]["by"] == "0123456789ab" and entries["HGB"]["value_num"] == 99.0
    rows = await db.search_activity_log(ActivityLogQuery(patient_id=PRIMARY_TEST_UUID, limit=20))
    (row,) = [r for r in rows if r.tool_name == "curated_fact_review_backfill"]
    assert "@" not in row.input_summary + row.output_summary
    assert "99" not in row.output_summary.replace('"remaining_documents": 0', "")

    again = await tool.fact_review_backfill(db, PRIMARY_TEST_UUID, dry_run=True)
    assert again["totals"]["already_journaled"] == 2
    assert again["totals"]["documents_to_journal"] == 0
    # idempotent also against the sidecar alone (a fresh outbox, e.g. another DB)
    await db.db.execute("UPDATE fact_review_outbox SET state = 'failed'")
    await db.db.commit()
    await tool.index_patient(db, PRIMARY_TEST_UUID, force_ids={doc.id})
    d.writes.clear()
    third = await tool.fact_review_backfill(db, PRIMARY_TEST_UUID, dry_run=False)
    assert third["enqueued"] == 0 and d.writes == []


async def test_backfill_tool_is_admin_only_and_needs_a_slug(db):
    tok = _verified_caller_is_admin.set(False)
    try:
        out = json.loads(await tool.curated_fact_review_backfill(_Ctx(db), "x"))
    finally:
        _verified_caller_is_admin.reset(tok)
    assert out["error"] == "forbidden"
    tok = _verified_caller_is_admin.set(True)
    try:
        out = json.loads(await tool.curated_fact_review_backfill(_Ctx(db), None))
    finally:
        _verified_caller_is_admin.reset(tok)
    assert out == {"error": "patient_slug_required"}


# ── locks and classification ──────────────────────────────────────────


def test_journal_module_writes_only_through_update_text():
    tree = ast.parse((SRC / "curated" / "fact_review_journal.py").read_text(encoding="utf-8"))
    attrs = {
        n.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    writes = {"create_text", "move_rename", "upload_original", "create_folder", "trash_canary",
              "upload", "update", "trash_file", "rename_file", "move_file"}  # fmt: skip
    assert attrs & writes == set()
    # its only Drive write; contract_writes() is held by tools/curated.py (#919 pattern)
    assert "update_text" in attrs and "contract_writes" not in attrs


def test_the_outbox_is_classified_for_data_rights_and_vocab():
    from oncofiles import data_rights, vocab

    rule = next(r for r in data_rights.REGISTRY if r.table == "fact_review_outbox")
    assert rule.export is True
    order = [r.table for r in data_rights.REGISTRY]
    assert order.index("fact_review_outbox") < order.index("documents")
    assert vocab.COLUMN_DOMAINS[("fact_review_outbox", "state")] == "fact_review_outbox_state"


def test_the_backfill_is_an_operator_tool():
    from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS

    assert "curated_fact_review_backfill" in OPERATOR_TOOLS
    assert "curated_fact_review_backfill" not in USER_TOOLS


def test_index_version_was_bumped_for_the_journal():
    assert indexer.INDEX_VERSION >= 28
    assert re.search(r"v28: .*fact review journal", (SRC / "curated" / "indexer.py").read_text())
