"""#1395: update_clinical_record never edits a document or reviewed fact's content
in place; value / unit / date changes go through correct_fact. Synthetic data only."""

from __future__ import annotations

import json

import pytest

from oncofiles.models import ClinicalRecord
from oncofiles.tools import fact_review as fr
from oncofiles.tools.clinical_records import (
    CORRECTABLE_FIELDS,
    FACT_CONTENT_FIELDS,
    needs_correction_path,
    update_clinical_record,
)
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_fact_review import _Ctx, _hash_key, _row, _seed, caller  # noqa: F401

pytestmark = pytest.mark.usefixtures("caller")


async def _set(db, fact_id: int, **cols) -> None:
    sets = ", ".join(f"{c} = ?" for c in cols)
    await db.db.execute(
        f"UPDATE clinical_records SET {sets} WHERE id = ?", (*cols.values(), fact_id)
    )
    await db.db.commit()


async def _update(db, fact_id: int, **kw) -> dict:
    return json.loads(
        await update_clinical_record(_Ctx(db), record_id=fact_id, source="mcp-claude", **kw)
    )


@pytest.mark.parametrize("verification", ["machine", "verified", "corrected"])
async def test_value_change_of_a_document_fact_is_refused(db, verification):
    ids = await _seed(db)
    if verification != "machine":
        await _set(db, ids["HGB"], verification=verification)
    before = await _row(db, ids["HGB"])
    audits = len(await db.list_clinical_record_audit(ids["HGB"]))
    out = await _update(db, ids["HGB"], value_num=99.0, unit="g/dl", reason="typo")
    assert out["error"] == "use_correct_fact"
    assert out["fields"] == ["unit", "value_num"]
    assert out["correct_fact_fields"] == ["value_num", "unit"]
    after = await _row(db, ids["HGB"])
    assert after == before  # nothing written, the label still matches the value
    assert len(await db.list_clinical_record_audit(ids["HGB"])) == audits


@pytest.mark.parametrize(
    "field,value",
    [
        ("param", "Hb"),
        ("ref_range_low", 1.0),
        ("ref_range_high", 9.0),
        ("record_type", "vital"),
        ("source_document_id", 1),
        ("metadata_json", "{}"),
        ("occurred_at", "2027-03-01"),
        ("value_text", "high"),
    ],  # fmt: skip
)
async def test_every_content_field_is_locked_on_a_document_fact(db, field, value):
    ids = await _seed(db)
    before = await _row(db, ids["PLT"])
    out = await _update(db, ids["PLT"], **{field: value})
    assert out["error"] == "use_correct_fact" and out["fields"] == [field]
    assert await _row(db, ids["PLT"]) == before


async def test_extractor_row_left_unverified_is_still_locked(db):
    ids = await _seed(db)
    await _set(db, ids["HGB"], verification="unverified")
    out = await _update(db, ids["HGB"], value_num=1.0)
    assert out["error"] == "use_correct_fact"


async def test_status_still_updates_in_place_on_a_document_fact(db):
    ids = await _seed(db)
    out = await _update(db, ids["HGB"], status="reviewed with doctor")
    assert out["status"] == "updated" and out["changed_fields"] == ["status"]
    row = await _row(db, ids["HGB"])
    assert row["status"] == "reviewed with doctor"
    assert row["value_num"] == 121.0 and row["verification"] == "machine"


async def test_correct_fact_keeps_the_original_in_the_chain(db):
    ids = await _seed(db)
    await _set(db, ids["HGB"], verification="verified")
    assert (await _update(db, ids["HGB"], value_num=127.0))["error"] == "use_correct_fact"
    out = json.loads(
        await fr.correct_fact(_Ctx(db), ids["HGB"], reason="misread digit", value_num=127.0)
    )
    new = await _row(db, out["fact"]["id"])
    assert new["verification"] == "corrected" and new["value_num"] == 127.0
    origin = json.loads(new["metadata_json"])["corrected_from"]
    assert origin["fact_id"] == ids["HGB"] and origin["verification"] == "verified"
    old = await _row(db, origin["fact_id"])
    assert old["value_num"] == 121.0 and old["deleted_at"] is not None


async def test_assistant_entered_unverified_row_is_a_plain_update(db):
    stored = await db.insert_clinical_record(
        ClinicalRecord(patient_id=PRIMARY_TEST_UUID, record_type="lab", param="CEA",
                       value_num=3.1, unit="ng/mL", occurred_at="2027-02-01", source="mcp-claude")
    )  # fmt: skip
    await _set(db, stored.id, verification="unverified", extracted_by="assistant:claude")
    out = await _update(db, stored.id, value_num=3.4, reason="typo")
    assert out["status"] == "updated" and out["changed_fields"] == ["value_num"]
    row = await _row(db, stored.id)
    assert row["value_num"] == 3.4 and row["verification"] == "unverified"


async def test_assistant_row_a_person_verified_is_locked(db):
    stored = await db.insert_clinical_record(
        ClinicalRecord(patient_id=PRIMARY_TEST_UUID, record_type="lab", param="CEA",
                       value_num=3.1, unit="ng/mL", source="mcp-claude")
    )  # fmt: skip
    await _set(db, stored.id, verification="verified", extracted_by="assistant:claude")
    assert (await _update(db, stored.id, value_num=9.9))["error"] == "use_correct_fact"


async def test_legacy_manual_row_labelled_machine_is_locked(db):
    """Rows stored before #1387 carry the column default ``machine``."""
    stored = await db.insert_clinical_record(
        ClinicalRecord(patient_id=PRIMARY_TEST_UUID, record_type="lab", param="CEA",
                       value_num=3.1, unit="ng/mL", source="manual")
    )  # fmt: skip
    row = await _row(db, stored.id)
    if row["verification"] != "machine":
        pytest.skip("insert no longer defaults to machine (#1387)")
    assert (await _update(db, stored.id, value_num=9.9))["error"] == "use_correct_fact"


def test_rule_table():
    assert needs_correction_path("machine", None)
    assert needs_correction_path("verified", "assistant:claude")
    assert needs_correction_path("corrected", None)
    assert needs_correction_path("unverified", "rule:test")
    assert needs_correction_path("unverified", "llm-lab-v12/model")
    assert not needs_correction_path("unverified", "assistant:chatgpt")
    assert not needs_correction_path("unverified", None)
    assert not needs_correction_path(None, None)
    assert set(CORRECTABLE_FIELDS) <= FACT_CONTENT_FIELDS
    assert "status" not in FACT_CONTENT_FIELDS
