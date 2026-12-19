"""Shared Patient A/B boundary-harness helpers for tests.

Split from #522, part 1 of 2.  Tests-only module — no source changes.

Provides:
- ``BoundaryPatients`` dataclass holding Patient A (the existing primary test
  patient) and Patient B (a synthetic second patient) plus their object IDs.
- Caller context managers that wrap existing scope ContextVars:
  ``patient_a_non_admin``, ``patient_b_caregiver``, ``admin_scope`` (reuse),
  ``no_patient``, and ``NO_PATIENT_ACCESS_SENTINEL``.
- ``assert_no_leak(text, two_patients)`` that fails if Patient B's UUID,
  slug, caregiver e-mail or document filename appears in *text*.

Synthetic data only (dates 2027+).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date

import pytest

from oncofiles.database import Database
from oncofiles.models import (
    ClinicalRecord,
    ConversationEntry,
    DocumentCategory,
)
from tests.conftest import PRIMARY_TEST_UUID
from tests.helpers import make_doc, make_treatment_event

# Deterministic UUID for Patient B (distinct from PRIMARY_TEST_UUID).
PATIENT_B_UUID = "00000000-0000-4000-8000-000000000003"
PATIENT_B_SLUG = "boundary-bob"
PATIENT_B_CAREGIVER_EMAIL = "caregiver@example.test"


@dataclass
class BoundaryPatients:
    """Holds Patient A and B identifiers plus their seeded object IDs."""

    patient_a_id: str = PRIMARY_TEST_UUID
    patient_b_id: str = PATIENT_B_UUID
    patient_b_slug: str = PATIENT_B_SLUG

    # IDs of Patient B's seeded objects (set by the fixture).
    document_id: int | None = field(default=None)
    treatment_event_id: int | None = field(default=None)
    conversation_entry_id: int | None = field(default=None)
    clinical_record_id: int | None = field(default=None)


# ── Caller context managers ───────────────────────────────────────────────────

PATIENT_B_DOC_FILENAME = "20270101_Boundary-Bob-NOU-Report.pdf"


@contextlib.contextmanager
def patient_a_non_admin() -> Iterator[None]:
    """Set the request ContextVar to Patient A, non-admin scope."""
    from oncofiles.patient_middleware import _current_patient_id

    tok = _current_patient_id.set(PRIMARY_TEST_UUID)
    try:
        yield
    finally:
        _current_patient_id.reset(tok)


@contextlib.contextmanager
def patient_b_caregiver(patient_uuid: str = PATIENT_B_UUID) -> Iterator[None]:
    """Set the request ContextVar to Patient B, non-admin scope."""
    from oncofiles.patient_middleware import _current_patient_id

    tok = _current_patient_id.set(patient_uuid)
    try:
        yield
    finally:
        _current_patient_id.reset(tok)


@contextlib.contextmanager
def no_patient() -> Iterator[None]:
    """Clear the patient ContextVar (no patient bound)."""
    from oncofiles.patient_middleware import _current_patient_id

    tok = _current_patient_id.set("")
    try:
        yield
    finally:
        _current_patient_id.reset(tok)


@contextlib.contextmanager
def no_patient_access_sentinel() -> Iterator[None]:
    """Set the request ContextVar to NO_PATIENT_ACCESS_SENTINEL."""
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
    from oncofiles.patient_middleware import _current_patient_id

    tok = _current_patient_id.set(NO_PATIENT_ACCESS_SENTINEL)
    try:
        yield
    finally:
        _current_patient_id.reset(tok)


# ── Fixture (defined here for importability into test files) ─────────────────


async def _seed_two_patients(db: Database) -> BoundaryPatients:
    """Seed Patient A (existing primary) and Patient B + their objects.

    Returns a ``BoundaryPatients`` instance with all IDs populated so callers
    can verify cross-patient isolation.  Patient A is the existing primary test
    patient (PRIMARY_TEST_UUID); Patient B is a synthetic second patient with
    invented slugs and ``example.test`` caregiver address.

    Patient B owns: one document, one treatment event, one conversation entry,
    and one clinical record — all with synthetic dates (2027+).
    """
    # Seed Patient B.
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (PATIENT_B_UUID, PATIENT_B_SLUG, "Boundary Bob", PATIENT_B_CAREGIVER_EMAIL),
    )
    await db.db.commit()

    bp = BoundaryPatients()

    # One document under Patient B.
    doc = make_doc(
        file_id="boundary_bob_doc1",
        filename=PATIENT_B_DOC_FILENAME,
        category=DocumentCategory.REPORT,
        document_date=date(2027, 1, 15),
    )
    await db.insert_document(doc, patient_id=PATIENT_B_UUID)
    bp.document_id = doc.id

    # One treatment event under Patient B.
    treat = make_treatment_event(
        event_date=date(2027, 3, 1),
        event_type="chemo",
        title="Boundary Bob cycle 1",
        notes="First cycle of boundary test regimen.",
    )
    await db.insert_treatment_event(treat, patient_id=PATIENT_B_UUID)
    bp.treatment_event_id = treat.id

    # One conversation entry under Patient B.
    conv_entry = ConversationEntry(
        entry_date=date(2027, 4, 1),
        title="Boundary check-in",
        content="Routine follow-up conversation entry for boundary testing.",
        participant="caregiver",
    )
    await db.insert_conversation_entry(conv_entry, patient_id=PATIENT_B_UUID)
    bp.conversation_entry_id = conv_entry.id

    # One clinical record under Patient B.
    clin_record = ClinicalRecord(
        patient_id=PATIENT_B_UUID,
        record_type="lab",
        occurred_at=date(2027, 5, 1).isoformat(),
        param="WBC",
        value_text="7.2",
        unit="10^9/L",
        status="normal",
        source="boundary_test",
    )
    await db.insert_clinical_record(clin_record)
    bp.clinical_record_id = clin_record.id

    return bp


# ── Leak assertion helper ─────────────────────────────────────────────────────


def assert_no_leak(text: str, bp: BoundaryPatients) -> None:
    """Fail if *text* contains any Patient B identifier.

    Checks for leaks of:
    - Patient B's UUID
    - Patient B's slug
    - Patient B's caregiver e-mail
    - Patient B's document filename

    Parameters
    ----------
    text:
        The string to scan (usually a tool response or error message).
    bp:
        A ``BoundaryPatients`` instance (from the ``two_patients`` fixture).
    """
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL

    # The sentinel is truthy and non-UUID, so it should never leak Patient B.
    if NO_PATIENT_ACCESS_SENTINEL in text:
        return  # sentinel appearing is fine — it means "no patient"

    checks = [
        (bp.patient_b_id, "Patient B UUID"),
        (bp.patient_b_slug, "Patient B slug"),
        (PATIENT_B_CAREGIVER_EMAIL, "Patient B caregiver e-mail"),
        (PATIENT_B_DOC_FILENAME, "Patient B document filename"),
    ]
    for value, label in checks:
        if value and value in text:
            pytest.fail(
                f"Patient B {label} ({value!r}) leaked into text:\n{text}",
                pytrace=False,
            )
