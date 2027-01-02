"""Shared test helpers."""

import hashlib
import secrets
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


class CappedReads:
    """The size-limited reads of a fake Drive (``drive_ops.DriveOps``'s read
    interface), on top of the fake's own ``download`` / ``export``: refused by
    the listed size first, then by what actually arrives."""

    def download_capped(self, file_id, *, max_bytes, listed_size=0):
        from oncofiles.curated import drive_ops

        drive_ops.check_listed_size(listed_size, max_bytes)
        data = self.download(file_id)
        if len(data) > max_bytes:
            raise drive_ops.DownloadTooLargeError(f"download over {max_bytes} bytes")
        return data

    def export_capped(self, file_id, mime_type, *, max_bytes):
        from oncofiles.curated import drive_ops

        data = self.export(file_id, mime_type)
        if len(data) > max_bytes:
            raise drive_ops.DownloadTooLargeError(f"download over {max_bytes} bytes")
        return data


def fake_download_capped(gdrive, file_id, *, max_bytes, listed_size=0):
    """Stand-in for ``drive_ops.download_capped`` over a fake service that keeps
    ``items[file_id]["content"]`` (googleapiclient's media download needs a real
    HTTP request); the size limit holds as in the real reader."""
    from oncofiles.curated import drive_ops

    drive_ops.check_listed_size(listed_size, max_bytes)
    data = gdrive._service.items[file_id]["content"]
    if len(data) > max_bytes:
        raise drive_ops.DownloadTooLargeError(f"download over {max_bytes} bytes")
    return data


async def insert_retired_token(db, patient_id: str, label: str = "") -> str:
    """One row of the retired ``onco_*`` patient tokens, as production holds
    them (no writer exists any more). Returns the plain token."""
    token = f"onco_{secrets.token_urlsafe(32)}"
    await db.db.execute(
        "INSERT INTO patient_tokens (patient_id, token_hash, label) VALUES (?, ?, ?)",
        (patient_id, hashlib.sha256(token.encode()).hexdigest(), label),
    )
    await db.db.commit()
    return token


async def retired_token_active(db, token: str) -> bool:
    """``is_active`` of that row."""
    async with db.db.execute(
        "SELECT is_active FROM patient_tokens WHERE token_hash = ?",
        (hashlib.sha256(token.encode()).hexdigest(),),
    ) as cursor:
        return bool((await cursor.fetchone())[0])
