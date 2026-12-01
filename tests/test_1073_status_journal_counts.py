"""``curated_folder_status`` shows the patient's fact review journal queue
(#1073 G2): counts per state only, this patient only, absent when the patient
never had a review, and a failed count read never breaks the status answer.
Synthetic data only."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OTHER_UUID = "00000000-0000-4000-8000-0000000b0b01"


async def _doc(db, file_id: str, pid: str = PRIMARY_TEST_UUID) -> int:
    doc = await db.insert_document(make_doc(file_id=file_id), patient_id=pid)
    return doc.id


async def _queue(db, doc_id: int, pid: str = PRIMARY_TEST_UUID) -> int:
    entry = {"fact_id": "f-1", "code": "HGB", "day": "2031-04-02", "action": "verified"}
    return await db.enqueue_fact_review(patient_id=pid, document_id=doc_id, entry=entry)


async def test_no_reviews_means_no_journal_block(db):
    status = await tool.run_status(db, PRIMARY_TEST_UUID)
    assert "fact_review_journal" not in status


async def test_counts_per_state_for_this_patient(db):
    d1 = await _doc(db, "g2-a")
    d2 = await _doc(db, "g2-b")
    r1 = await _queue(db, d1)
    await _queue(db, d2)
    r3 = await _queue(db, d2)
    await db.mark_fact_reviews_written([r1], patient_id=PRIMARY_TEST_UUID)
    await db.mark_fact_reviews_failed([r3], patient_id=PRIMARY_TEST_UUID,
                                      error="journal_unreadable", permanent=True)  # fmt: skip

    block = (await tool.run_status(db, PRIMARY_TEST_UUID))["fact_review_journal"]
    for state in ("pending", "written", "failed"):
        assert block[state] == 1, state
    assert set(block) == {"pending", "written", "failed", "note"}
    assert "f-1" not in json.dumps(block) and "HGB" not in json.dumps(block)


async def test_another_patients_reviews_are_not_counted(db):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_UUID, "g2-other", "Test Other"),
    )
    await db.db.commit()
    await _queue(db, await _doc(db, "g2-other-f", OTHER_UUID), OTHER_UUID)

    assert "fact_review_journal" not in await tool.run_status(db, PRIMARY_TEST_UUID)
    other = (await tool.run_status(db, OTHER_UUID))["fact_review_journal"]
    assert other["pending"] == 1


async def test_a_failed_count_read_keeps_the_status_answer(db):
    with patch.object(db, "fact_review_outbox_counts", AsyncMock(side_effect=RuntimeError)):
        status = await tool.run_status(db, PRIMARY_TEST_UUID)
    assert status["state"] in {"none", "done"}
    assert "fact_review_journal" not in status


async def test_the_tool_answer_carries_the_block(db):
    await _queue(db, await _doc(db, "g2-c"))
    resolve = AsyncMock(return_value=PRIMARY_TEST_UUID)
    with patch.object(tool, "_get_db", return_value=db), \
         patch.object(tool, "_resolve_patient_id", resolve):  # fmt: skip
        out = json.loads(await tool.curated_folder_status(None))
    assert out["fact_review_journal"]["pending"] == 1
