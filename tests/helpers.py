"""Shared test helpers."""

from datetime import date

from oncofiles.models import (
    ActivityLogEntry,
    AgentState,
    Document,
    DocumentCategory,
    LabValue,
    ResearchEntry,
    TreatmentEvent,
)

# Deterministic UUIDs assigned by migration 035 — use in all tests
PATIENT_A_UUID = "00000000-0000-4000-8000-000000000001"
PRIMARY_TEST_UUID = PATIENT_A_UUID  # the default test patient (same UUID)
TEST_PATIENT_UUID = "00000000-0000-4000-8000-000000000002"


def make_doc(**overrides) -> Document:
    defaults = {
        "file_id": "file_test123",
        "filename": "20240115_NOUonko_labs_krvnyObraz.pdf",
        "original_filename": "20240115_NOUonko_labs_krvnyObraz.pdf",
        "document_date": date(2024, 1, 15),
        "institution": "NOUonko",
        "category": DocumentCategory.LABS,
        "description": "krvnyObraz",
        "mime_type": "application/pdf",
        "size_bytes": 1024,
    }
    defaults.update(overrides)
    return Document(**defaults)


def make_agent_state(**overrides) -> AgentState:
    defaults = {
        "agent_id": "oncoteam",
        "key": "test_key",
        "value": '{"hello": "world"}',
        "patient_id": PRIMARY_TEST_UUID,
    }
    defaults.update(overrides)
    return AgentState(**defaults)


def make_treatment_event(**overrides) -> TreatmentEvent:
    defaults = {
        "event_date": date(2025, 3, 1),
        "event_type": "chemo",
        "title": "FOLFOX cycle 3",
        "notes": "Started cycle 3 of FOLFOX regimen.",
        "metadata": "{}",
    }
    defaults.update(overrides)
    return TreatmentEvent(**defaults)


def make_research_entry(**overrides) -> ResearchEntry:
    defaults = {
        "source": "pubmed",
        "external_id": "PMID12345",
        "title": "FOLFOX efficacy in mCRC",
        "summary": "A meta-analysis of FOLFOX regimen efficacy.",
        "tags": '["FOLFOX","mCRC"]',
        "raw_data": "",
    }
    defaults.update(overrides)
    return ResearchEntry(**defaults)


def make_lab_value(**overrides) -> LabValue:
    defaults = {
        "document_id": 1,
        "lab_date": date(2026, 2, 27),
        "parameter": "WBC",
        "value": 6.8,
        "unit": "10^9/L",
        "reference_low": 4.0,
        "reference_high": 10.0,
        "flag": "",
    }
    defaults.update(overrides)
    return LabValue(**defaults)


def make_activity_log(**overrides) -> ActivityLogEntry:
    defaults = {
        "session_id": "sess-001",
        "agent_id": "oncoteam",
        "tool_name": "search_pubmed",
        "input_summary": "query=FOLFOX mCRC",
        "output_summary": "Found 5 articles",
        "duration_ms": 1200,
        "status": "ok",
        "tags": "[]",
        "patient_id": PRIMARY_TEST_UUID,
    }
    defaults.update(overrides)
    return ActivityLogEntry(**defaults)


IMAGING_CROP_HEAD = "imaging lines only:"


def request_page(user: str, pages) -> str:
    """The page a mocked clinical model call reads (#1137 v20). A whole-page
    request is ``"Page N:\\n<page>"``; the imaging request of an oncology page
    may read only the page's imaging blocks (``"Page N, imaging lines
    only:\\n[Context:\\n...\\nText:\\n]<crop>"``): it maps back to the one page
    of ``pages`` holding every line of the crop. Anything else: the body."""
    head, _, body = user.partition("\n")
    if not head.endswith(IMAGING_CROP_HEAD):
        return body
    if body.startswith("Context:\n") and "\nText:\n" in body:
        body = body.split("\nText:\n", 1)[1]
    want = {line for line in body.split("\n") if line.strip()}
    hits = [p for p in pages if want <= set(p.split("\n"))]
    return hits[0] if len(hits) == 1 else body
