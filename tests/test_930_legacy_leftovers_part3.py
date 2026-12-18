"""#930 part 3: the last invented-date and institution-fallback paths.

* ``rename_documents_to_standard`` (MCP tool) never builds a name from
  ``created_at`` or a literal placeholder date; an undated corrupted name is
  kept as it is.
* A Gmail attachment never takes the e-mail's date as its document date.
* ``backfill_missing_institutions`` skips curated / ``gdrive:`` rows on every
  path, the provider-keyword one included.

Synthetic values only (dates 2031+).
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from oncofiles.database import Database
from oncofiles.models import DocumentCategory
from tests.helpers import PRIMARY_TEST_UUID, make_doc

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"


def _ctx(db: Database) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db, "files": MagicMock()}
    return ctx


# ── rename_documents_to_standard: no invented date ──────────────────────────


def test_naming_tool_source_has_no_invented_dates():
    tree = ast.parse((SRC / "tools" / "naming.py").read_text())
    literals = {
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    }
    assert "20260101" not in literals
    assert "20260201" not in literals
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "strftime"
        ):
            target = ast.unparse(node.func.value)
            assert "created_at" not in target, target
            assert "modified" not in target, target


def _corrupted_name() -> str:
    # Over 255 characters → is_corrupted_filename() is true.
    return "scan_" + "x" * 260 + ".pdf"


async def test_undated_corrupted_name_is_kept(db: Database):
    from oncofiles.tools.naming import rename_documents_to_standard

    name = _corrupted_name()
    doc = make_doc(
        file_id="file_930p3_nodate",
        filename=name,
        original_filename=name,
        document_date=None,
        gdrive_modified_time=datetime(2033, 11, 27, 21, 43, tzinfo=UTC),
    )
    await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    with patch("oncofiles.tools.naming._get_gdrive", new=AsyncMock(return_value=None)):
        out = json.loads(await rename_documents_to_standard(_ctx(db), dry_run=True))

    assert out["renames"] == []
    assert out["stats"]["skipped"] == 1


async def test_dated_corrupted_name_uses_the_document_date(db: Database):
    from oncofiles.tools.naming import rename_documents_to_standard

    name = _corrupted_name()
    doc = make_doc(
        file_id="file_930p3_dated",
        filename=name,
        original_filename=name,
        document_date=date(2031, 4, 9),
    )
    await db.insert_document(doc, patient_id=PRIMARY_TEST_UUID)

    with patch("oncofiles.tools.naming._get_gdrive", new=AsyncMock(return_value=None)):
        out = json.loads(await rename_documents_to_standard(_ctx(db), dry_run=True))

    (entry,) = out["renames"]
    assert entry["new"].startswith("20310409_")


# ── Gmail attachments: the e-mail date is not the document date ─────────────


def test_gmail_attachment_document_date_has_no_fallback():
    """#1316: the Gmail label import files the attachment unchanged into the
    curated inbox / Drive-only path and builds no Document itself, so the
    e-mail's date can never become the document's date."""
    assert not (SRC / "gmail_sync.py").exists()
    tree = ast.parse((SRC / "gmail_import.py").read_text())
    calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert "Document" not in calls
    assert "insert_document" not in {c.rsplit(".", 1)[-1] for c in calls}


# ── Institution backfill: curated / gdrive: rows skipped on every path ──────


async def test_provider_path_skips_gdrive_rows(db: Database):
    from oncofiles.enhance import backfill_missing_institutions

    drive_only = make_doc(file_id="gdrive:synthetic930p3", institution=None)
    drive_only.category = DocumentCategory.LABS
    drive_only = await db.insert_document(drive_only, patient_id=PRIMARY_TEST_UUID)
    legacy = make_doc(file_id="file_930p3_legacy", institution=None)
    legacy.category = DocumentCategory.LABS
    legacy = await db.insert_document(legacy, patient_id=PRIMARY_TEST_UUID)
    meta = json.dumps({"providers": ["Synlab"]})
    await db.update_structured_metadata(drive_only.id, meta)
    await db.update_structured_metadata(legacy.id, meta)

    stats = await backfill_missing_institutions(db.db)

    assert stats["skipped_curated"] == 1
    assert stats["updated"] == 1
    async with db.db.execute(
        "SELECT id, institution FROM documents WHERE id IN (?, ?)", (drive_only.id, legacy.id)
    ) as cur:
        got = {r["id"]: r["institution"] for r in await cur.fetchall()}
    assert got == {drive_only.id: None, legacy.id: "Synlab"}
