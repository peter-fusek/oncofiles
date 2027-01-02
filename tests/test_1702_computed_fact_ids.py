"""#1702: a fact stored without an id of its own is found by the id readers see.

Synthetic data only: two invented patients, invented values.
"""

from __future__ import annotations

from oncofiles.fhir.ids import derived_id
from oncofiles.fhir.search import PatientIndex
from oncofiles.fhir.store import load_patient
from tests.helpers import PRIMARY_TEST_UUID as JANA
from tests.test_fact_review import BOB_DOC, BOB_SLUG, DOC, _lab, _seed
from tests.test_fact_review import BOB_UUID as BOB


async def _without_stored_id(db) -> tuple[int, str]:
    """(row id, the id readers compute for it) of one fact of an older row."""
    row = (await _seed(db))["HGB"]
    await db.db.execute("UPDATE clinical_records SET fhir_id = NULL WHERE id = ?", (row,))
    await db.db.commit()
    return row, (await db.fact_ids_for_rows(patient_id=JANA, row_ids=[row]))[row]


async def test_a_review_finds_the_fact_by_its_computed_id(db):
    row, fact_id = await _without_stored_id(db)
    found = await db.find_reviewable_fact(fact_id, patient_id=JANA)
    assert found["id"] == row
    done = await db.verify_fact(fact_id, patient_id=JANA, agent_user="synthetic-reviewer")
    assert done["status"] == "verified" and done["fact"]["id"] == row


async def test_another_patient_and_an_unknown_id_find_nothing(db):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, 'Bob Synthetic')",
        (BOB, BOB_SLUG),
    )
    await _seed(db, pid=BOB, doc=BOB_DOC)
    _row, fact_id = await _without_stored_id(db)
    assert await db.find_reviewable_fact(fact_id, patient_id=BOB) is None
    unknown = derived_id("clinical_records", "nothing")
    assert await db.find_reviewable_fact(unknown, patient_id=JANA) is None
    assert PatientIndex(await load_patient(db, BOB)).get("Observation", fact_id) is None


async def test_fhir_reads_the_same_resource_by_either_id(db):
    row, fact_id = await _without_stored_id(db)
    index = PatientIndex(await load_patient(db, JANA))
    own = index.get("Observation", derived_id("clinical_records", row))
    assert own is not None and index.get("Observation", fact_id) is own
    assert index.get("Condition", fact_id) is None


async def test_two_facts_sharing_a_key_are_never_found_by_a_computed_id(db):
    """Their computed ids change places when one is reviewed: a repeated review
    must never land on the other one."""
    await _seed(db, facts=[_lab("HGB", 121.0), _lab("HGB", 133.0)])
    async with db.db.execute(
        "SELECT id FROM clinical_records WHERE source_document_id = ? ORDER BY id", (DOC,)
    ) as cur:
        first, second = [r[0] for r in await cur.fetchall()]
    await db.db.execute("UPDATE clinical_records SET fhir_id = NULL")
    await db.db.commit()
    ids = await db.fact_ids_for_rows(patient_id=JANA, row_ids=[first, second])
    for row in (first, second):
        for _again in range(2):
            out = await db.verify_fact(ids[row], patient_id=JANA, agent_user="synthetic-reviewer")
            assert out == {"status": "not_found"}
        assert PatientIndex(await load_patient(db, JANA)).get("Observation", ids[row]) is None
    await db.verify_fact(second, patient_id=JANA, agent_user="synthetic-reviewer")  # by row id
    other = await db.find_reviewable_fact(first, patient_id=JANA)
    assert other["verification"] != "verified"


async def test_a_repeated_review_by_the_computed_id_stays_on_its_fact(db):
    row, fact_id = await _without_stored_id(db)
    for status in ("verified", "already_verified"):
        out = await db.verify_fact(fact_id, patient_id=JANA, agent_user="synthetic-reviewer")
        assert out["status"] == status and out["fact"]["id"] == row
