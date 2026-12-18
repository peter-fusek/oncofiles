# ruff: noqa: F811  (pytest fixtures imported from test_1052_fact_review_journal)
"""#1108: lesion link decisions are journaled into the curated Drive sidecar.

``confirm_lesion_link`` (#1102) stores a person's confirm / reject decision in
``lesion_link_reviews``; it is also written into the LATER lesion's sidecar
(front-matter key ``lesion_link_review``) through the ``fact_review_outbox``,
carried through rewrites, and restored into the DB after a rebuild from an
empty database (newest ``at`` wins, the DB wins when newer).

Synthetic data only: invented labels, organs and dates in 2027+.
"""

from __future__ import annotations

import json
import re
import uuid

from oncofiles import lesion_links
from oncofiles.curated import fact_review_journal as fj
from oncofiles.curated import indexer
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import curated as tool
from oncofiles.tools import fact_review as fr
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_1052_fact_review_journal import (  # noqa: F401  (fixtures)
    CARER,
    SRC,
    _body,
    _Ctx,
    _fresh_db,
    _hash_key,
    _no_curated_state,
    caller,
    lab_env,
)
from tests.test_1102_lesion_links import (
    DOC_EARLY,
    EARLY_DAY,
    LATE_DAY,
    NEAR_PRIOR,
    SEG_NEAR,
    _doc,
    _early,
    _late,
    _lesion,
    _lesions,
)
from tests.test_clinical_facts import BORY_SIDECAR

LINK_ID = str(uuid.UUID(int=7))
AT1, AT2 = "2031-02-17T09:41:00Z", "2031-02-18T09:41:00Z"


def _entry(**kw) -> dict:
    base = {"link_id": LINK_ID, "earlier_key": "CT|2027-05-06|hrudnik|hepar s6|hepar|s6|",
            "later_key": "CT|2027-08-12|hrudnik|hepar s5|hepar|s5|", "decision": "confirmed",
            "proposed_as": "candidate", "match_reason": "adjacent_segment", "at": AT1,
            "by": "abcdefabcdef"}  # fmt: skip
    base.update(kw)
    return base


def _lesion_line(text: str) -> str:
    return next(ln for ln in text.split("\n") if ln.startswith("lesion_link_review:"))


def _front_without_lesion(text: str) -> list[str]:
    front = text.split("\n---", 1)[0]
    return [ln for ln in front.split("\n") if not ln.startswith("lesion_link_review:")]


# ── pure: the second journal line ────────────────────────────────────────


def test_with_entries_adds_the_lesion_line_and_keeps_every_other_byte():
    with_fact = fj.with_entries(BORY_SIDECAR, [{
        "fact_id": "abcdefab-cdef-fabc-adef-abcdefabcdef", "code": "HGB", "day": "2027-04-14",
        "action": "verified", "at": AT1, "by": "abcdefabcdef",
    }])  # fmt: skip
    out = fj.with_entries(with_fact, [_entry()])
    assert _body(out) == _body(BORY_SIDECAR)
    assert _front_without_lesion(out) == _front_without_lesion(with_fact)
    assert fj.read_lesion_journal(out) == ([fj.clean_lesion_entry(_entry())], False)
    assert len(fj.entries_of(out)) == 1  # the fact journal is untouched
    assert fj.with_entries(out, [_entry()]) is None  # idempotent
    # one entry per link, the newer decision wins
    newer = fj.with_entries(out, [_entry(decision="rejected", at=AT2)])
    (e,) = fj.read_lesion_journal(newer)[0]
    assert e["decision"] == "rejected"
    assert fj.with_entries(newer, [_entry(at=AT1)]) is None  # an older one never wins


def test_carry_and_content_sha_cover_the_lesion_line():
    text = fj.with_entries(BORY_SIDECAR, [_entry()])
    rewritten = BORY_SIDECAR.replace("Krvny", "Novy")
    carried = fj.carry(text, rewritten)
    assert fj.read_lesion_journal(carried)[0] == [fj.clean_lesion_entry(_entry())]
    # a journal write never voids a #678 re-read key
    assert fj.content_sha(text.encode()) == fj.content_sha(BORY_SIDECAR.encode())


def test_invalid_lesion_entries_are_dropped_and_never_taken_for_fact_reviews():
    for bad in (_entry(link_id="not-a-uuid"), _entry(decision="maybe"),
                _entry(proposed_as="other"), _entry(at="yesterday"), _entry(by=CARER),
                _entry(earlier_key="x@example.com"), _entry(later_key="a\nb"),
                _entry(earlier_key="")):  # fmt: skip
        assert fj.clean_lesion_entry(bad) is None
    assert fj.clean_lesion_entry(_entry(match_reason="invented"))["match_reason"] is None
    assert fj.clean_entry(_entry()) is None  # a fact review needs a fact_id
    assert fj.is_lesion_entry(_entry()) and not fj.is_lesion_entry({"fact_id": "x"})


def test_lesion_line_unreadable_is_reported():
    broken = BORY_SIDECAR.replace("\n---", "\nlesion_link_review: {not json\n---", 1)
    assert fj.read_lesion_journal(broken) == ([], True)


def test_codes_match_the_lesion_link_module():
    assert fj.LESION_DECISIONS == lesion_links.DECISIONS
    assert fj.LESION_RULES == lesion_links.RULES
    assert fj.LESION_MATCH_REASONS == lesion_links.MATCH_REASONS


def test_index_version_was_bumped_for_the_lesion_journal():
    assert indexer.INDEX_VERSION >= 32
    text = (SRC / "curated" / "indexer.py").read_text()
    assert re.search(r"v32: .*lesion link decisions", text)


# ── the tool, the outbox and the rebuild ─────────────────────────────────


async def _curated_doc(db) -> int:
    async with db.db.execute(
        "SELECT id FROM documents WHERE patient_id = ? AND file_id LIKE 'gdrive:%' "
        "AND structured_metadata LIKE '%sidecar_id%' AND deleted_at IS NULL",
        (PRIMARY_TEST_UUID,),
    ) as cur:
        (row,) = await cur.fetchall()
    return row[0]


async def _seed_pair(db) -> int:
    """An earlier examination (plain document) and a later one whose lesion
    sits on the curated document of ``lab_env`` (it has a sidecar)."""
    later_doc = await _curated_doc(db)
    await _doc(db, DOC_EARLY, EARLY_DAY)
    await _lesion(db, DOC_EARLY, _early())
    await _lesion(db, later_doc, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    return later_doc


async def _link(db) -> dict:
    overview = json.loads(await cf.imaging_overview(_Ctx(db)))
    (late,) = _lesions(overview)[LATE_DAY]
    (link,) = late["lesion_links"]
    return link


async def _active_reviews(db) -> list[dict]:
    return await db.lesion_link_reviews(patient_id=PRIMARY_TEST_UUID)


async def test_confirm_writes_the_decision_into_the_later_sidecar(db, lab_env, caller):
    d, src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    await _seed_pair(db)
    link = await _link(db)
    original, old_side = d.items[src]["content"], d.items[side]["content"].decode()
    d.writes.clear()

    out = json.loads(await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True))
    assert out["status"] == "confirmed" and out["drive_journal"] == "written"
    assert out["stored"] == "db_and_drive_journal"
    assert d.writes == [("update", d.items[side]["name"])]  # only the sidecar
    assert d.items[src]["content"] == original
    new_side = d.items[side]["content"].decode()
    assert _body(new_side) == _body(old_side)
    assert _front_without_lesion(new_side) == _front_without_lesion(old_side)
    ((e,), unreadable) = fj.read_lesion_journal(new_side)
    assert not unreadable
    (row,) = await _active_reviews(db)
    assert e["link_id"] == link["link_id"] == row["link_uuid"]
    assert (e["earlier_key"], e["later_key"]) == (row["earlier_key"], row["later_key"])
    assert e["decision"] == "confirmed" and e["proposed_as"] == "candidate"
    line = _lesion_line(new_side)
    assert CARER not in line and "@" not in line and "fact-" not in line

    # a rejection replaces the entry (one per link)
    out = json.loads(await fr.confirm_lesion_link(_Ctx(db), link["link_id"], False))
    assert out["drive_journal"] == "written"
    ((e,), _) = fj.read_lesion_journal(d.items[side]["content"].decode())
    assert e["decision"] == "rejected"


async def test_drive_down_keeps_the_decision_pending_until_the_drain(db, lab_env, caller):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    await _seed_pair(db)
    link = await _link(db)
    d.fail_on.add("update_text")
    out = json.loads(await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True))
    assert out["status"] == "confirmed" and out["drive_journal"] == "pending"
    assert fj.read_lesion_journal(d.items[side]["content"].decode())[0] == []
    d.fail_on.clear()
    await tool.drain_fact_review_outboxes(db)
    assert fj.read_lesion_journal(d.items[side]["content"].decode())[0][0]["decision"] == (
        "confirmed"
    )
    # a lesion entry in the outbox is never taken for a fact review
    restored = await db.apply_fact_review_journal(
        patient_id=PRIMARY_TEST_UUID, document_id=await _curated_doc(db)
    )
    assert restored["unmatched"] == 0


async def test_a_rebuild_from_an_empty_db_restores_the_decision(db, lab_env, caller):
    d, _src, _side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    await _seed_pair(db)
    link = await _link(db)
    out = json.loads(await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True))
    track = out["lesion_track_id"]

    fresh = await _fresh_db()
    try:
        stats = await tool.index_patient(fresh, PRIMARY_TEST_UUID)
        # the lesions are not extracted yet: the decision waits in the journal
        assert stats["lesion_link_reviews"]["unresolved"] == 1
        assert await fresh.lesion_link_reviews(patient_id=PRIMARY_TEST_UUID) == []
        await _seed_pair(fresh)  # the clinical extraction brings the lesions back
        res = await fresh.apply_lesion_link_journal(patient_id=PRIMARY_TEST_UUID)
        assert res["restored"] == 1
        (row,) = await fresh.lesion_link_reviews(patient_id=PRIMARY_TEST_UUID)
        assert row["link_uuid"] == link["link_id"] and row["decision"] == "confirmed"
        again = await _link(fresh)
        assert again["status"] == "confirmed"
        overview = json.loads(await cf.imaging_overview(_Ctx(fresh)))
        (late,) = _lesions(overview)[LATE_DAY]
        assert late["lesion_track_id"] == track  # the same track as before the rebuild
        async with fresh.db.execute(
            "SELECT decided_by FROM lesion_link_reviews WHERE patient_id = ?",
            (PRIMARY_TEST_UUID,),
        ) as cur:
            (by,) = [r[0] for r in await cur.fetchall()]
        assert by.startswith("journal:") and "@" not in by
        # converges: nothing restored twice, nothing written to Drive
        d.writes.clear()
        res = await fresh.apply_lesion_link_journal(patient_id=PRIMARY_TEST_UUID)
        assert res["restored"] == 0 and res["unchanged"] == 1
        assert d.writes == []
    finally:
        await fresh.close()


async def test_a_newer_db_decision_wins_over_an_older_journal(db, lab_env, caller):
    d, _src, side = lab_env
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    later_doc = await _seed_pair(db)
    link = await _link(db)
    await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True)
    # an older sidecar entry saying "rejected" (e.g. a stale copy)
    (row,) = await _active_reviews(db)
    old = _entry(link_id=row["link_uuid"], earlier_key=row["earlier_key"],
                 later_key=row["later_key"], decision="rejected",
                 at="2031-01-09T08:13:00Z")  # fmt: skip
    meta = {"curated": {"sidecar_id": side, "lesion_link_review": [old]}}
    await db.db.execute(
        "UPDATE documents SET structured_metadata = ? WHERE id = ?", (json.dumps(meta), later_doc)
    )
    # the DB decision was made after that entry (invented time)
    await db.db.execute(
        "UPDATE lesion_link_reviews SET created_at = '2031-03-21T07:52:00Z' WHERE id = ?",
        (row["id"],),
    )
    await db.db.commit()
    res = await db.apply_lesion_link_journal(patient_id=PRIMARY_TEST_UUID)
    assert res["restored"] == 0 and res["kept_newer"] == 1
    (now,) = await _active_reviews(db)
    assert now["decision"] == "confirmed"


async def test_confirm_on_a_plain_document_stays_db_only(db, caller):
    from tests.test_1102_lesion_links import _two_exams

    await _two_exams(db, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    link = await _link(db)
    out = json.loads(await fr.confirm_lesion_link(_Ctx(db), link["link_id"], True))
    assert out["stored"] == "db_only" and "drive_journal" not in out
    assert await db.fact_review_outbox_counts(patient_id=PRIMARY_TEST_UUID) == {}
