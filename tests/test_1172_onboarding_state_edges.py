"""#1172: onboarding.state edge cases — trial patients, no-documents, empty
client_kind, and regressed steps.

* ``onboarding.state(db, pid)`` edge cases:
  - a trial patient (trial_accounts row present): ``trial_signed_in_at`` is
    populated, and the trial's drive_connected_at counts toward
    ``drive_connected``.
  - a patient with no documents at all: ``first_document_at`` is None,
    ``documents_in`` stays not-done, and ``next`` reflects the correct step.
  - an OAuth call made without a client_kind (empty string): it still counts
    toward ``first_oauth_at`` but is excluded from ``ai_clients`` /
    ``ai_clients_since`` (the SQL filters ``client_kind != ''``).
  - a regressed step: a previously-done required step that is no longer
    satisfied (e.g. a document gets soft-deleted, making ``documents_in`` go
    from done to not-done), which resets the next step.

Synthetic only: invented e-mails (example.test), filenames and dates in 2027.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from oncofiles import onboarding
from oncofiles.database import Database
from oncofiles.models import ActivityLogEntry
from tests.helpers import PRIMARY_TEST_UUID, make_doc

A_UUID = PRIMARY_TEST_UUID
B_UUID = "00000000-0000-4000-8000-000000001172"
C_UUID = "00000000-0000-4000-8000-000000001173"
A_EMAIL = "carer-a-edges@example.test"
B_EMAIL = "carer-b-edges@example.test"
C_EMAIL = "carer-c-edges@example.test"
LEGACY_NAME = "20270412_JanaTestova_SynthClinic_Labs_BloodPanel.pdf"
BASE = datetime(2027, 3, 1, tzinfo=UTC)


def _at(day: int, hour: int = 10, minute: int = 0) -> str:
    """An invented instant: ``day`` of the base month (1 = the first), ``hour``."""
    moment = BASE + timedelta(days=day - 1, hours=hour, minutes=minute)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _step(state: dict, code: str) -> dict:
    return next(s for s in state["steps"] if s["code"] == code)


# ── fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture
async def odb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("ob-edges-a", A_EMAIL, A_UUID),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B_UUID, "ob-edges-b", "Bea Synthetic", B_EMAIL),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (C_UUID, "ob-edges-c", "Carl Synthetic", C_EMAIL),
    )
    await db.db.commit()
    return db


# ── helpers ───────────────────────────────────────────────────────────────


async def _log(odb, *, at: str, tool: str, agent="auto", auth="oauth", kind="", pid=A_UUID):
    """Insert an activity_log row; ``kind`` defaults to empty string."""
    await odb.insert_activity_log(
        ActivityLogEntry(
            patient_id=pid,
            session_id="s-edges",
            agent_id=agent,
            tool_name=tool,
            auth_method=auth,
            client_kind=kind,
        )
    )
    await odb.db.execute(
        "UPDATE activity_log SET created_at = ? WHERE id = (SELECT MAX(id) FROM activity_log)",
        (at,),
    )
    await odb.db.commit()


async def _insert_doc(
    odb,
    *,
    pid=A_UUID,
    file_id: str = "file-edge-1",
    created: str | None = None,
    deleted_at: str | None = None,
):
    doc = await odb.insert_document(
        make_doc(
            file_id=file_id,
            filename=LEGACY_NAME,
            document_date=date(2027, 4, 12),
        ),
        patient_id=pid,
    )
    await odb.save_ocr_page(doc.id, 1, "synthetic page text", "synthetic-ocr")
    await odb.db.execute("UPDATE documents SET created_at = ? WHERE id = ?", (created, doc.id))
    if deleted_at:
        await odb.db.execute(
            "UPDATE documents SET deleted_at = ? WHERE id = ?", (deleted_at, doc.id)
        )
    await odb.db.commit()
    return doc


# ── trial patient ────────────────────────────────────────────────────────


async def test_trial_patient_has_signed_in_from_trial_accounts(odb):
    """A trial patient (trial_accounts row present) gets ``signed_in`` from
    the trial's ``signed_in_at`` column."""
    await odb.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-sender-hash-edges', 'welcome', ?)",
        (A_UUID, _at(30000)),  # far in the future: trial is running
    )
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID)
    # Without signed_in_at: not done yet
    assert _step(st, "signed_in")["done"] is False

    # Set signed_in_at: now done
    await odb.db.execute(
        "UPDATE trial_accounts SET signed_in_at = ? WHERE patient_id = ?",
        (_at(5, 14), A_UUID),
    )
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "signed_in")["first_at"] == _at(5, 14)
    assert st["next"] == "documents_in"


async def test_trial_patient_drive_connected_via_trial_accounts(odb):
    """A trial patient with drive_connected_at set reports ``drive_connected``."""
    await odb.db.execute(
        "INSERT INTO trial_accounts ("
        "patient_id, sender_hash, source, trial_ends_at, drive_connected_at) "
        "VALUES (?, 'synthetic-sender-hash-edges2', 'welcome', ?, ?)",
        (A_UUID, _at(30000), _at(10, 8)),
    )
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "documents_in")["drive_connected"] is True


# ── patient without any documents ────────────────────────────────────────


async def test_patient_without_documents_has_no_first_document_at(odb):
    """A patient with zero documents: ``first_document_at`` is None,
    ``documents_in`` stays not-done."""
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "documents_in")["done"] is False
    assert _step(st, "documents_in")["first_at"] is None
    assert st["next"] == "signed_in"

    # Even with viewer_signed_in, next is documents_in (no docs exist)
    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    assert _step(st, "signed_in")["done"] is True
    assert st["next"] == "documents_in"


async def test_patient_without_documents_has_no_first_ready(odb):
    """A patient with zero documents: ``first_ready`` is not done."""
    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "first_ready")["done"] is False
    assert _step(st, "first_ready")["first_at"] is None


# ── OAuth call without client_kind ───────────────────────────────────────


async def test_oauth_call_without_client_kind_counts_as_first_oauth(odb):
    """An OAuth call with empty client_kind still counts toward ``first_oauth_at``."""
    # An OAuth call where client_kind is empty (not set)
    await _log(odb, at=_at(15, 9), tool="whoami", kind="")

    st = await onboarding.state(odb, A_UUID)
    # first_oauth_at should be set (the call exists in activity_log)
    assert _step(st, "ai_connected")["done"] is True
    assert _step(st, "ai_connected")["first_at"] == _at(15, 9)


async def test_oauth_call_without_client_kind_excluded_from_ai_clients(odb):
    """An OAuth call with empty client_kind is excluded from ``ai_clients``."""
    # A call without client_kind (empty string)
    await _log(odb, at=_at(15, 9), tool="whoami", kind="")
    # A call with a valid client_kind
    await _log(odb, at=_at(16, 9), tool="search_documents", kind="claude")

    st = await onboarding.state(odb, A_UUID)
    ai = _step(st, "ai_connected")
    # Only the call with client_kind should appear in ai_clients
    assert ai["ai_clients"] == ["claude"]
    # But first_oauth_at should include the empty-kind call (earliest)
    assert ai["first_at"] == _at(15, 9)


async def test_only_empty_kind_calls_still_set_first_oauth_but_no_clients(odb):
    """When all OAuth calls have empty client_kind, ai_connected is done but
    ai_clients / ai_clients_since are empty."""
    await _log(odb, at=_at(20, 10), tool="whoami", kind="")
    await _log(odb, at=_at(21, 10), tool="search_documents", kind="")

    st = await onboarding.state(odb, A_UUID)
    ai = _step(st, "ai_connected")
    assert ai["done"] is True
    assert ai["first_at"] == _at(20, 10)
    # No client_kind means no entries in ai_clients
    assert ai["ai_clients"] == []
    assert ai["ai_clients_since"] == {}


# ── regressed step ───────────────────────────────────────────────────────


async def test_soft_deleted_documents_makes_documents_in_regresed(odb):
    """When a patient's only document gets soft-deleted, ``documents_in`` goes
    from done to not-done (a regressed step), and ``next`` resets."""
    # First: create a document so documents_in is done
    await _insert_doc(odb, created=_at(5))

    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    assert _step(st, "documents_in")["done"] is True

    # Now soft-delete the document (regression)
    await odb.db.execute(
        "UPDATE documents SET deleted_at = ? WHERE patient_id = ?",
        (_at(10), A_UUID),
    )
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    # documents_in should now be not-done (regressed)
    assert _step(st, "documents_in")["done"] is False
    # next should go back to documents_in (the first undone step)
    assert st["next"] == "documents_in"


async def test_regressed_documents_in_makes_first_ready_also_not_done(odb):
    """When documents_in regresses, first_ready also becomes not-done."""
    # Create a document and mark it as having gdrive_id (ready-ish)
    doc = await odb.insert_document(
        make_doc(
            file_id="file-edge-ready",
            filename=LEGACY_NAME,
            document_date=date(2027, 4, 12),
            gdrive_id="synth-ready-edges",
        ),
        patient_id=A_UUID,
    )
    await odb.save_ocr_page(doc.id, 1, "synthetic page text", "synthetic-ocr")
    await odb.db.execute("UPDATE documents SET created_at = ? WHERE id = ?", (_at(5), doc.id))
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    assert _step(st, "documents_in")["done"] is True

    # Soft-delete the document
    await odb.db.execute("UPDATE documents SET deleted_at = ? WHERE id = ?", (_at(10), doc.id))
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID, viewer_signed_in=True)
    # Both documents_in and first_ready should be not-done
    assert _step(st, "documents_in")["done"] is False
    assert _step(st, "first_ready")["done"] is False


# ── combined edge cases ──────────────────────────────────────────────────


async def test_trial_patient_without_documents(odb):
    """A trial patient with no documents: all steps are not done."""
    await odb.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-sender-hash-edges3', 'welcome', ?)",
        (A_UUID, _at(30000)),
    )
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "documents_in")["done"] is False
    assert _step(st, "first_ready")["done"] is False
    assert st["next"] == "signed_in"


async def test_trial_patient_signed_in_but_no_documents(odb):
    """A trial patient who signed in (trial_accounts.signed_in_at set) but has
    no documents: next is ``documents_in``."""
    await odb.db.execute(
        "INSERT INTO trial_accounts ("
        "patient_id, sender_hash, source, trial_ends_at, signed_in_at) "
        "VALUES (?, 'synthetic-sender-hash-edges4', 'welcome', ?, ?)",
        (A_UUID, _at(30000), _at(5)),
    )
    await odb.db.commit()

    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "signed_in")["done"] is True
    assert st["next"] == "documents_in"


async def test_non_setup_oauth_call_with_empty_kind_sets_first_question(odb):
    """A non-setup OAuth call with empty client_kind counts toward
    ``first_question`` (the tool is not in SETUP_TOOLS)."""
    # whoami is a setup call: does NOT count toward first_question
    await _log(odb, at=_at(15, 9), tool="whoami", kind="")

    st = await onboarding.state(odb, A_UUID)
    assert _step(st, "first_question")["done"] is False

    # A non-setup call (chat_turn) with empty kind DOES count as first_question
    await _log(odb, at=_at(17, 9), tool="chat_turn", kind="", pid=A_UUID)
    st = await onboarding.state(odb, A_UUID)
    # chat_turn is not in SETUP_TOOLS, so it counts as first_question
    assert _step(st, "first_question")["done"] is True
