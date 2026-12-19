"""Patient A/B boundary matrix over the MCP tools that take an object id (#1462).

Part 2 of #522 (part 1, #1461, added ``tests/boundary_harness.py``). For every
(tool, Patient B object) pair:

- Patient A (non-admin), without a slug: the answer is "not found" and holds
  no Patient B identifier (``assert_no_leak`` over the whole answer).
- Patient A (non-admin), naming Patient B's slug: ``_resolve_patient_id``
  raises its ACL ``ValueError`` ("not accessible"); the text equals the text
  for an invented slug (no existence oracle) and holds no Patient B identifier
  besides the slug the caller typed.
- Write tools as Patient A: Patient B's object is unchanged afterwards (read
  back as Patient B).
- Patient B's caregiver: the read works.
- Admin with ``patient_slug`` = Patient B: the read works.

``view_document`` takes no ``patient_slug`` (it reads the request's patient
only), so it has no admin-with-slug or Patient-A-with-slug case; its download
is stubbed, so the document lookup (the ownership check) is what is exercised.

Tools only, called in-process with a stub context like tests/test_option_a_*.py.
Synthetic data only (dates 2027+).
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass

import pytest

from oncofiles.database import Database
from oncofiles.tools import analysis as analysis_tools
from oncofiles.tools import clinical_facts as facts_tools
from oncofiles.tools import clinical_records as record_tools
from oncofiles.tools import conversations as conv_tools
from oncofiles.tools import documents as doc_tools
from oncofiles.tools import treatment as tx_tools
from tests.boundary_harness import (
    PATIENT_B_DOC_FILENAME,
    PATIENT_B_SLUG,
    BoundaryPatients,
    _seed_two_patients,
    assert_no_leak,
    patient_a_non_admin,
    patient_b_caregiver,
)

PATIENT_B_FILE_ID = "boundary_bob_doc1"
INVENTED_SLUG = "nobody-at-all-2027"


class _StubCtx:
    """Minimal Context stub exposing ``request_context.lifespan_context``."""

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db, "files": None}

    def __init__(self, db):
        self.request_context = self._Req(db)


@contextlib.contextmanager
def _admin() -> Iterator[None]:
    """Admin scope, request bound to Patient A (admin must name Patient B by slug)."""
    from oncofiles.persistent_oauth import _verified_caller_is_admin

    tok = _verified_caller_is_admin.set(True)
    try:
        with patient_a_non_admin():
            yield
    finally:
        _verified_caller_is_admin.reset(tok)


@pytest.fixture
def stub_view_download(monkeypatch):
    """view_document without Drive / Files API: the lookup runs, the download is faked."""

    async def _no_gdrive(ctx):
        return None

    async def _fake_download(files, doc, gdrive=None):
        return True, ["[synthetic page content 2027]"], None

    async def _no_ocr(db, doc, content, raw_bytes):
        return []

    monkeypatch.setattr(analysis_tools, "_get_gdrive", _no_gdrive)
    monkeypatch.setattr(analysis_tools, "_try_download", _fake_download)
    monkeypatch.setattr(analysis_tools, "_ensure_ocr_text", _no_ocr)


def _text(answer) -> str:
    """The whole tool answer as one string (lists joined, JSON kept as is)."""
    if isinstance(answer, list):
        return "\n".join(str(part) for part in answer)
    return str(answer)


def _is_not_found(answer) -> bool:
    if isinstance(answer, list):
        return len(answer) == 1 and str(answer[0]).startswith("Document not found")
    data = json.loads(answer)
    return isinstance(data, dict) and data.get("error") == "not_found"


Call = Callable[[_StubCtx, BoundaryPatients, "str | None"], Awaitable[object]]


@dataclass(frozen=True)
class Case:
    name: str
    call: Call
    write: bool = False
    takes_slug: bool = True
    # For a read: True when the answer shows Patient B's object.
    shows_b: Callable[[object, BoundaryPatients], bool] | None = None
    # For a write: a snapshot of Patient B's object, read as Patient B.
    snapshot: Callable[[_StubCtx, BoundaryPatients], Awaitable[str]] | None = None


def _json(answer) -> dict:
    return json.loads(answer)


async def _snap_event(ctx, bp):
    with patient_b_caregiver():
        return await tx_tools.get_treatment_event(ctx, bp.treatment_event_id)


async def _snap_conv(ctx, bp):
    with patient_b_caregiver():
        return await conv_tools.get_conversation(ctx, bp.conversation_entry_id)


async def _snap_record(ctx, bp):
    with patient_b_caregiver():
        return await record_tools.get_clinical_record(ctx, bp.clinical_record_id)


CASES = [
    # ── documents ──
    Case(
        "get_document",
        lambda ctx, bp, slug: doc_tools.get_document(ctx, PATIENT_B_FILE_ID, patient_slug=slug),
        shows_b=lambda a, bp: _json(a).get("filename") == PATIENT_B_DOC_FILENAME,
    ),
    Case(
        "get_document_by_id",
        lambda ctx, bp, slug: doc_tools.get_document_by_id(ctx, bp.document_id, patient_slug=slug),
        shows_b=lambda a, bp: _json(a).get("id") == bp.document_id,
    ),
    Case(
        "document_detail",
        lambda ctx, bp, slug: facts_tools.document_detail(ctx, bp.document_id, patient_slug=slug),
        shows_b=lambda a, bp: (
            "error" not in _json(a) and str(bp.document_id) in a and PATIENT_B_DOC_FILENAME in a
        ),
    ),
    Case(
        "view_document",
        lambda ctx, bp, slug: analysis_tools.view_document(ctx, PATIENT_B_FILE_ID),
        takes_slug=False,
        shows_b=lambda a, bp: PATIENT_B_DOC_FILENAME in _text(a),
    ),
    # ── treatment events ──
    Case(
        "get_treatment_event",
        lambda ctx, bp, slug: tx_tools.get_treatment_event(
            ctx, bp.treatment_event_id, patient_slug=slug
        ),
        shows_b=lambda a, bp: _json(a).get("title") == "Boundary Bob cycle 1",
    ),
    Case(
        "update_treatment_event",
        lambda ctx, bp, slug: tx_tools.update_treatment_event(
            ctx, bp.treatment_event_id, title="Overwritten 2027", patient_slug=slug
        ),
        write=True,
        snapshot=_snap_event,
    ),
    Case(
        "delete_treatment_event",
        lambda ctx, bp, slug: tx_tools.delete_treatment_event(
            ctx, bp.treatment_event_id, patient_slug=slug
        ),
        write=True,
        snapshot=_snap_event,
    ),
    # ── session diary ──
    Case(
        "get_conversation",
        lambda ctx, bp, slug: conv_tools.get_conversation(
            ctx, bp.conversation_entry_id, patient_slug=slug
        ),
        shows_b=lambda a, bp: _json(a).get("title") == "Boundary check-in",
    ),
    Case(
        "delete_conversation",
        lambda ctx, bp, slug: conv_tools.delete_conversation(
            ctx, bp.conversation_entry_id, patient_slug=slug
        ),
        write=True,
        snapshot=_snap_conv,
    ),
    # ── clinical records ──
    Case(
        "get_clinical_record",
        lambda ctx, bp, slug: record_tools.get_clinical_record(
            ctx, bp.clinical_record_id, patient_slug=slug
        ),
        shows_b=lambda a, bp: _json(a).get("record", {}).get("id") == bp.clinical_record_id,
    ),
    Case(
        "update_clinical_record",
        lambda ctx, bp, slug: record_tools.update_clinical_record(
            ctx, bp.clinical_record_id, source="manual", status="abnormal", patient_slug=slug
        ),
        write=True,
        snapshot=_snap_record,
    ),
    Case(
        "delete_clinical_record",
        lambda ctx, bp, slug: record_tools.delete_clinical_record(
            ctx, bp.clinical_record_id, source="manual", patient_slug=slug
        ),
        write=True,
        snapshot=_snap_record,
    ),
]

READ_CASES = [c for c in CASES if not c.write]
SLUG_CASES = [c for c in CASES if c.takes_slug]
WRITE_CASES = [c for c in CASES if c.write]
ADMIN_READ_CASES = [c for c in READ_CASES if c.takes_slug]


def ids(cases: list[Case]) -> list[str]:
    return [c.name for c in cases]


@pytest.mark.usefixtures("stub_view_download")
@pytest.mark.parametrize("case", CASES, ids=ids(CASES))
async def test_patient_a_without_slug_gets_not_found_and_no_b_identifier(db: Database, case: Case):
    """Patient A naming Patient B's object id: "not found", nothing of B leaks,
    and a write leaves B's object unchanged."""
    bp = await _seed_two_patients(db)
    ctx = _StubCtx(db)
    before = await case.snapshot(ctx, bp) if case.snapshot else None

    with patient_a_non_admin():
        answer = await case.call(ctx, bp, None)

    assert _is_not_found(answer), _text(answer)
    assert_no_leak(_text(answer), bp)
    if case.snapshot:
        assert await case.snapshot(ctx, bp) == before


@pytest.mark.parametrize("case", SLUG_CASES, ids=ids(SLUG_CASES))
async def test_patient_a_with_b_slug_is_refused_like_an_unknown_slug(db: Database, case: Case):
    """Patient A passing Patient B's slug: the ACL ValueError, worded exactly as
    for an invented slug, no other B identifier, and B's object unchanged."""
    bp = await _seed_two_patients(db)
    ctx = _StubCtx(db)
    before = await case.snapshot(ctx, bp) if case.snapshot else None

    with patient_a_non_admin():
        with pytest.raises(ValueError) as foreign:
            await case.call(ctx, bp, PATIENT_B_SLUG)
        with pytest.raises(ValueError) as unknown:
            await case.call(ctx, bp, INVENTED_SLUG)

    text = str(foreign.value)
    assert "not accessible" in text or "access denied" in text
    assert text == str(unknown.value).replace(repr(INVENTED_SLUG), repr(PATIENT_B_SLUG))
    # The slug the caller typed is echoed back; nothing else of Patient B may be.
    assert_no_leak(text.replace(repr(PATIENT_B_SLUG), "<slug>"), bp)
    if case.snapshot:
        assert await case.snapshot(ctx, bp) == before


@pytest.mark.usefixtures("stub_view_download")
@pytest.mark.parametrize("case", READ_CASES, ids=ids(READ_CASES))
async def test_patient_b_caregiver_can_read_own_object(db: Database, case: Case):
    """Patient B's caregiver (request bound to B, non-admin) reads B's object."""
    bp = await _seed_two_patients(db)
    ctx = _StubCtx(db)
    with patient_b_caregiver():
        answer = await case.call(ctx, bp, None)
    assert case.shows_b(answer, bp), _text(answer)


@pytest.mark.parametrize("case", ADMIN_READ_CASES, ids=ids(ADMIN_READ_CASES))
async def test_admin_with_b_slug_can_read_b_object(db: Database, case: Case):
    """An admin naming Patient B's slug reads B's object."""
    bp = await _seed_two_patients(db)
    ctx = _StubCtx(db)
    with _admin():
        answer = await case.call(ctx, bp, PATIENT_B_SLUG)
    assert case.shows_b(answer, bp), _text(answer)


def test_matrix_covers_every_tool_the_issue_names():
    """The matrix keeps every int-id tool of #1462 (a removal must be deliberate)."""
    assert set(ids(CASES)) == {
        "get_document",
        "get_document_by_id",
        "document_detail",
        "view_document",
        "get_treatment_event",
        "update_treatment_event",
        "delete_treatment_event",
        "get_conversation",
        "delete_conversation",
        "get_clinical_record",
        "update_clinical_record",
        "delete_clinical_record",
    }
    assert {c.name for c in WRITE_CASES} == {
        "update_treatment_event",
        "delete_treatment_event",
        "delete_conversation",
        "update_clinical_record",
        "delete_clinical_record",
    }
