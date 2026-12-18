"""Tests for GDrive folder hygiene tools."""

import json
from unittest.mock import MagicMock, patch

import pytest

from oncofiles.database import Database
from oncofiles.models import DocumentCategory
from oncofiles.tools.hygiene import (
    _DOCTYPE_TO_CATEGORY,
    _UNMANAGED_FOLDER_MAP,
    qa_analysis,
    reconcile_gdrive,
    validate_categories,
)
from tests.helpers import PRIMARY_TEST_UUID, make_doc

_FOLDER_MIME = "application/vnd.google-apps.folder"


def _mock_ctx(
    db: Database,
    gdrive: MagicMock | None = None,
    folder_id: str = "root_folder_123",
) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {
        "db": db,
        "files": MagicMock(),
        "gdrive": gdrive,
        "oauth_folder_id": folder_id,
        "primary_patient_id": PRIMARY_TEST_UUID,  # the clients' owner
    }
    return ctx


# ── reconcile_gdrive ─────────────────────────────────────────────────────────


async def test_reconcile_no_gdrive(db: Database):
    ctx = _mock_ctx(db, gdrive=None)
    result = json.loads(await reconcile_gdrive(ctx))
    assert "error" in result


@patch("oncofiles.config.GOOGLE_DRIVE_FOLDER_ID", "")
async def test_reconcile_no_folder_id(db: Database):
    ctx = _mock_ctx(db, gdrive=MagicMock(), folder_id="")
    result = json.loads(await reconcile_gdrive(ctx))
    assert "error" in result


@patch("oncofiles.tools.hygiene._count_files_in_folder", return_value=0)
@patch("oncofiles.tools.hygiene._list_root_items")
async def test_reconcile_detects_unknown_folders(mock_list, mock_count, db: Database):
    """Detects unknown folders, backups, root files, and empty managed folders."""
    mock_list.return_value = [
        {"id": "f1", "name": "labs — laboratórne výsledky", "mimeType": _FOLDER_MIME},
        {"id": "f2", "name": "Guidelines", "mimeType": _FOLDER_MIME},
        {"id": "f3", "name": ".zaloha_nazvov_20300302", "mimeType": _FOLDER_MIME},
        {"id": "f4", "name": "MyDoc.pdf", "mimeType": "application/pdf", "size": "1234"},
    ]

    ctx = _mock_ctx(db, gdrive=MagicMock())
    result = json.loads(await reconcile_gdrive(ctx, dry_run=True))

    assert result["summary"]["unknown_folders"] == 1
    assert result["unknown_folders"][0]["name"] == "Guidelines"
    assert result["unknown_folders"][0]["suggested_category"] == "reference"
    assert result["summary"]["backup_folders"] == 1
    assert result["summary"]["root_files"] == 1
    assert result["summary"]["empty_folders"] == 1
    assert result["empty_folders"][0]["category"] == "labs"


@patch("oncofiles.tools.hygiene._count_files_in_folder", return_value=0)
@patch("oncofiles.tools.hygiene._list_root_items")
async def test_reconcile_skips_metadata_folders(mock_list, mock_count, db: Database):
    """Empty metadata folders should not be flagged."""
    mock_list.return_value = [
        {"id": "f1", "name": "conversations — záznamy rozhovorov", "mimeType": _FOLDER_MIME},
        {"id": "f2", "name": "treatment — priebeh liečby", "mimeType": _FOLDER_MIME},
        {"id": "f3", "name": "research — výskum", "mimeType": _FOLDER_MIME},
    ]

    ctx = _mock_ctx(db, gdrive=MagicMock())
    result = json.loads(await reconcile_gdrive(ctx, dry_run=True))
    assert result["summary"]["empty_folders"] == 0


@patch("oncofiles.tools.hygiene._list_root_items")
async def test_reconcile_skips_manifest_but_not_other_underscore(mock_list, db: Database):
    """_manifest.json is skipped, but other _-prefixed files are detected."""
    mock_list.return_value = [
        {"id": "f1", "name": "_manifest.json", "mimeType": "application/json"},
        {"id": "f2", "name": "_ POURICOVANIE FOL FAX?.png", "mimeType": "image/png"},
    ]

    ctx = _mock_ctx(db, gdrive=MagicMock())
    result = json.loads(await reconcile_gdrive(ctx, dry_run=True))
    assert result["summary"]["root_files"] == 1
    assert result["root_files"][0]["name"] == "_ POURICOVANIE FOL FAX?.png"


@patch("oncofiles.tools.hygiene._count_files_in_folder", return_value=0)
@patch("oncofiles.tools.hygiene._list_root_items")
async def test_reconcile_detects_legacy_folders(mock_list, mock_count, db: Database):
    """Legacy category folders (surgical_report) are detected with merge target."""
    mock_list.return_value = [
        {"id": "f1", "name": "surgery — operácie", "mimeType": _FOLDER_MIME},
        {
            "id": "f2",
            "name": "surgical_report — operačné protokoly",
            "mimeType": _FOLDER_MIME,
        },
    ]

    ctx = _mock_ctx(db, gdrive=MagicMock())
    result = json.loads(await reconcile_gdrive(ctx, dry_run=True))

    assert result["summary"]["legacy_folders"] == 1
    assert result["legacy_folders"][0]["legacy_category"] == "surgical_report"
    assert result["legacy_folders"][0]["merge_target"] == "surgery"
    # Should NOT appear in unknown_folders
    assert result["summary"]["unknown_folders"] == 0


@patch("oncofiles.tools.hygiene._count_files_in_folder", return_value=0)
@patch("oncofiles.tools.hygiene._list_root_items")
@patch("oncofiles.gdrive_folders.ensure_folder_structure")
@patch("oncofiles.tools.hygiene._move_folder_contents", return_value=3)
async def test_reconcile_merges_legacy_execute(
    mock_move, mock_ensure, mock_list, mock_count, db: Database
):
    """Execute mode merges legacy folder contents and trashes the folder."""
    mock_list.return_value = [
        {"id": "f1", "name": "surgery — operácie", "mimeType": _FOLDER_MIME},
        {
            "id": "f2",
            "name": "surgical_report — operačné protokoly",
            "mimeType": _FOLDER_MIME,
        },
    ]
    mock_ensure.return_value = {"surgery": "surgery_id", "other": "other_id"}

    gdrive = MagicMock()
    ctx = _mock_ctx(db, gdrive=gdrive)
    result = json.loads(await reconcile_gdrive(ctx, dry_run=False))

    assert any("Merged" in a and "surgical_report" in a for a in result["actions_taken"])
    mock_move.assert_called_once_with(gdrive, "f2", "surgery_id")
    gdrive.trash_file.assert_any_call("f2")


@patch("oncofiles.tools.hygiene._count_files_in_folder", return_value=5)
@patch("oncofiles.tools.hygiene._list_root_items")
@patch("oncofiles.gdrive_folders.ensure_folder_structure")
async def test_reconcile_moves_root_files_execute(mock_ensure, mock_list, mock_count, db: Database):
    """Execute mode moves root-level files to 'other' folder."""
    mock_list.return_value = [
        {"id": "f1", "name": "other — ostatné", "mimeType": _FOLDER_MIME},
        {"id": "rf1", "name": "Scanned 30 Mar.pdf", "mimeType": "application/pdf"},
    ]
    mock_ensure.return_value = {"other": "other_id"}

    gdrive = MagicMock()
    ctx = _mock_ctx(db, gdrive=gdrive)
    result = json.loads(await reconcile_gdrive(ctx, dry_run=False))

    assert any("Moved root file" in a for a in result["actions_taken"])
    gdrive.move_file.assert_called_once_with("rf1", "other_id")


# ── validate_categories ───────────────────────────────────────────────────────


async def test_validate_no_docs(db: Database):
    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=True))
    assert result["summary"]["mismatches_found"] == 0


async def test_validate_detects_discharge_summary(db: Database):
    """category=report + doc_type=discharge_summary → flagged."""
    doc = make_doc(
        file_id="file_ds1",
        filename="20300227_JanaTestova_NOU_Report_Test.pdf",
        category=DocumentCategory.REPORT,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    await db.db.execute(
        "UPDATE documents SET structured_metadata = ? WHERE id = ?",
        (json.dumps({"document_type": "discharge_summary"}), doc.id),
    )
    await db.db.commit()

    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=True))
    assert result["summary"]["mismatches_found"] >= 1

    m = next(x for x in result["mismatches"] if x["doc_id"] == doc.id)
    assert m["current_category"] == "report"
    assert m["suggested_category"] == "discharge"


async def test_validate_corrects_surgical_report(db: Database):
    """dry_run=False updates category in DB."""
    doc = make_doc(
        file_id="file_sr1",
        filename="20300212_JanaTestova_NOU_Report_PICC.pdf",
        category=DocumentCategory.REPORT,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    await db.db.execute(
        "UPDATE documents SET structured_metadata = ? WHERE id = ?",
        (json.dumps({"document_type": "surgical_report"}), doc.id),
    )
    await db.db.commit()

    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=False))
    assert result["summary"]["corrected"] >= 1

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert updated.category == DocumentCategory.SURGERY


async def test_validate_skips_advocate(db: Database):
    """Advocate docs keep their category regardless of doc_type."""
    doc = make_doc(
        file_id="file_adv1",
        filename="20300301_Advocate_Notes.pdf",
        category=DocumentCategory.ADVOCATE,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    await db.db.execute(
        "UPDATE documents SET structured_metadata = ? WHERE id = ?",
        (json.dumps({"document_type": "chemo_sheet"}), doc.id),
    )
    await db.db.commit()

    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=True))
    flagged = [m for m in result["mismatches"] if m["doc_id"] == doc.id]
    assert len(flagged) == 0


async def test_validate_reference_by_filename(db: Database):
    """Docs in 'other' with DeVita in filename → reference."""
    doc = make_doc(
        file_id="file_ref1",
        filename="JanaTestova-Other-DeVita_Ch40_CRC.pdf",
        category=DocumentCategory.OTHER,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=True))
    assert result["summary"]["mismatches_found"] >= 1

    m = next(x for x in result["mismatches"] if x["doc_id"] == doc.id)
    assert m["suggested_category"] == "reference"


async def test_validate_genetics_by_filename(db: Database):
    """Pathology docs with genetics keywords → genetics."""
    doc = make_doc(
        file_id="file_gen1",
        filename="20300210_JanaTestova_NOU_Pathology_Genetika.pdf",
        category=DocumentCategory.PATHOLOGY,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=True))
    assert result["summary"]["mismatches_found"] >= 1

    m = next(x for x in result["mismatches"] if x["doc_id"] == doc.id)
    assert m["suggested_category"] == "genetics"


async def test_validate_corrects_genetics(db: Database):
    """Execute mode recategorizes genetics docs."""
    doc = make_doc(
        file_id="file_gen2",
        filename="20300210_JanaTestova_NOU_Pathology_Genetic.pdf",
        category=DocumentCategory.PATHOLOGY,
    )
    doc = await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    ctx = _mock_ctx(db)
    result = json.loads(await validate_categories(ctx, dry_run=False))
    assert result["summary"]["corrected"] >= 1

    updated = await db.get_document(doc.id, patient_id=PRIMARY_TEST_UUID)
    assert updated.category == DocumentCategory.GENETICS


# ── qa_analysis ───────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("admin_scope")  # qa_analysis is admin-only (#717)
async def test_qa_analysis_empty(db: Database):
    """Empty activity log returns zero findings."""
    ctx = _mock_ctx(db)
    result = json.loads(await qa_analysis(ctx, days=7))
    assert result["summary"]["total_calls"] == 0
    assert result["findings"] == []


@pytest.mark.usefixtures("admin_scope")
async def test_qa_analysis_with_errors(db: Database):
    """Errors in activity log produce findings."""
    from oncofiles.models import ActivityLogEntry

    for _i in range(3):
        await db.insert_activity_log(
            ActivityLogEntry(
                session_id="test-session",
                agent_id="auto",
                tool_name="broken_tool",
                patient_id=PRIMARY_TEST_UUID,
                status="error",
                error_message="Connection failed",
            )
        )

    ctx = _mock_ctx(db)
    result = json.loads(await qa_analysis(ctx, days=7))
    assert result["summary"]["total_errors"] >= 3
    assert any(f["type"] == "recurring_error" for f in result["findings"])


# ── Constants ─────────────────────────────────────────────────────────────────


def test_unmanaged_folder_map():
    valid = {c.value for c in DocumentCategory}
    for folder, cat in _UNMANAGED_FOLDER_MAP.items():
        assert cat in valid, f"'{folder}' → invalid '{cat}'"


def test_doctype_to_category_map():
    valid = {c.value for c in DocumentCategory}
    for dtype, cat in _DOCTYPE_TO_CATEGORY.items():
        assert cat in valid, f"'{dtype}' → invalid '{cat}'"
