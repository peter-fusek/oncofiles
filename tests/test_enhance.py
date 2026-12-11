"""Tests for AI enhancement layer (#v0.9)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from oncofiles.database import Database
from oncofiles.enhance import (
    CLASSIFY_SYSTEM_PROMPT,
    enhance_document_text,
    infer_institution_from_providers,
)
from oncofiles.sync import enhance_documents
from tests.helpers import PRIMARY_TEST_UUID, make_doc


@pytest.fixture
def no_cloud_followups():
    """Stub the cloud calls enhance_documents makes after the summary.

    The tests below mock only ``enhance_document_text``. The structured-
    metadata and classification calls must not reach the real client: with
    anthropic 2.x an empty key no longer fails locally, it sends a request.
    """
    with (
        patch("oncofiles.sync.extract_structured_metadata", return_value={}),
        patch("oncofiles.enhance.classify_document", return_value={}),
    ):
        yield


# ── CLASSIFY_SYSTEM_PROMPT disambiguation anchors (#465) ────────────────────


def test_classify_prompt_labs_vs_chemo_sheet_vs_consultation_examples():
    """Prompt must carry worked examples that disambiguate the three
    categories that collided for q1b April docs (doc 277/280) in #465:
    pure lab printouts → `labs`; chemo administration forms / trial
    protocols → `chemo_sheet`; encounter notes with inline labs →
    `consultation`.
    """
    prompt = CLASSIFY_SYSTEM_PROMPT

    assert "Use `labs` ONLY when" in prompt
    assert "dominant content is parameter/value/unit/" in prompt

    assert "Use `chemo_sheet` for a chemotherapy administration" in prompt
    assert "mFOLFOX6" in prompt
    assert "INCA033890" in prompt or "trial protocol" in prompt
    assert "quote a few pre-chemo lab values inline" in prompt

    assert "Use `consultation` for a clinical encounter" in prompt
    assert "WBC 12.11, neutr. 77.9%" in prompt
    assert "Mináriková" in prompt


# ── enhance_document_text ───────────────────────────────────────────────────


def test_enhance_empty_text():
    """Empty text returns empty summary and empty tags."""
    summary, tags = enhance_document_text("")
    assert summary == ""
    assert tags == "[]"


def test_enhance_whitespace_text():
    """Whitespace-only text returns empty results."""
    summary, tags = enhance_document_text("   \n  ")
    assert summary == ""
    assert tags == "[]"


def test_enhance_valid_response():
    """Valid JSON response from Claude is parsed correctly."""
    mock_response = MagicMock()
    mock_response.content = [
        MagicMock(
            text=(
                '{"summary": "Lab results showing elevated CEA.",'
                ' "tags": ["labs", "CEA", "oncology"]}'
            )
        )
    ]

    with patch("oncofiles.enhance.anthropic") as mock_anthropic:
        mock_anthropic.Anthropic.return_value.messages.create.return_value = mock_response
        summary, tags = enhance_document_text("CEA: 15.2 ng/mL (ref <5.0)")

    assert summary == "Lab results showing elevated CEA."
    assert tags == '["labs", "CEA", "oncology"]'


def test_enhance_invalid_json():
    """Non-JSON response falls back gracefully."""
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text="This is not JSON")]

    with patch("oncofiles.enhance.anthropic") as mock_anthropic:
        mock_anthropic.Anthropic.return_value.messages.create.return_value = mock_response
        summary, tags = enhance_document_text("some text")

    assert summary == "This is not JSON"
    assert tags == "[]"


def test_enhance_missing_keys():
    """JSON response missing expected keys returns defaults."""
    mock_response = MagicMock()
    mock_response.content = [MagicMock(text='{"other": "data"}')]

    with patch("oncofiles.enhance.anthropic") as mock_anthropic:
        mock_anthropic.Anthropic.return_value.messages.create.return_value = mock_response
        summary, tags = enhance_document_text("some text")

    assert summary == ""
    assert tags == "[]"


# ── enhance_documents (integration) ────────────────────────────────────────


@pytest.mark.usefixtures("no_cloud_followups")
async def test_enhance_documents_all_unprocessed(db: Database):
    """Enhances all documents without AI metadata."""
    doc = make_doc()
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    # Seed OCR text so enhancement has something to work with
    await db.save_ocr_page(doc.id, 1, "CEA: 15.2 ng/mL", "pymupdf-native")

    files = MagicMock()
    with patch(
        "oncofiles.sync.enhance_document_text",
        return_value=("AI summary", '["labs"]'),
    ):
        stats = await enhance_documents(db, files, None, patient_id=PRIMARY_TEST_UUID)

    assert stats["processed"] == 1
    assert stats["errors"] == 0

    # Verify metadata was saved
    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert updated.ai_summary == "AI summary"
    assert updated.ai_tags == '["labs"]'
    assert updated.ai_processed_at is not None


@pytest.mark.usefixtures("no_cloud_followups")
async def test_enhance_documents_specific_ids(db: Database):
    """Enhances only specified document IDs."""
    doc1 = await db.insert_document(make_doc(file_id="f1"), patient_id=PRIMARY_TEST_UUID)
    doc2 = await db.insert_document(
        make_doc(file_id="f2", filename="other.pdf", original_filename="other.pdf"),
        patient_id=PRIMARY_TEST_UUID,
    )

    # Seed OCR text for both
    await db.save_ocr_page(doc1.id, 1, "Text 1", "pymupdf-native")
    await db.save_ocr_page(doc2.id, 1, "Text 2", "pymupdf-native")

    files = MagicMock()
    with patch(
        "oncofiles.sync.enhance_document_text",
        return_value=("summary", '["tag"]'),
    ):
        stats = await enhance_documents(
            db, files, None, document_ids=[doc1.id], patient_id=PRIMARY_TEST_UUID
        )

    assert stats["processed"] == 1

    # Only doc1 should be enhanced
    d1 = await db.get_document(doc1.id, patient_id=PRIMARY_TEST_UUID)
    d2 = await db.get_document(doc2.id, patient_id=PRIMARY_TEST_UUID)
    assert d1.ai_summary == "summary"
    assert d2.ai_summary is None


async def test_enhance_skips_no_text(db: Database):
    """Documents with no OCR text are skipped (not errors)."""
    doc = make_doc()
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    files = MagicMock()
    files.download.side_effect = Exception("not downloadable")

    stats = await enhance_documents(
        db, files, None, document_ids=[doc.id], patient_id=PRIMARY_TEST_UUID
    )

    # Should skip gracefully (no text available)
    assert stats["processed"] == 0
    # The enhance function logs a warning but doesn't count it as error
    # since it's expected for some docs


# ── Database AI metadata methods ────────────────────────────────────────────


async def test_update_document_ai_metadata(db: Database):
    """AI metadata is stored and retrievable."""
    doc = make_doc()
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    await db.update_document_ai_metadata(doc.id, "Test summary", '["test"]')

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert updated.ai_summary == "Test summary"
    assert updated.ai_tags == '["test"]'
    assert updated.ai_processed_at is not None


async def test_get_documents_without_ai(db: Database):
    """Only returns documents without AI processing."""
    doc1 = await db.insert_document(make_doc(file_id="f1"), patient_id=PRIMARY_TEST_UUID)
    doc2 = await db.insert_document(
        make_doc(file_id="f2", filename="other.pdf", original_filename="other.pdf"),
        patient_id=PRIMARY_TEST_UUID,
    )

    # Process doc1 only
    await db.update_document_ai_metadata(doc1.id, "summary", "[]")

    unprocessed = await db.get_documents_without_ai(patient_id=PRIMARY_TEST_UUID)
    assert len(unprocessed) == 1
    assert unprocessed[0].id == doc2.id


async def test_search_documents_includes_ai_fields(db: Database):
    """Search finds documents by AI summary and tags content."""
    from oncofiles.models import SearchQuery

    doc = await db.insert_document(make_doc(), patient_id=PRIMARY_TEST_UUID)
    await db.update_document_ai_metadata(doc.id, "Elevated CEA tumor marker", '["tumor-marker"]')

    # Search by AI summary content
    results = await db.search_documents(
        SearchQuery(text="tumor marker"), patient_id=PRIMARY_TEST_UUID
    )
    assert len(results) == 1
    assert results[0].id == doc.id

    # Search by AI tag content
    results = await db.search_documents(
        SearchQuery(text="tumor-marker"), patient_id=PRIMARY_TEST_UUID
    )
    assert len(results) == 1


# ── text/* enhancement path ───────────────────────────────────────────────


@pytest.mark.usefixtures("no_cloud_followups")
async def test_enhance_text_document(db: Database):
    """Text documents (text/markdown, text/plain) get enhanced via UTF-8 decode."""
    doc = make_doc(
        file_id="f_md",
        filename="20300311_DeVita_reference_Ch40.md",
        original_filename="chapter_40_full.md",
        mime_type="text/markdown",
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    files = MagicMock()
    files.download.return_value = b"# Chapter 40\n\nColon cancer treatment overview."

    with patch(
        "oncofiles.sync.enhance_document_text",
        return_value=("DeVita Ch 40 summary", '["mCRC", "DeVita"]'),
    ):
        stats = await enhance_documents(
            db, files, None, document_ids=[doc.id], patient_id=PRIMARY_TEST_UUID
        )

    assert stats["processed"] == 1

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert updated.ai_summary == "DeVita Ch 40 summary"

    # Verify OCR cache was populated
    assert await db.has_ocr_text(doc.id)


# ── infer_institution_from_providers ──────────────────────────────────────


def test_infer_institution_nou():
    """NOU matched from the institution's name or address."""
    assert infer_institution_from_providers(["NOU Klenova"]) == "NOU"
    assert infer_institution_from_providers(["Národný onkologický ústav"]) == "NOU"
    assert infer_institution_from_providers(["MUDr. Jana Testova, NOU"]) == "NOU"


def test_infer_institution_bory():
    """Bory Nemocnica matched from the institution's name."""
    assert infer_institution_from_providers(["Nemocnica Bory"]) == "BoryNemocnica"
    assert (
        infer_institution_from_providers(["MUDr. Boris Testovic, PhD.", "Nemocnica Bory"])
        == "BoryNemocnica"
    )


def test_infer_institution_never_from_a_person_name():
    """A doctor's name alone never maps to an institution (#930)."""
    for provider in ("MUDr. Jana Testova", "doc. MUDr. Boris Testovic, PhD.", "MUDr. Kornok"):
        assert infer_institution_from_providers([provider]) is None


def test_institution_keywords_hold_no_person_name():
    """Lock (#930): no keyword is a person's name with a title. Each keyword
    must be part of an institution name or address; a doctor's surname must
    never be added. Titles in the keyword would mean a name was copied in."""
    from oncofiles.enhance import PROVIDER_TO_INSTITUTION

    titles = ("mudr", "doc.", "prof.", "dr.", "phd")
    for keywords, _code in PROVIDER_TO_INSTITUTION:
        for kw in keywords:
            assert not any(t in kw.lower() for t in titles), kw


def test_infer_institution_medirex():
    """Medirex matched."""
    assert infer_institution_from_providers(["Medirex a.s."]) == "Medirex"


def test_infer_institution_none():
    """No match returns None."""
    assert infer_institution_from_providers([]) is None
    assert infer_institution_from_providers(["Unknown Doctor"]) is None


def test_infer_institution_st_michael_hospital_diacritics():
    """SvMichal matched from diacritic-rich provider name (#261)."""
    assert infer_institution_from_providers(["Nemocnica svätého Michala, Bratislava"]) == "SvMichal"


def test_infer_institution_general_health_providers():
    """General health providers added for e5g patient (#261)."""
    assert infer_institution_from_providers(["MEDIFERA spol s r.o."]) == "Medifera"
    assert infer_institution_from_providers(["Unilabs Slovensko, s.r.o."]) == "Unilabs"
    assert infer_institution_from_providers(["VESELY Očná Klinika"]) == "VeselyKlinika"
    assert infer_institution_from_providers(["Urosanus s.r.o."]) == "Urosanus"
    assert infer_institution_from_providers(["SPORTMED s.r.o."]) == "Sportmed"
    assert infer_institution_from_providers(["PRO SANUS a.s."]) == "ProSanus"
    assert infer_institution_from_providers(["ÚNZ mesta Bratislavy"]) == "UNZBratislava"
    assert infer_institution_from_providers(["ASESETA Klinika"]) == "Aseseta"
    assert infer_institution_from_providers(["VESELA SÚKROMNÁ KLINIKA"]) == "VeselyKlinika"


def test_infer_institution_generic_providers_no_match():
    """Generic providers (GP offices, insurance) should NOT match (#261)."""
    assert infer_institution_from_providers(["Praktická Ambulancia, s.r.o."]) is None
    assert infer_institution_from_providers(["Gastroenterologická ambulancia"]) is None
    assert infer_institution_from_providers(["ČSOB Poisťovňa, a.s."]) is None
    assert infer_institution_from_providers(["USG ambulancia"]) is None


# ── backfill fields from structured metadata ──────────────────────────────


async def test_enhance_backfills_null_date_and_institution(db: Database):
    """Enhancement backfills document_date and institution from structured metadata."""
    doc = make_doc(
        file_id="f_backfill",
        filename="Dodatok histológia p. Testová.pdf",
        original_filename="Dodatok histológia p. Testová.pdf",
        document_date=None,
        institution=None,
        description="Dodatok histológia p. Testová",
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    # Seed OCR text
    await db.save_ocr_page(doc.id, 1, "Pathology report from Nemocnica Bory", "pymupdf-native")

    files = MagicMock()
    metadata = {
        "document_type": "pathology",
        "findings": ["BiomarkerX positive"],
        "diagnoses": [],
        "medications": [],
        "dates_mentioned": ["2030-02-23"],
        "providers": ["MUDr. Boris Testovic, PhD.", "Nemocnica Bory"],
        "plain_summary": "Pathology report.",
        "plain_summary_sk": "Patologická správa.",
        "institution_code": "BoryNemocnica",
        "category": "pathology",
        "document_date": "2030-02-23",
    }

    classification = {
        "institution_code": "BoryNemocnica",
        "category": "pathology",
        "document_date": "2030-02-23",
    }

    with (
        patch("oncofiles.sync.enhance_document_text", return_value=("AI summary", '["pathology"]')),
        patch("oncofiles.sync.extract_structured_metadata", return_value=metadata),
        patch("oncofiles.enhance.classify_document", return_value=classification),
        patch("oncofiles.sync.generate_filename_description", return_value="GeneticsKrasResults"),
    ):
        stats = await enhance_documents(
            db, files, None, document_ids=[doc.id], patient_id=PRIMARY_TEST_UUID
        )

    assert stats["processed"] == 1

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert updated.document_date is not None
    assert str(updated.document_date) == "2030-02-23"
    assert updated.institution == "BoryNemocnica"
    assert updated.description == "GeneticsKrasResults"


async def test_enhance_does_not_overwrite_existing_fields(db: Database):
    """Enhancement does not overwrite already-set date/institution/description."""
    from datetime import date

    doc = make_doc(
        file_id="f_no_overwrite",
        filename="20300227_JanaTestova_NOU_Labs_BloodResults.pdf",
        original_filename="20300227_JanaTestova_NOU_Labs_BloodResults.pdf",
        document_date=date(2030, 2, 27),
        institution="NOU",
        description="BloodResults",
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    await db.save_ocr_page(doc.id, 1, "Lab results from NOU", "pymupdf-native")

    files = MagicMock()
    metadata = {
        "document_type": "lab_report",
        "findings": [],
        "diagnoses": [],
        "medications": [],
        "dates_mentioned": ["2030-03-01"],
        "providers": ["Nemocnica Bory"],
        "plain_summary": "",
        "plain_summary_sk": "",
    }

    with (
        patch("oncofiles.sync.enhance_document_text", return_value=("summary", '["labs"]')),
        patch("oncofiles.sync.extract_structured_metadata", return_value=metadata),
    ):
        await enhance_documents(
            db, files, None, document_ids=[doc.id], patient_id=PRIMARY_TEST_UUID
        )

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    # Original values preserved — NOT overwritten by metadata
    assert str(updated.document_date) == "2030-02-27"
    assert updated.institution == "NOU"
    assert updated.description == "BloodResults"


# ── backfill_document_fields DB method ────────────────────────────────────


async def test_backfill_document_fields_coalesce(db: Database):
    """backfill_document_fields only fills NULL fields, doesn't overwrite."""
    doc = make_doc(
        file_id="f_coalesce",
        filename="test.pdf",
        original_filename="test.pdf",
        document_date=None,
        institution="NOU",  # Already set
        description=None,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    await db.backfill_document_fields(
        doc.id,
        document_date="2030-03-01",
        institution="BoryNemocnica",  # Should NOT overwrite existing NOU
        description="TestDescription",
    )

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert str(updated.document_date) == "2030-03-01"
    assert updated.institution == "NOU"  # Preserved, not overwritten
    assert updated.description == "TestDescription"


# ── New provider mappings (v5.3.2) ────────────────────────────────────


def test_new_provider_mappings():
    """v5.3.2 provider mappings resolve correctly."""
    assert infer_institution_from_providers(["Mediros"]) == "Mediros"
    assert infer_institution_from_providers(["europacolon slovensko"]) == "Europacolon"
    assert infer_institution_from_providers(["europacolon"]) == "Europacolon"
    assert infer_institution_from_providers(["Poliklinika ProCare Central"]) == "ProCare"


def test_provider_mapping_still_empty_for_generic():
    """Generic providers (GP, insurance, pharma) still return None."""
    assert infer_institution_from_providers(["Random Hospital XYZ"]) is None
    assert infer_institution_from_providers([]) is None
    assert infer_institution_from_providers(["pediatr", "detská sestra"]) is None
    assert infer_institution_from_providers(["SANDOZ"]) is None  # pharma, not institution
    assert infer_institution_from_providers(["Praktická Ambulancia"]) is None  # generic GP
