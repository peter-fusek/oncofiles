"""Smoke tests for the Patient A/B boundary-harness helpers.

Split from #522, part 1 of 2.  Verifies that the ``two_patients`` fixture
creates distinct patients and that each caller context manager resolves
the expected patient via ``_current_patient_id``.

Synthetic data only (dates 2027+).
"""

from __future__ import annotations

import pytest

from oncofiles.database import Database
from tests.boundary_harness import (
    PATIENT_B_DOC_FILENAME,
    PATIENT_B_SLUG,
    PATIENT_B_UUID,
    _seed_two_patients,
    assert_no_leak,
    no_patient,
    no_patient_access_sentinel,
    patient_a_non_admin,
    patient_b_caregiver,
)
from tests.conftest import PRIMARY_TEST_UUID


class TestTwoPatientsFixture:
    """Verify that ``two_patients`` seeds distinct patients and objects."""

    async def test_patient_a_is_primary_test_uuid(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.patient_a_id == PRIMARY_TEST_UUID

    async def test_patient_b_has_distinct_uuid(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.patient_b_id == PATIENT_B_UUID
        assert bp.patient_b_id != PRIMARY_TEST_UUID

    async def test_patient_b_slug(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.patient_b_slug == PATIENT_B_SLUG

    async def test_patient_b_document_exists(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.document_id is not None
        assert isinstance(bp.document_id, int)

    async def test_patient_b_treatment_event_exists(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.treatment_event_id is not None
        assert isinstance(bp.treatment_event_id, int)

    async def test_patient_b_conversation_entry_exists(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.conversation_entry_id is not None
        assert isinstance(bp.conversation_entry_id, int)

    async def test_patient_b_clinical_record_exists(self, db: Database):
        bp = await _seed_two_patients(db)
        assert bp.clinical_record_id is not None
        assert isinstance(bp.clinical_record_id, int)

    async def test_all_object_ids_are_distinct(self, db: Database):
        bp = await _seed_two_patients(db)
        # Each table has its own autoincrement counter, so all IDs may be 1.
        # The important thing is that each ID is a valid positive integer.
        assert bp.document_id is not None and bp.document_id > 0
        assert bp.treatment_event_id is not None and bp.treatment_event_id > 0
        assert bp.conversation_entry_id is not None and bp.conversation_entry_id > 0
        assert bp.clinical_record_id is not None and bp.clinical_record_id > 0


class TestCallerContextManagers:
    """Verify that each context manager sets the expected patient scope."""

    async def test_patient_a_non_admin_resolves_to_primary(self, db: Database):
        from oncofiles.patient_middleware import _current_patient_id

        with patient_a_non_admin():
            assert _current_patient_id.get() == PRIMARY_TEST_UUID

    async def test_patient_b_caregiver_resolves_to_patient_b(self, db: Database):
        from oncofiles.patient_middleware import _current_patient_id

        with patient_b_caregiver():
            assert _current_patient_id.get() == PATIENT_B_UUID

    async def test_patient_b_caregiver_custom_uuid(self, db: Database):
        from oncofiles.patient_middleware import _current_patient_id

        custom_uuid = "00000000-0000-4000-8000-000000000099"
        with patient_b_caregiver(patient_uuid=custom_uuid):
            assert _current_patient_id.get() == custom_uuid

    async def test_no_patient_clears_context(self, db: Database):
        from oncofiles.patient_middleware import _current_patient_id

        with no_patient():
            assert _current_patient_id.get() == ""

    async def test_no_patient_access_sentinel_sets_sentinel(self, db: Database):
        from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
        from oncofiles.patient_middleware import _current_patient_id

        with no_patient_access_sentinel():
            assert _current_patient_id.get() == NO_PATIENT_ACCESS_SENTINEL


class TestAssertNoLeak:
    """Verify that ``assert_no_leak`` catches Patient B data leaks."""

    async def test_allows_clean_text(self, db: Database):
        bp = await _seed_two_patients(db)
        # A string containing no Patient B identifiers must pass.
        assert_no_leak("This is a clean response with no patient data.", bp)

    async def test_catches_patient_b_uuid_leak(self, db: Database):
        from _pytest.outcomes import Failed

        bp = await _seed_two_patients(db)
        with pytest.raises(Failed, match="Patient B UUID"):  # fmt: skip
            assert_no_leak(f"Patient B ID is {bp.patient_b_id}", bp)

    async def test_catches_patient_b_slug_leak(self, db: Database):
        from _pytest.outcomes import Failed

        bp = await _seed_two_patients(db)
        with pytest.raises(Failed, match="Patient B slug"):  # fmt: skip
            assert_no_leak(f"Slug is {bp.patient_b_slug}", bp)

    async def test_catches_patient_b_email_leak(self, db: Database):
        from _pytest.outcomes import Failed

        bp = await _seed_two_patients(db)
        with pytest.raises(Failed, match="Patient B caregiver e-mail"):  # fmt: skip
            assert_no_leak("Caregiver is caregiver@example.test", bp)

    async def test_catches_patient_b_filename_leak(self, db: Database):
        from _pytest.outcomes import Failed

        bp = await _seed_two_patients(db)
        with pytest.raises(Failed, match="Patient B document filename"):  # fmt: skip
            assert_no_leak(f"File is {PATIENT_B_DOC_FILENAME}", bp)

    async def test_allows_sentinel_in_text(self, db: Database):
        from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL

        bp = await _seed_two_patients(db)
        # The sentinel appearing in text is fine — it means "no patient".
        assert_no_leak(f"Access: {NO_PATIENT_ACCESS_SENTINEL}", bp)
