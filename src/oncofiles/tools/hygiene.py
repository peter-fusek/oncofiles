"""GDrive folder hygiene: reconciliation, category validation, and cleanup tools."""

from __future__ import annotations

import asyncio
import json
import logging

from fastmcp import Context

from oncofiles.config import DOC_QUERY_LIMIT
from oncofiles.files_api import name_len
from oncofiles.gdrive_client import DriveWriteRefusedError
from oncofiles.gdrive_folders import CATEGORY_MERGES, bilingual_name, en_key_from_folder_name
from oncofiles.models import DocumentCategory
from oncofiles.sync import EXTRACTABLE_MIME_TYPES
from oncofiles.tools._helpers import (
    _gdrive_url,
    _get_db,
    _get_gdrive,
    _get_patient_id,
    _resolve_patient_id,
)

logger = logging.getLogger(__name__)

# Known unmanaged folders and their target categories
_UNMANAGED_FOLDER_MAP: dict[str, str] = {
    "Karta poistenca VSZP": "other",
    "Guidelines": "reference",
    "Analyzy": "reference",
}

# Document types from AI metadata that map directly to categories
_DOCTYPE_TO_CATEGORY: dict[str, str] = {
    "lab_report": "labs",
    "discharge_summary": "discharge",  # merged into discharge
    "pathology": "pathology",
    "imaging": "imaging",
    "surgical_report": "surgery",  # merged into surgery
    "genetics": "genetics",
    "consultation": "consultation",
    "referral": "referral",
    "chemo_sheet": "chemo_sheet",
    "prescription": "prescription",
    "preventive_checkup": "preventive",
    "vaccination": "vaccination",
    "dental": "dental",
    "discharge": "discharge",
}


def _get_sync_folder_id(ctx: Context) -> str:
    """Get the GDrive folder ID from config or OAuth tokens."""
    from oncofiles.config import GOOGLE_DRIVE_FOLDER_ID

    if GOOGLE_DRIVE_FOLDER_ID:
        return GOOGLE_DRIVE_FOLDER_ID
    return ctx.request_context.lifespan_context.get("oauth_folder_id", "")


async def reconcile_gdrive(
    ctx: Context,
    dry_run: bool = True,
) -> str:
    """Detect and fix GDrive folder structure issues.

    Scans for: unknown folders, root-level files not in any category folder,
    empty managed folders, and stale backup folders.

    Legacy (non-curated) folders only: a curated patient folder (README.md +
    _index.json) is write-protected and keeps its own fixed folder set.

    Args:
        dry_run: If True (default), report issues without making changes.
                 If False, move files, rename folders, and clean up backups.
    """
    # #852: legacy trigger, admin-only in every ONBOARDING_MODE until #853.
    from oncofiles.onboarding_gate import mcp_legacy_refusal

    if (refused := mcp_legacy_refusal("reconcile_gdrive")) is not None:
        return refused
    gdrive = await _get_gdrive(ctx)
    if not gdrive:
        return json.dumps({"error": "drive_not_connected"})

    folder_id = _get_sync_folder_id(ctx)
    if not folder_id:
        return json.dumps({"error": "no_sync_folder"})

    report: dict = {
        "unknown_folders": [],
        "legacy_folders": [],
        "root_files": [],
        "empty_folders": [],
        "backup_folders": [],
        "actions_taken": [],
    }

    # List all items directly under root
    items = await asyncio.to_thread(_list_root_items, gdrive, folder_id)

    managed_folder_ids: dict[str, str] = {}  # folder_name -> folder_id

    for item in items:
        name = item["name"]
        item_id = item["id"]
        is_folder = item["mimeType"] == "application/vnd.google-apps.folder"

        if is_folder:
            en_key = en_key_from_folder_name(name)
            if en_key and en_key in CATEGORY_MERGES:
                # Legacy folder that should be merged (e.g. surgical_report → surgery)
                target = CATEGORY_MERGES[en_key]
                report["legacy_folders"].append(
                    {
                        "name": name,
                        "id": item_id,
                        "legacy_category": en_key,
                        "merge_target": target,
                        "action": f"Merge contents into '{bilingual_name(target)}' and trash",
                    }
                )
            elif en_key:
                # Known managed folder
                managed_folder_ids[en_key] = item_id
            elif name.startswith(".zaloha_"):
                # Backup folder
                report["backup_folders"].append({"name": name, "id": item_id})
            else:
                # Unknown folder
                suggested = _UNMANAGED_FOLDER_MAP.get(name)
                report["unknown_folders"].append(
                    {
                        "name": name,
                        "id": item_id,
                        "suggested_category": suggested,
                        "action": (
                            f"Move contents to '{suggested}'"
                            if suggested
                            else "Manual review needed"
                        ),
                    }
                )
        else:
            # Root-level file
            if name == "_manifest.json":
                # Known metadata file — skip
                continue
            report["root_files"].append(
                {
                    "name": name,
                    "id": item_id,
                    "mime_type": item.get("mimeType", ""),
                    "size": item.get("size", ""),
                    "action": "Import to oncofiles and move to correct category folder",
                }
            )

    # Check which managed folders are empty
    for en_key, fid in managed_folder_ids.items():
        if en_key in ("conversations", "treatment", "research"):
            continue  # Metadata folders can be empty
        count = await asyncio.to_thread(_count_files_in_folder, gdrive, fid)
        if count == 0:
            report["empty_folders"].append({"name": bilingual_name(en_key), "category": en_key})

    # Execute mode
    if not dry_run:
        from oncofiles.gdrive_folders import ensure_folder_structure

        folder_map = await asyncio.to_thread(ensure_folder_structure, gdrive, folder_id)

        # Move contents of unknown folders to their target categories
        for uf in report["unknown_folders"]:
            target_cat = _UNMANAGED_FOLDER_MAP.get(uf["name"])
            if target_cat and target_cat in folder_map:
                target_folder = folder_map[target_cat]
                moved = await asyncio.to_thread(
                    _move_folder_contents, gdrive, uf["id"], target_folder
                )
                report["actions_taken"].append(
                    f"Moved {moved} files from '{uf['name']}' to '{bilingual_name(target_cat)}'"
                )

        # Merge legacy folders into their target categories
        for lf in report["legacy_folders"]:
            target_cat = lf["merge_target"]
            if target_cat in folder_map:
                target_folder = folder_map[target_cat]
                moved = await asyncio.to_thread(
                    _move_folder_contents, gdrive, lf["id"], target_folder
                )
                try:  # trash_file refuses a folder that is not empty (originals invariant)
                    await asyncio.to_thread(gdrive.trash_file, lf["id"])
                    kept = "trashed legacy folder"
                except DriveWriteRefusedError:
                    kept = "kept legacy folder (not empty)"
                report["actions_taken"].append(
                    f"Merged {moved} files from legacy '{lf['name']}' "
                    f"to '{bilingual_name(target_cat)}', {kept}"
                )

        # Move root-level files to 'other' category folder
        if report["root_files"] and "other" in folder_map:
            other_folder = folder_map["other"]
            for rf in report["root_files"]:
                try:
                    await asyncio.to_thread(gdrive.move_file, rf["id"], other_folder)
                    report["actions_taken"].append(
                        f"Moved root file '{rf['name']}' to '{bilingual_name('other')}'"
                    )
                except Exception:
                    logger.warning(
                        "Failed to move root file %s (%s)",
                        rf["id"],
                        name_len(rf["name"]),
                        exc_info=True,
                    )

        # Soft-delete backup folders
        for bf in report["backup_folders"]:
            try:  # trash_file refuses a folder that is not empty (originals invariant)
                await asyncio.to_thread(gdrive.trash_file, bf["id"])
                report["actions_taken"].append(f"Trashed backup folder '{bf['name']}'")
            except DriveWriteRefusedError:
                report["actions_taken"].append(f"Kept backup folder '{bf['name']}' (not empty)")

    report["summary"] = {
        "unknown_folders": len(report["unknown_folders"]),
        "legacy_folders": len(report["legacy_folders"]),
        "root_files": len(report["root_files"]),
        "empty_folders": len(report["empty_folders"]),
        "backup_folders": len(report["backup_folders"]),
        "dry_run": dry_run,
    }

    return json.dumps(report)


async def validate_categories(
    ctx: Context,
    dry_run: bool = True,
    patient_slug: str | None = None,
) -> str:
    """Validate and fix document categories by comparing with AI-detected document types.

    Checks each document's category against its structured_metadata.document_type.
    Reports mismatches and optionally corrects them.

    Args:
        dry_run: If True (default), report mismatches without fixing.
                 If False, update categories and move GDrive files.
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    gdrive = await _get_gdrive(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    docs = await db.list_documents(limit=DOC_QUERY_LIMIT, patient_id=pid)
    valid_categories = {c.value for c in DocumentCategory}

    mismatches: list[dict] = []
    corrected: list[dict] = []
    skipped: list[dict] = []

    for doc in docs:
        if not doc.structured_metadata:
            continue

        try:
            meta = json.loads(doc.structured_metadata)
        except (json.JSONDecodeError, TypeError):
            logger.info(
                "validate_categories: unparseable metadata for doc %d (%s)",
                doc.id,
                name_len(doc.filename),
            )
            continue

        # Check for legacy categories that need merging

        current_val = doc.category.value
        if current_val in CATEGORY_MERGES:
            target = CATEGORY_MERGES[current_val]
            entry = {
                "doc_id": doc.id,
                "filename": doc.filename,
                "current_category": current_val,
                "suggested_category": target,
                "reason": "legacy_category_merge",
            }
            # `corrected` is a list of entries (#930: it was `+= 1`, a TypeError
            # on every real run); same shape as the document_type branch below.
            if dry_run:
                entry["action"] = "would_correct"
                mismatches.append(entry)
            else:
                await db.update_document_category(doc.id, target)
                entry["action"] = "corrected"
                corrected.append(entry)
            continue

        # Advocate keyword sweep (#180): detect advocate files in other categories
        current = doc.category.value
        if current != "advocate":
            fn_lower = doc.filename.lower()
            advocate_keywords = ("advokat", "advocate", "pacientadvokat")
            if any(kw in fn_lower for kw in advocate_keywords):
                entry = {
                    "doc_id": doc.id,
                    "filename": doc.filename,
                    "current_category": current,
                    "suggested_category": "advocate",
                    "reason": "advocate_keyword_in_filename",
                }
                if dry_run:
                    entry["action"] = "would_correct"
                    mismatches.append(entry)
                else:
                    await db.update_document_category(doc.id, "advocate")
                    entry["action"] = "corrected"
                    corrected.append(entry)
                continue

        # Filename token rescue for "other" category (#176)
        # If file has an explicit category token in its name, use it
        if current == "other":
            from oncofiles.filename_parser import parse_filename

            reparsed = parse_filename(doc.filename, patient_id=pid)
            if reparsed.category and reparsed.category.value != "other":
                suggested = reparsed.category.value
                entry = {
                    "doc_id": doc.id,
                    "filename": doc.filename,
                    "current_category": current,
                    "suggested_category": suggested,
                    "reason": "filename_token_detected",
                }
                if dry_run:
                    entry["action"] = "would_correct"
                    mismatches.append(entry)
                else:
                    await db.update_document_category(doc.id, suggested)
                    entry["action"] = "corrected"
                    corrected.append(entry)
                continue

        doc_type = meta.get("document_type")
        if not doc_type:
            continue

        # Map AI document_type to expected category
        expected_category = _DOCTYPE_TO_CATEGORY.get(doc_type)

        # Also check direct match (doc_type might already be a valid category name)
        if not expected_category and doc_type in valid_categories:
            expected_category = doc_type

        if not expected_category:
            continue

        # Special cases: advocate docs should stay as advocate regardless of content type
        if current == "advocate":
            continue

        # Special case: reference docs should stay as reference
        if current == "reference":
            continue

        if current != expected_category:
            entry = {
                "doc_id": doc.id,
                "filename": doc.filename,
                "current_category": current,
                "ai_document_type": doc_type,
                "suggested_category": expected_category,
                "gdrive_url": _gdrive_url(doc.gdrive_id),
            }

            if not dry_run:
                # Update category in DB
                await db.update_document_category(doc.id, expected_category)

                # Move file in GDrive if available
                if gdrive and doc.gdrive_id:
                    try:
                        folder_id = _get_sync_folder_id(ctx)
                        if folder_id:
                            await _move_doc_to_correct_folder(
                                gdrive,
                                doc,
                                expected_category,
                                folder_id,
                                patient_id=pid,
                            )
                    except Exception:
                        logger.warning(
                            "Failed to move doc %d %s in GDrive after category change",
                            doc.id,
                            name_len(doc.filename),
                            exc_info=True,
                        )

                entry["action"] = "corrected"
                corrected.append(entry)
            else:
                entry["action"] = "would_correct"
                mismatches.append(entry)

    # Also detect "other" docs that should be "reference" based on filename patterns
    for doc in docs:
        if doc.category.value != "other":
            continue
        fn = doc.filename.lower()
        # Check filename + AI metadata for reference material patterns
        meta_str = (doc.structured_metadata or "").lower()
        ai_str = (doc.ai_summary or "").lower()
        combined = fn + " " + meta_str + " " + ai_str
        ref_keywords = (
            "devita",
            "nccn",
            "modra_kniha",
            "modrá_kniha",
            "modrakniha",
            "esmo",
            "guideline",
            "clinical practice guideline",
            "treatment protocol",
            "national comprehensive cancer",
        )
        is_reference = any(kw in combined for kw in ref_keywords) or (
            doc.institution == "VitalSource"
        )
        if is_reference:
            entry = {
                "doc_id": doc.id,
                "filename": doc.filename,
                "current_category": "other",
                "ai_document_type": "reference_material",
                "suggested_category": "reference",
                "gdrive_url": _gdrive_url(doc.gdrive_id),
            }

            if not dry_run:
                await db.update_document_category(doc.id, "reference")
                if gdrive and doc.gdrive_id:
                    try:
                        folder_id = _get_sync_folder_id(ctx)
                        if folder_id:
                            await _move_doc_to_correct_folder(
                                gdrive,
                                doc,
                                "reference",
                                folder_id,
                                patient_id=pid,
                            )
                    except Exception:
                        logger.warning(
                            "Failed to move doc %d %s in GDrive",
                            doc.id,
                            name_len(doc.filename),
                            exc_info=True,
                        )
                entry["action"] = "corrected"
                corrected.append(entry)
            else:
                entry["action"] = "would_correct"
                mismatches.append(entry)

    # Detect genetics docs miscategorized as pathology by filename
    for doc in docs:
        if doc.category.value != "pathology":
            continue
        fn = doc.filename.lower()
        if any(kw in fn for kw in ("genetik", "genetic", "kras", "nras", "braf", "msi", "mmr")):
            entry = {
                "doc_id": doc.id,
                "filename": doc.filename,
                "current_category": "pathology",
                "ai_document_type": "genetics",
                "suggested_category": "genetics",
                "gdrive_url": _gdrive_url(doc.gdrive_id),
            }

            if not dry_run:
                await db.update_document_category(doc.id, "genetics")
                if gdrive and doc.gdrive_id:
                    try:
                        folder_id = _get_sync_folder_id(ctx)
                        if folder_id:
                            await _move_doc_to_correct_folder(
                                gdrive,
                                doc,
                                "genetics",
                                folder_id,
                                patient_id=pid,
                            )
                    except Exception:
                        logger.warning(
                            "Failed to move doc %d %s in GDrive",
                            doc.id,
                            name_len(doc.filename),
                            exc_info=True,
                        )
                entry["action"] = "corrected"
                corrected.append(entry)
            else:
                entry["action"] = "would_correct"
                mismatches.append(entry)

    result = {
        "mismatches": mismatches if dry_run else [],
        "corrected": corrected if not dry_run else [],
        "skipped": skipped,
        "summary": {
            "total_docs": len(docs),
            "mismatches_found": len(mismatches) + len(corrected),
            "corrected": len(corrected),
            "dry_run": dry_run,
        },
    }

    return json.dumps(result)


# ── Helper functions ──────────────────────────────────────────────────────────


def _list_root_items(gdrive, folder_id: str) -> list[dict]:
    """List all items (files and folders) directly under a folder."""
    items: list[dict] = []
    page_token = None
    while True:
        response = (
            gdrive._service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(id, name, mimeType, size, modifiedTime)",
                pageSize=100,
                pageToken=page_token,
            )
            .execute()
        )
        items.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return items


def _count_files_in_folder(gdrive, folder_id: str) -> int:
    """Count non-folder items recursively in a folder."""
    count = 0
    page_token = None
    while True:
        response = (
            gdrive._service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(id, mimeType)",
                pageSize=100,
                pageToken=page_token,
            )
            .execute()
        )
        for item in response.get("files", []):
            if item["mimeType"] == "application/vnd.google-apps.folder":
                count += _count_files_in_folder(gdrive, item["id"])
            else:
                count += 1
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return count


def _move_folder_contents(gdrive, source_folder_id: str, target_folder_id: str) -> int:
    """Move all files from one folder to another. Returns count of moved files."""
    moved = 0
    page_token = None
    while True:
        response = (
            gdrive._service.files()
            .list(
                q=f"'{source_folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(id, name, mimeType)",
                pageSize=100,
                pageToken=page_token,
            )
            .execute()
        )
        for item in response.get("files", []):
            if item["mimeType"] != "application/vnd.google-apps.folder":
                gdrive.move_file(item["id"], target_folder_id)
                moved += 1
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return moved


async def _move_doc_to_correct_folder(
    gdrive, doc, target_category: str, root_folder_id: str, *, patient_id: str | None = None
) -> None:
    """Move a document's GDrive file to the correct category/year-month folder."""
    from oncofiles.gdrive_folders import (
        ensure_folder_structure,
        ensure_year_month_folder,
        get_category_folder_path,
        resolve_category_folder,
    )

    pt = "oncology"
    if patient_id:
        from oncofiles.patient_context import get_context

        pt = get_context(patient_id).get("patient_type", "oncology")
    folder_map = await asyncio.to_thread(
        ensure_folder_structure, gdrive, root_folder_id, patient_type=pt
    )

    cat_name, year_month = get_category_folder_path(
        target_category,
        doc.document_date.isoformat() if doc.document_date else None,
    )
    target_folder = resolve_category_folder(folder_map, cat_name, root_folder_id)
    if year_month:
        target_folder = await asyncio.to_thread(
            ensure_year_month_folder, gdrive, target_folder, year_month + "-01"
        )

    await asyncio.to_thread(gdrive.move_file, doc.gdrive_id, target_folder)
    logger.info(
        "Moved doc %d %s from %s to %s/%s",
        doc.id,
        name_len(doc.filename),
        doc.category.value,
        cat_name,
        year_month or "",
    )


async def qa_analysis(
    ctx: Context,
    days: int = 7,
) -> str:
    """Analyze activity logs for errors, slow tools, and improvement opportunities.

    **Admin-only (#717).** Aggregates the activity log of every patient (an
    ops view of the whole system), so a patient-scoped caller must not reach
    it: it would see other patients' tool usage and error patterns.

    Scans the audit trail for patterns: recurring errors, slow operations,
    failed storage, and usage trends. Returns actionable findings that can
    be used to create GitHub improvement issues.

    Args:
        days: Number of days to analyze (default 7).
    """
    from datetime import date, timedelta

    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("qa_analysis")
    except ValueError:
        return json.dumps({"error": "forbidden"})

    db = _get_db(ctx)

    date_from = date.today() - timedelta(days=days)
    date_to = date.today()

    # Get stats
    stats = await db.get_activity_stats(date_from=date_from, date_to=date_to)

    # Get errors
    from oncofiles.models import ActivityLogQuery

    error_query = ActivityLogQuery(
        status="error",
        date_from=date_from,
        date_to=date_to,
        limit=50,
    )
    errors = await db.search_activity_log(error_query)

    # Get slow operations (>10s)
    timeout_query = ActivityLogQuery(
        status="timeout",
        date_from=date_from,
        date_to=date_to,
        limit=50,
    )
    timeouts = await db.search_activity_log(timeout_query)

    # Analyze patterns
    findings: list[dict] = []

    # 1. Error patterns
    error_tools: dict[str, int] = {}
    error_messages: dict[str, int] = {}
    for e in errors:
        error_tools[e.tool_name] = error_tools.get(e.tool_name, 0) + 1
        if e.error_message:
            msg = e.error_message[:100]
            error_messages[msg] = error_messages.get(msg, 0) + 1

    for tool, count in sorted(error_tools.items(), key=lambda x: -x[1]):
        if count >= 2:
            findings.append(
                {
                    "type": "recurring_error",
                    "severity": "high" if count >= 5 else "medium",
                    "tool": tool,
                    "count": count,
                    "suggestion": f"Investigate {tool} — {count} errors in {days} days",
                }
            )

    # 2. Timeout patterns
    if timeouts:
        findings.append(
            {
                "type": "timeouts",
                "severity": "medium",
                "count": len(timeouts),
                "tools": list({t.tool_name for t in timeouts}),
                "suggestion": "Operations timing out — check server resources or optimize",
            }
        )

    # 3. Slow tools (avg >5s)
    for s in stats:
        avg_ms = s.get("avg_duration_ms", 0)
        if avg_ms and avg_ms > 5000 and s.get("count", 0) >= 3:
            findings.append(
                {
                    "type": "slow_tool",
                    "severity": "low",
                    "tool": s["tool_name"],
                    "avg_ms": round(avg_ms),
                    "count": s["count"],
                    "suggestion": (
                        f"{s['tool_name']} averages {avg_ms / 1000:.1f}s — consider optimization"
                    ),
                }
            )

    # 4. Usage summary
    total_calls = sum(s.get("count", 0) for s in stats)
    total_errors = sum(s.get("count", 0) for s in stats if s.get("status") == "error")
    error_rate = (total_errors / total_calls * 100) if total_calls > 0 else 0

    result = {
        "period": f"{date_from.isoformat()} to {date_to.isoformat()}",
        "summary": {
            "total_calls": total_calls,
            "total_errors": total_errors,
            "error_rate_pct": round(error_rate, 1),
            "total_timeouts": len(timeouts),
            "unique_tools": len(stats),
        },
        "findings": findings,
        "top_tools": sorted(stats, key=lambda s: -s.get("count", 0))[:10],
    }

    return json.dumps(result)


async def system_health(ctx: Context, patient_slug: str | None = None) -> str:
    """Get system health overview: sync history, document counts, resource usage, and errors.

    Returns a comprehensive status report useful for monitoring and debugging.
    Includes 7-day sync statistics, recent sync runs, memory usage, and document counts.

    Args:
        patient_slug: Optional — explicit patient slug (#429). Document counts
            are scoped to this patient; memory / uptime / sync stats are
            system-wide (not patient-scoped).
    """
    import resource
    import sys

    from oncofiles.config import VERSION
    from oncofiles.sync import get_sync_status

    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    # Document stats
    doc_count = await db.count_documents(patient_id=pid)
    unprocessed = await db.get_documents_without_ai(patient_id=pid)

    # Sync stats
    sync_stats = await db.get_sync_stats_summary(patient_id=pid)  # #540
    recent_syncs = await db.get_sync_history(limit=10, patient_id=pid)
    current_sync = get_sync_status()

    # Memory
    rusage = resource.getrusage(resource.RUSAGE_SELF)
    if sys.platform == "darwin":
        rss_mb = rusage.ru_maxrss / (1024 * 1024)
    else:
        rss_mb = rusage.ru_maxrss / 1024

    # Uptime
    started_at = ctx.request_context.lifespan_context.get("started_at")
    uptime_s = None
    if started_at:
        from datetime import UTC, datetime

        uptime_s = int((datetime.now(UTC) - started_at).total_seconds())

    result = {
        "version": VERSION,
        "uptime_s": uptime_s,
        "memory_rss_mb": round(rss_mb, 1),
        "documents": {
            "total": doc_count,
            "unenhanced": len(unprocessed),
        },
        "sync_current": current_sync,
        "sync_7d_summary": {
            "total": sync_stats.get("total_syncs", 0),
            "successful": sync_stats.get("successful", 0),
            "failed": sync_stats.get("failed", 0),
            "avg_duration_s": sync_stats.get("avg_duration_s"),
            "total_imported": sync_stats.get("total_imported", 0),
            "total_errors": sync_stats.get("total_errors", 0),
            "last_sync_at": sync_stats.get("last_sync_at"),
        },
        "recent_syncs": [
            {
                "started_at": s.get("started_at"),
                "status": s.get("status"),
                "trigger": s.get("sync_trigger"),
                "duration_s": s.get("duration_s"),
                "new": s.get("from_gdrive_new", 0),
                "errors": (s.get("from_gdrive_errors", 0) or 0)
                + (s.get("to_gdrive_errors", 0) or 0),
                "error_message": s.get("error_message"),
            }
            for s in recent_syncs
        ],
    }

    return json.dumps(result)


def _is_extractable(mime_type: str | None) -> bool:
    """Can the OCR / metadata pipeline read this file type at all? (#466, #475)

    The one notion of a "non-extractable" document (xlsx/docx/md/csv/…): the
    pipeline audit skips its OCR/AI/metadata gaps, and the user-facing stage
    (``document_stage``) treats its "text read" step as done.
    """
    return not mime_type or mime_type in EXTRACTABLE_MIME_TYPES


# User-facing filters of the status matrix → the per-document flag that must be true.
_STAGE_FILTERS = {"ready": "ready", "in_progress": "in_progress", "attention": "needs_attention"}


async def _build_document_matrix(
    db,
    filter_param: str = "all",
    limit: int = 500,
    offset: int = 0,
    patient_id: str | None = None,
    *,
    truncate_names: bool = True,
    inbox_items: list[dict] | None = None,
) -> dict:
    """Build document status matrix — shared by MCP tool and HTTP API.

    Returns: {"filter", "matched", "summary", "offset", "limit", "documents": [...]}

    The summary counts cover the entire patient's document set; the
    ``documents`` array is the paginated slice (offset + limit).

    Two views of "done" live side by side:

    * ``steps`` / ``ready`` / ``stage`` / ``attention_reason`` (and the summary's
      ``ready`` / ``in_progress`` / ``attention`` / ``extracted`` / ``named`` /
      ``filed``) come from ``document_stage``: the user-facing lifecycle
      uploaded → extracted → named → filed → ready. **The dashboard uses
      ``ready``.** Every document is in exactly one of ready / in_progress /
      attention, so the three counts add up to ``total``.
    * ``fully_complete`` keeps its legacy definition (OCR + AI summary +
      metadata + synced + named + date + institution). It needs an AI summary,
      which only the cloud path writes, so it does not measure readiness.

    ``is_standard_name`` / ``summary.standard_named`` use the naming standard
    that applies to the row (``document_stage.is_named``): the README contract
    for a curated row, the legacy underscore standard for any other.

    ``truncate_names``: the MCP tool keeps filenames cut to 60 characters; the
    dashboard route passes ``False`` and gets them whole.

    ``inbox_items``: the dashboard route passes the curated probe's in-memory
    inbox snapshot of this patient (``tools.curated.inbox_snapshot``); each
    file not yet backing a document row becomes an ``inbox: true`` row
    (``dashboard_inbox``) in ``all`` / ``in_progress`` / ``attention`` and is
    counted in ``total`` / ``in_progress`` / ``attention`` (and in
    ``summary.inbox``), so ready + in_progress + attention == total still
    holds. The MCP tool passes nothing.
    """
    from oncofiles import dashboard_inbox, document_stage
    from oncofiles.dashboard_activity import iso_utc

    limit = min(max(1, limit), 2000)
    offset = max(0, offset)
    pid = patient_id if patient_id is not None else _get_patient_id()

    # Fetch enough docs to satisfy offset + limit, capped at the pagination ceiling.
    docs = await db.list_documents(limit=max(limit + offset, DOC_QUERY_LIMIT), patient_id=pid)
    ocr_ids = await db.get_ocr_document_ids(patient_id=pid)
    rows = []

    # Pre-compute per-doc status flags for both rows and summary
    doc_statuses = []
    for doc in docs:
        has_ocr = doc.id in ocr_ids
        # #919: a curated document dated by month only has document_date NULL
        month = (
            None
            if doc.document_date is not None
            else document_stage.document_month(doc.file_id, doc.structured_metadata, doc.filename)
        )
        has_date = doc.document_date is not None or month is not None
        stage = document_stage.describe(
            filename=doc.filename,
            file_id=doc.file_id,
            structured_metadata=doc.structured_metadata,
            patient_id=pid,
            has_text=has_ocr,
            extractable=_is_extractable(doc.mime_type),
            gdrive_id=doc.gdrive_id,
            sync_state=doc.sync_state,
            outside_folder=bool(doc.gdrive_parent_outside_root),
            has_date=has_date,
            mime_type=doc.mime_type,
        )
        status = {
            "doc": doc,
            "month": month,
            "has_ocr": has_ocr,
            "has_ai": doc.ai_summary is not None,
            "has_metadata": bool(doc.structured_metadata),
            "is_synced": doc.gdrive_id is not None,
            "is_standard": stage["steps"]["named"],
            "has_date": has_date,
            "has_institution": doc.institution is not None,
            "curated": stage["curated"],
            "steps": stage["steps"],
            "ready": stage["ready"],
            "stage": stage["stage"],
            "attention_reason": stage["attention_reason"],
            "review_reasons": stage["review_reasons"],
            "needs_attention": stage["attention_reason"] is not None,
        }
        status["in_progress"] = not status["ready"] and not status["needs_attention"]
        status["fully_complete"] = all(
            [
                status["has_ocr"],
                status["has_ai"],
                status["has_metadata"],
                status["is_synced"],
                status["is_standard"],
                status["has_date"],
                status["has_institution"],
            ]
        )
        doc_statuses.append(status)

    # First: build the full filtered set, THEN slice by offset + limit. Pagination
    # has to happen after filtering, otherwise pages 2+ would skip filtered-out rows
    # silently (#419 follow-up — the old code only tracked `len(rows) >= limit`
    # and couldn't support offset correctly even if added).
    stage_flag = _STAGE_FILTERS.get(filter_param)
    all_filtered: list[dict] = []
    for s in doc_statuses:
        doc = s["doc"]
        skip = (
            (filter_param == "missing_ocr" and s["has_ocr"])
            or (filter_param == "missing_ai" and s["has_ai"])
            or (filter_param == "missing_metadata" and s["has_metadata"])
            or (filter_param == "missing_date" and s["has_date"])
            or (filter_param == "missing_institution" and s["has_institution"])
            or (filter_param == "not_synced" and s["is_synced"])
            or (filter_param == "not_renamed" and s["is_standard"])
            or (filter_param == "incomplete" and s["fully_complete"])
            or (stage_flag is not None and not s[stage_flag])
        )
        if skip:
            continue
        all_filtered.append(
            {
                "id": doc.id,
                "filename": doc.filename[:60] if truncate_names else doc.filename,
                "category": doc.category.value,
                # #919: a month-precision date is "YYYY-MM" (the dashboard shows
                # 03/2027); the shape itself says the precision, no extra key
                "date": str(doc.document_date) if doc.document_date else s["month"],
                "institution": doc.institution,
                "gdrive_id": doc.gdrive_id,
                "has_ocr": s["has_ocr"],
                "has_ai": s["has_ai"],
                "has_metadata": s["has_metadata"],
                "has_date": s["has_date"],
                "has_institution": s["has_institution"],
                "is_synced": s["is_synced"],
                "is_standard_name": s["is_standard"],
                "fully_complete": s["fully_complete"],
                # #1645 U-069: the grid card title (description part of a standard name)
                "description": document_stage.title_description(doc.filename),
                # the user-facing lifecycle (document_stage)
                "uploaded_at": iso_utc(doc.created_at),
                "curated": s["curated"],
                "steps": dict(s["steps"]),
                "ready": s["ready"],
                "stage": s["stage"],
                "attention_reason": s["attention_reason"],
                # #919: review reason codes (never text) for the per-row help
                "review_reasons": list(s["review_reasons"]),
            }
        )

    # Inbox files (#921 follow-up): no document row yet; shown from the probe's
    # snapshot. A Drive id that already backs a row (filed meanwhile) is dropped.
    known_drive_ids = {d.gdrive_id for d in docs if d.gdrive_id}
    known_drive_ids |= {
        d.file_id.split(":", 1)[1] for d in docs if (d.file_id or "").startswith("gdrive:")
    }
    # #950 phase 3: a held file copied into the inbox is already shown by its
    # holding row (with its text); its inbox entry would be the same document.
    from oncofiles.holding_store import is_holding_file_id, moved_drive_id

    known_drive_ids |= {
        m
        for d in docs
        if is_holding_file_id(d.file_id) and (m := moved_drive_id(d.structured_metadata))
    }
    inbox_rows = dashboard_inbox.rows(inbox_items, known_drive_ids)
    if filter_param in ("all", "in_progress", "attention"):
        for r in inbox_rows:
            attention = r["attention_reason"] is not None
            if filter_param == "all" or (filter_param == "attention") == attention:
                all_filtered.append(r)

    total_matched = len(all_filtered)
    rows = all_filtered[offset : offset + limit]

    # Summary counts (reuse pre-computed flags)
    inbox_attention = sum(1 for r in inbox_rows if r["attention_reason"] is not None)
    total = len(doc_statuses) + len(inbox_rows)
    summary = {
        "total": total,
        "with_ocr": sum(1 for s in doc_statuses if s["has_ocr"]),
        "with_ai": sum(1 for s in doc_statuses if s["has_ai"]),
        "with_metadata": sum(1 for s in doc_statuses if s["has_metadata"]),
        "synced": sum(1 for s in doc_statuses if s["is_synced"]),
        "standard_named": sum(1 for s in doc_statuses if s["is_standard"]),
        "with_date": sum(1 for s in doc_statuses if s["has_date"]),
        "with_institution": sum(1 for s in doc_statuses if s["has_institution"]),
        "fully_complete": sum(1 for s in doc_statuses if s["fully_complete"]),
        # the user-facing lifecycle: ready + in_progress + attention == total
        "ready": sum(1 for s in doc_statuses if s["ready"]),
        "in_progress": sum(1 for s in doc_statuses if s["in_progress"])
        + len(inbox_rows)
        - inbox_attention,
        "attention": sum(1 for s in doc_statuses if s["needs_attention"]) + inbox_attention,
        "inbox": len(inbox_rows),
        "extracted": sum(1 for s in doc_statuses if s["steps"]["extracted"]),
        "named": sum(1 for s in doc_statuses if s["steps"]["named"]),
        "filed": sum(1 for s in doc_statuses if s["steps"]["filed"]),
    }

    return {
        "filter": filter_param,
        "matched": total_matched,
        "returned": len(rows),
        "offset": offset,
        "limit": limit,
        "summary": summary,
        "documents": rows,
    }


async def get_document_status_matrix(
    ctx: Context,
    filter: str = "all",
    limit: int = 500,
    offset: int = 0,
    patient_slug: str | None = None,
) -> str:
    """Get per-document status matrix showing OCR, AI, metadata, sync, and rename state.

    Returns a paginated table of documents with their processing status at each
    pipeline stage. Summary counts cover the entire patient set (not the slice).
    Response fields: ``filter``, ``matched`` (total filter hits),
    ``returned`` (this page size), ``offset``, ``limit``, ``summary``, ``documents``.

    Args:
        filter: Filter documents — 'all', 'missing_ocr', 'missing_ai', 'missing_metadata',
                'missing_date', 'missing_institution', 'not_synced', 'not_renamed',
                'incomplete' (any gap); by user-facing stage: 'ready', 'in_progress',
                'attention' (each row has ``steps``, ``ready``, ``stage``,
                ``attention_reason``).
        limit: Page size (default 500, max 2000). Previous default was 100 —
               caused silent truncation in Oncoteam dashboard (#419).
        offset: Skip this many filter-matching documents (for pagination beyond ``limit``).
        patient_slug: Optional — explicit patient slug (#429).
    """
    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)
    result = await _build_document_matrix(
        db, filter_param=filter, limit=limit, offset=offset, patient_id=pid
    )
    return json.dumps(result)


async def get_pipeline_status(ctx: Context, patient_slug: str | None = None) -> str:
    """Get pipeline operations status: scheduled jobs, stage counts, and sync history.

    Shows the jobs the running scheduler really has (trigger, next run, last
    outcome; null when no scheduler runs in this process) and how many
    documents are at each pipeline stage (OCR → AI → metadata → sync → rename).

    Args:
        patient_slug: Optional — explicit patient slug (#429). Stage counts are
            scoped to this patient; scheduler / job history is system-wide.
    """
    import resource
    import sys

    from oncofiles import scheduler_singleton
    from oncofiles.config import VERSION
    from oncofiles.document_stage import is_named
    from oncofiles.sync import get_sync_status

    def _named(d) -> bool:
        # curated rows follow the README contract, legacy rows the underscore standard
        return is_named(
            d.filename,
            file_id=d.file_id,
            structured_metadata=d.structured_metadata,
            patient_id=pid,
            mime_type=d.mime_type,
        )

    db = _get_db(ctx)

    # Pipeline stage counts
    pid = await _resolve_patient_id(patient_slug, ctx)
    docs = await db.list_documents(limit=DOC_QUERY_LIMIT, patient_id=pid)
    total = len(docs)
    with_ai = sum(1 for d in docs if d.ai_summary)
    with_metadata = sum(1 for d in docs if d.structured_metadata and d.structured_metadata != "")
    synced = sum(1 for d in docs if d.gdrive_id)
    standard = sum(1 for d in docs if _named(d))
    with_date = sum(1 for d in docs if d.document_date)
    with_institution = sum(1 for d in docs if d.institution)

    # Sync state
    sync_stats = await db.get_sync_stats_summary(patient_id=pid)  # #540
    recent_syncs = await db.get_sync_history(limit=5, patient_id=pid)
    current_sync = get_sync_status()

    # Memory
    rusage = resource.getrusage(resource.RUSAGE_SELF)
    if sys.platform == "darwin":
        rss_mb = rusage.ru_maxrss / (1024 * 1024)
    else:
        rss_mb = rusage.ru_maxrss / 1024

    result = {
        "version": VERSION,
        "memory_rss_mb": round(rss_mb, 1),
        "pipeline_stages": {
            "total_documents": total,
            "with_ai_summary": with_ai,
            "with_structured_metadata": with_metadata,
            "with_date": with_date,
            "with_institution": with_institution,
            "synced_to_gdrive": synced,
            "standard_filename": standard,
            "fully_complete": sum(
                1
                for d in docs
                if d.ai_summary
                and d.structured_metadata
                and d.gdrive_id
                and d.document_date
                and d.institution
                and _named(d)
            ),
        },
        # The jobs the process's scheduler really has (#704): a hand-written
        # catalogue here went stale and listed jobs that no longer exist.
        # None = no scheduler runs in this process (stdio, SYNC_ENABLED=false).
        "scheduled_jobs": scheduler_singleton.job_snapshot(),
        "sync_current": current_sync,
        "sync_7d": {
            "total": sync_stats.get("total_syncs", 0),
            "successful": sync_stats.get("successful", 0),
            "failed": sync_stats.get("failed", 0),
            "avg_duration_s": sync_stats.get("avg_duration_s"),
        },
        "recent_syncs": [
            {
                "started_at": s.get("started_at"),
                "trigger": s.get("sync_trigger"),
                "status": s.get("status"),
                "duration_s": s.get("duration_s"),
            }
            for s in recent_syncs
        ],
    }

    return json.dumps(result)


async def audit_document_pipeline(ctx: Context, patient_slug: str | None = None) -> str:
    """Per-patient pipeline audit: stuck docs, group/split stats, and AI call history.

    Surfaces gaps that the dashboard pipeline bars summarise (missing OCR/AI/metadata/
    institution/standard name) plus grouping/splitting stats (group_id populated,
    orphan parts, size mismatches) and counts of the three doc_analysis AI calls from
    prompt_log (doc_composition / doc_consolidation / doc_relationships).

    Use this tool when documents appear stuck at Institution/Named/Complete and you
    need to decide which backfill to run next. See GitHub issue #396 for motivation.

    Args:
        patient_slug: Optional — explicit patient slug (#429).
    """
    from oncofiles.document_stage import is_named

    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    docs = await db.list_documents(limit=DOC_QUERY_LIMIT, patient_id=pid)

    # Patient-scoped OCR page counts — single query also collects
    # multi_page_ids in the same pass, replacing a correlated subquery per
    # PDF for split candidates (N+1 under Turso). Cannot reuse
    # `get_ocr_document_ids(patient_id=)` because we need page_count too.
    async with db.db.execute(
        """
        SELECT dp.document_id, COUNT(*) AS page_count
        FROM document_pages dp
        JOIN documents d ON d.id = dp.document_id
        WHERE d.patient_id = ? AND d.deleted_at IS NULL
        GROUP BY dp.document_id
        """,
        (pid,),
    ) as cursor:
        page_rows = await cursor.fetchall()
    ocr_ids = {r["document_id"] for r in page_rows}
    multi_page_ids = {
        r["document_id"] for r in page_rows if (r["page_count"] if r["page_count"] else 0) >= 2
    }

    totals = {
        "total_documents": len(docs),
        "pdfs": sum(1 for d in docs if d.mime_type == "application/pdf"),
        "images": sum(1 for d in docs if d.mime_type.startswith("image/")),
    }

    gaps = {
        "missing_ocr": 0,
        "missing_ai": 0,
        "missing_metadata": 0,
        "missing_date": 0,
        "missing_institution": 0,
        "not_synced": 0,
        "not_standard_named": 0,
        "fully_complete": 0,
        "non_extractable_skipped": 0,
        # #477: files that live in GDrive under a DIFFERENT parent than the
        # patient's sync root (typically 3rd-party services like PacientAdvokat
        # that register their own uploads with us). Counted separately so users
        # can see "16 external-location docs" instead of a scary "16 missing".
        "external_location": 0,
        # #477: files that are gone from GDrive entirely (404 or trashed).
        "deleted_remote": 0,
    }
    stuck_samples: list[dict] = []
    for doc in docs:
        # Non-extractable mimes (xlsx/docx/md/csv/etc.) can't be OCR'd or AI-enhanced —
        # #466 filters them from extract_all_metadata. The audit must mirror that: only
        # count OCR/AI/metadata gaps for mimes the pipeline can actually handle. (#475)
        is_extractable = _is_extractable(doc.mime_type)

        # has_ocr: either document_pages rows OR legacy ingest (ai_summary+metadata
        # populated before document_pages table existed, so no per-page breakdown).
        has_ocr = doc.id in ocr_ids or (
            doc.ai_summary is not None and bool(doc.structured_metadata)
        )
        has_ai = doc.ai_summary is not None
        has_metadata = bool(doc.structured_metadata)
        has_date = doc.document_date is not None
        has_institution = doc.institution is not None
        is_synced = doc.gdrive_id is not None
        is_standard = is_named(
            doc.filename,
            file_id=doc.file_id,
            structured_metadata=doc.structured_metadata,
            patient_id=pid,
            mime_type=doc.mime_type,
        )

        # Extraction gaps only apply when the pipeline can actually extract.
        if is_extractable:
            if not has_ocr:
                gaps["missing_ocr"] += 1
            if not has_ai:
                gaps["missing_ai"] += 1
            if not has_metadata:
                gaps["missing_metadata"] += 1
        else:
            gaps["non_extractable_skipped"] += 1

        if not has_date:
            gaps["missing_date"] += 1
        if not has_institution:
            gaps["missing_institution"] += 1
        if not is_synced:
            gaps["not_synced"] += 1
        if not is_standard:
            gaps["not_standard_named"] += 1
        if doc.gdrive_parent_outside_root:
            gaps["external_location"] += 1
        if doc.sync_state == "deleted_remote":
            gaps["deleted_remote"] += 1

        # "fully_complete" is permissive for non-extractable: OCR/AI/meta are moot.
        extraction_complete = (not is_extractable) or (has_ocr and has_ai and has_metadata)
        if extraction_complete and has_date and has_institution and is_synced and is_standard:
            gaps["fully_complete"] += 1
            continue

        if len(stuck_samples) < 20:
            reasons = []
            if is_extractable:
                if not has_ocr:
                    reasons.append("no_ocr")
                if not has_ai:
                    reasons.append("no_ai")
                if not has_metadata:
                    reasons.append("no_metadata")
            if not has_date:
                reasons.append("no_date")
            if not has_institution:
                reasons.append("no_institution")
            if not is_synced:
                reasons.append("not_synced")
            if not is_standard:
                reasons.append("not_standard_named")
            # Skip non-extractable docs from stuck_sample if their only "issues" were
            # extraction-related (which don't apply to them).
            if not reasons:
                continue
            stuck_samples.append(
                {
                    "id": doc.id,
                    "filename": doc.filename[:80],
                    "category": doc.category.value,
                    "mime_type": doc.mime_type,
                    "gdrive_url": _gdrive_url(doc.gdrive_id),
                    "last_ai_processed_at": doc.ai_processed_at.isoformat()
                    if doc.ai_processed_at
                    else None,
                    "reasons": reasons,
                }
            )

    # Group stats computed from the docs list (already patient-scoped).
    grouped_docs = sum(1 for d in docs if d.group_id)
    distinct_groups = len({d.group_id for d in docs if d.group_id})
    split_from_source = sum(1 for d in docs if d.split_source_doc_id is not None)
    split_candidates_pending = sum(
        1
        for d in docs
        if d.mime_type == "application/pdf" and d.group_id is None and d.id in multi_page_ids
    )

    # Orphan parts: group_id set but either total_parts NULL or actual row count mismatches.
    async with db.db.execute(
        """
        SELECT group_id, MAX(total_parts) AS declared_total, COUNT(*) AS actual_count
        FROM documents
        WHERE patient_id = ? AND deleted_at IS NULL AND group_id IS NOT NULL
        GROUP BY group_id
        """,
        (pid,),
    ) as cursor:
        group_rows = await cursor.fetchall()

    orphan_parts = 0
    size_mismatch_groups: list[dict] = []
    for raw in group_rows:
        # Row may be sqlite3.Row (local dev/tests) or dict (Turso prod).
        g = dict(raw) if not isinstance(raw, dict) else raw
        declared = g.get("declared_total")
        actual = g.get("actual_count") or 0
        if declared is None:
            orphan_parts += actual
            continue
        if actual != declared:
            orphan_parts += abs(actual - declared)
            size_mismatch_groups.append(
                {
                    "group_id": g.get("group_id"),
                    "declared_total": declared,
                    "actual_count": actual,
                }
            )

    group_stats = {
        "grouped_documents": grouped_docs,
        "distinct_groups": distinct_groups,
        "split_from_source": split_from_source,
        "split_candidates_pending": split_candidates_pending,
        "orphan_parts": orphan_parts,
        "size_mismatch_groups": size_mismatch_groups[:10],
    }

    # AI-call observability — prompt_log breakdown scoped to patient.
    prompt_stats = await db.get_prompt_log_stats(patient_id=pid)
    composition_stats = {
        k: prompt_stats.get(k, {"count": 0, "errors": 0})
        for k in ("doc_composition", "doc_consolidation", "doc_relationships")
    }

    suggested_actions: list[dict] = []
    if gaps["missing_ai"] > 0:
        suggested_actions.append(
            {
                "tool": "backfill_ai_classification",
                "params": {"limit": min(gaps["missing_ai"], 20)},
                "reason": f"{gaps['missing_ai']} docs missing AI classification",
            }
        )
    if gaps["missing_metadata"] > 0:
        suggested_actions.append(
            {
                "tool": "extract_all_metadata",
                "params": {},
                "reason": (
                    f"{gaps['missing_metadata']} docs missing structured_metadata "
                    "(run after AI classification)"
                ),
            }
        )
    if gaps["not_standard_named"] > 0:
        suggested_actions.append(
            {
                "tool": "rename_documents_to_standard",
                "params": {"limit": min(gaps["not_standard_named"], 20)},
                "reason": f"{gaps['not_standard_named']} docs not in canonical filename format",
            }
        )
    if split_candidates_pending > 0:
        suggested_actions.append(
            {
                "tool": "detect_and_split_documents",
                "params": {"dry_run": False, "limit": min(split_candidates_pending, 10)},
                "reason": (
                    f"{split_candidates_pending} multi-page PDFs may contain "
                    "multiple logical documents"
                ),
            }
        )
    if composition_stats["doc_consolidation"]["count"] == 0 and totals["total_documents"] > 5:
        suggested_actions.append(
            {
                "tool": "detect_and_consolidate_documents",
                "params": {"dry_run": False},
                "reason": "doc_consolidation AI call has never run for this patient",
            }
        )

    incomplete = totals["total_documents"] - gaps["fully_complete"]
    summary_lines = [
        f"**Patient `{pid}`** — {totals['total_documents']} documents "
        f"({gaps['fully_complete']} fully complete, {incomplete} with gaps).",
    ]
    if incomplete:
        top_gaps = [(k, v) for k, v in gaps.items() if k != "fully_complete" and v > 0]
        top_gaps.sort(key=lambda kv: -kv[1])
        summary_lines.append(
            "Gaps: " + ", ".join(f"{name}={count}" for name, count in top_gaps[:5])
        )
    if split_candidates_pending or orphan_parts:
        summary_lines.append(
            f"Grouping: {grouped_docs} grouped / {distinct_groups} groups / "
            f"{split_candidates_pending} split candidates pending / {orphan_parts} orphan parts."
        )
    if suggested_actions:
        summary_lines.append("Next: " + ", ".join(a["tool"] for a in suggested_actions[:3]))

    return json.dumps(
        {
            "patient_id": pid,
            "summary_markdown": "\n".join(summary_lines),
            "totals": totals,
            "pipeline_gaps": gaps,
            "group_stats": group_stats,
            "ai_composition_calls": composition_stats,
            "stuck_sample": stuck_samples,
            "suggested_actions": suggested_actions,
            "disclaimer": (
                "Informational only. Pipeline stats describe document processing state, "
                "not clinical facts. Any downstream medical interpretation requires "
                "verification by a human oncologist."
            ),
        }
    )


async def list_tool_definitions(ctx: Context) -> str:
    """List all registered MCP tools with their descriptions and parameter schemas.

    Returns the complete tool inventory for discovery and documentation.
    Useful for agents to understand available capabilities.
    """
    mcp_server = ctx.fastmcp
    tools = await mcp_server.list_tools()

    tool_list = []
    for t in sorted(tools, key=lambda x: x.name):
        entry = {
            "name": t.name,
            "description": (t.description or "")[:200],
        }
        if hasattr(t, "parameters") and t.parameters:
            params = t.parameters
            if isinstance(params, dict):
                props = params.get("properties", {})
                entry["parameters"] = list(props.keys()) if props else []
            else:
                entry["parameters"] = []
        tool_list.append(entry)

    return json.dumps(
        {
            "total_tools": len(tool_list),
            "tools": tool_list,
        }
    )


async def _build_reconciliation_report(
    db, gdrive, folder_id: str, patient_id: str | None = None
) -> dict:
    """Build DB vs GDrive reconciliation report — shared by API endpoint.

    Compares documents in DB against files in GDrive to find:
    - docs in DB whose gdrive_id doesn't exist in GDrive
    - files in GDrive not tracked in DB (orphans)
    - filename mismatches between DB and GDrive
    """
    # Fetch both sides
    gdrive_files = await asyncio.to_thread(gdrive.list_folder, folder_id)
    pid = patient_id if patient_id is not None else _get_patient_id()
    db_docs = await db.list_documents(limit=DOC_QUERY_LIMIT, patient_id=pid)

    # Build lookup maps
    # GDrive: id -> file dict (exclude metadata JSON files)
    gdrive_by_id: dict[str, dict] = {}
    for f in gdrive_files:
        if f["name"].endswith(".metadata.json"):
            continue
        gdrive_by_id[f["id"]] = f

    # DB: gdrive_id -> doc (only docs that have a gdrive_id)
    db_by_gdrive_id: dict[str, object] = {}
    for doc in db_docs:
        if doc.gdrive_id:
            db_by_gdrive_id[doc.gdrive_id] = doc

    # In DB but not in GDrive's sync-root listing — classify per #477 so the
    # dashboard doesn't alarm the user about docs that are actually fine
    # (external_location) or already known-gone (deleted_remote).
    in_db_not_gdrive = []
    in_db_external_location = []
    in_db_deleted_remote = []
    for doc in db_docs:
        if not doc.gdrive_id or doc.gdrive_id in gdrive_by_id:
            continue
        entry = {
            "id": doc.id,
            "filename": doc.filename,
            "gdrive_id": doc.gdrive_id,
        }
        if doc.sync_state == "deleted_remote":
            in_db_deleted_remote.append(entry)
        elif doc.gdrive_parent_outside_root:
            in_db_external_location.append(entry)
        else:
            # Unclassified: sync cycle hasn't reached this doc yet, or the
            # metadata fetch is failing with non-404. Surface as legacy missing.
            in_db_not_gdrive.append(entry)

    # In GDrive but not in DB — classify into three buckets so the dashboard
    # renders each class with the right tone (#481):
    #   - expected_orphans + reason="system_file": manifest/md/OCR companions
    #     sync writes intentionally; info-gray, not an error.
    #   - expected_orphans + reason="unsupported_extension": files whose
    #     extension isn't in sync's SUPPORTED_EXTENSIONS — sync skips them
    #     upstream (_should_sync in sync.py), so they were never candidates
    #     for ingestion. Most common source: user drops .zip/.doc/.mp3 into
    #     the sync folder (e.g. SK insurance-portal ZIP exports). Info-gray.
    #   - in_gdrive_not_db: genuine orphans — file IS a supported type but
    #     sync failed to ingest it. Error-red, action required.
    #
    # Pre-#481 only the first bucket existed; everything non-system landed
    # in in_gdrive_not_db and showed as scary red alarm, matching the
    # #475 class of "audit logic must mirror sync's filter intent".
    from oncofiles.sync import SUPPORTED_EXTENSIONS

    in_gdrive_not_db = []
    expected_orphans = []
    system_suffixes = (".json", ".md", "_OCR.txt")
    system_prefixes = ("_manifest", "research-library", "treatment-timeline")
    for gid, gfile in gdrive_by_id.items():
        if gid not in db_by_gdrive_id:
            name = gfile["name"]
            is_system = (
                any(name.endswith(s) for s in system_suffixes)
                or any(name.startswith(p) for p in system_prefixes)
                or "conversation-log" in name
            )
            ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
            is_unsupported_ext = bool(ext) and ext not in SUPPORTED_EXTENSIONS
            entry: dict = {"gdrive_id": gid, "name": name}
            if is_system:
                entry["system"] = True
                entry["reason"] = "system_file"
                expected_orphans.append(entry)
            elif is_unsupported_ext:
                entry["system"] = False
                entry["reason"] = "unsupported_extension"
                entry["extension"] = ext
                expected_orphans.append(entry)
            else:
                entry["system"] = False
                in_gdrive_not_db.append(entry)

    # Filename mismatches (docs that exist in both)
    filename_mismatch = []
    for gid, doc in db_by_gdrive_id.items():
        gfile = gdrive_by_id.get(gid)
        if gfile and doc.filename != gfile["name"]:
            filename_mismatch.append(
                {
                    "id": doc.id,
                    "db_filename": doc.filename,
                    "gdrive_filename": gfile["name"],
                    "gdrive_id": gid,
                }
            )

    return {
        "db_count": len(db_docs),
        "gdrive_count": len(gdrive_by_id),
        "in_db_not_gdrive": in_db_not_gdrive,
        "in_db_external_location": in_db_external_location,
        "in_db_deleted_remote": in_db_deleted_remote,
        "in_gdrive_not_db": in_gdrive_not_db,
        "expected_orphans": expected_orphans,
        "filename_mismatch": filename_mismatch,
        # Health excludes external_location + deleted_remote — those are known,
        # classified states, not reconciliation failures. #477
        "healthy": (
            len(in_db_not_gdrive) == 0
            and len(in_gdrive_not_db) == 0
            and len(filename_mismatch) == 0
        ),
    }


# Error codes of audit_gdrive_folder_hygiene (#1153). A failure must never
# look like an empty, clean folder (``folders_scanned: 0``).
AUDIT_DRIVE_NOT_CONNECTED = "drive_not_connected"
AUDIT_AUTH_FAILED = "auth_failed"
AUDIT_PERMISSION_DENIED = "permission_denied"
AUDIT_FOLDER_NOT_FOUND = "folder_not_found"
AUDIT_NETWORK_UNAVAILABLE = "network_unavailable"
AUDIT_DRIVE_ERROR = "drive_error"

_AUDIT_ERROR_TEXT = {
    AUDIT_DRIVE_NOT_CONNECTED: "Google Drive is not connected for this patient.",
    AUDIT_AUTH_FAILED: (
        "Google refused the stored credentials (expired or revoked). Reconnect Google Drive."
    ),
    AUDIT_PERMISSION_DENIED: "Google Drive refused access to the patient's folder.",
    AUDIT_FOLDER_NOT_FOUND: "The patient's Drive folder was not found.",
    AUDIT_NETWORK_UNAVAILABLE: "Google could not be reached (network). Try again later.",
    AUDIT_DRIVE_ERROR: "The Drive listing failed.",
}


def _audit_error(code: str, pid: str) -> dict:
    return {
        "error": code,
        "message": _AUDIT_ERROR_TEXT.get(code, _AUDIT_ERROR_TEXT[AUDIT_DRIVE_ERROR]),
        "patient_id": pid,
        "folders_scanned": None,
    }


def _http_status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _audit_drive_error_code(exc: BaseException) -> str:
    """Classify a failed Drive listing into an audit error code (#1153).

    Order: network (``network_errors``, the one classifier), then a dead
    credential (a RefreshError anywhere in the chain, e.g. ``invalid_grant``;
    the structural hard-auth markers of ``server._hard_auth_reason``; HTTP
    401), then HTTP 403 as a permission refusal (``insufficientFilePermissions``
    included: a per-file ownership problem, never a credential failure, #445),
    HTTP 404, else a generic ``drive_error``.
    """
    from oncofiles.network_errors import is_network_unavailable
    from oncofiles.server import _hard_auth_reason

    if is_network_unavailable(exc):
        return AUDIT_NETWORK_UNAVAILABLE
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(seen) < 6:
        seen.add(id(cur))
        if any(cls.__name__ == "RefreshError" for cls in type(cur).__mro__):
            return AUDIT_AUTH_FAILED
        cur = cur.__cause__ or cur.__context__
    if _hard_auth_reason(exc) is not None:
        return AUDIT_AUTH_FAILED
    status = _http_status(exc)
    if status == 401:
        return AUDIT_AUTH_FAILED
    if status == 403:
        return AUDIT_PERMISSION_DENIED
    if status == 404:
        return AUDIT_FOLDER_NOT_FOUND
    return AUDIT_DRIVE_ERROR


def _no_client_code(pid: str) -> str:
    """Error code when no Drive client could be built for ``pid`` (#1153)."""
    from oncofiles.server import patient_client_unavailable_reason

    reason = patient_client_unavailable_reason(pid)
    return {
        "network_unavailable": AUDIT_NETWORK_UNAVAILABLE,
        "refresh_failed": AUDIT_AUTH_FAILED,
    }.get(reason or "", AUDIT_DRIVE_NOT_CONNECTED)


class _RepairListingError(Exception):
    """A listing inside repair_gdrive_folder_hygiene failed (#1223): stop all
    further writes. Carries only the code and the exception class name."""

    def __init__(self, code: str, exc_type: str, folder_id: str) -> None:
        super().__init__(code)
        self.code = code
        self.exc_type = exc_type
        self.folder_id = folder_id


def _write_error(op: str, exc: BaseException, **ids: str) -> dict:
    """A failed Drive write in the repair report: code + class, never the
    exception message (it may carry a name, an id or a token fragment)."""
    return {
        "op": op,
        **ids,
        "error": _audit_drive_error_code(exc),
        "error_type": type(exc).__name__,
    }


async def audit_gdrive_folder_hygiene(
    ctx: Context,
    patient_slug: str | None = None,
) -> str:
    """Read-only audit of GDrive folder structure hygiene (#457).

    Walks the patient's GDrive sync root and reports three classes of issue
    WITHOUT making any changes. Use the output to decide targeted cleanups
    (via reconcile_gdrive with dry_run=False or manual intervention).

    Checks:
      1. Nested year-month folders — a folder named YYYY-MM whose direct
         parent is ALSO a YYYY-MM folder (e.g., ``2026-02/2026-02/...``).
         Always a bug: some sync path or user action put the child in the
         wrong parent.
      2. Duplicate siblings — two or more folders with the same name under
         the same parent (case-insensitive). Race-condition survivors from
         find_or_create_folder's 2s dedup window.
      3. Year-month outside category parent — a YYYY-MM folder whose parent
         is NOT one of the managed category folders (labs, imaging, genetics,
         etc.). Typically user-created at the wrong level.

    Args:
        patient_slug: Optional — explicit patient slug. Required in stateless
            HTTP (#429) to pick a non-default patient.
    """
    import re

    from oncofiles.gdrive_folders import ALL_FOLDERS

    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    token = await db.get_oauth_token(patient_id=pid)
    if not token or not token.gdrive_folder_id:
        return json.dumps(
            {
                # no Drive folder for this patient: call gdrive_set_folder first
                "error": "no_sync_folder",
                "patient_id": pid,
            }
        )
    root_folder_id = token.gdrive_folder_id

    # The Drive client of THIS patient (never the request's patient when an
    # admin names another one, #839), and an explicit code when it cannot be
    # built, so a dead connection never reads as an empty clean folder (#1153).
    from oncofiles.tools.gdrive import _gdrive_for_patient

    gdrive = await _gdrive_for_patient(ctx, pid)
    if gdrive is None:
        code = _no_client_code(pid)
        logger.warning("audit_gdrive_folder_hygiene: %s", code)
        return json.dumps(_audit_error(code, pid))

    ym_re = re.compile(r"^\d{4}-\d{2}$")
    # Recognise managed category folders (both legacy EN-only and bilingual).
    category_names = {f for f in ALL_FOLDERS}
    from oncofiles.gdrive_folders import bilingual_name as _bil

    category_names |= {_bil(f) for f in ALL_FOLDERS}

    # Walk the tree ourselves to collect folder metadata without relying on
    # list_folder (files-only) or list_folder_with_structure (flat map). We
    # need the parent linkage to evaluate the three checks.
    folders: dict[str, dict] = {}
    _queue: list[str] = [root_folder_id]
    visited: set[str] = set()
    page_field = "nextPageToken, files(id, name, mimeType, parents)"

    def _extract(parent_id: str) -> None:
        page_token = None
        while True:
            # A failure propagates: the walk stops and the tool answers with an
            # error code instead of a partial (or empty) "clean" scan (#1153).
            resp = (
                gdrive._service.files()
                .list(
                    q=(
                        f"'{parent_id}' in parents "
                        f"and mimeType = 'application/vnd.google-apps.folder' "
                        f"and trashed = false"
                    ),
                    fields=page_field,
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute()
            )
            for f in resp.get("files", []):
                fid = f["id"]
                folders[fid] = {
                    "id": fid,
                    "name": f.get("name", ""),
                    "parents": f.get("parents", []),
                }
                if fid not in visited:
                    visited.add(fid)
                    _queue.append(fid)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

    # BFS walk
    visited.add(root_folder_id)
    while _queue:
        current = _queue.pop(0)
        try:
            await asyncio.to_thread(_extract, current)
        except Exception as exc:  # noqa: BLE001 - classified into a code below
            code = _audit_drive_error_code(exc)
            # Code + exception class only: never the message (it may carry a
            # folder name, an id or a token fragment).
            logger.warning(
                "audit_gdrive_folder_hygiene: listing failed: %s (%s)",
                code,
                type(exc).__name__,
            )
            err = _audit_error(code, pid)
            err["root_folder_id"] = root_folder_id
            err["failed_at_root"] = current == root_folder_id
            err["folders_listed_before_error"] = len(folders)
            return json.dumps(err)

    # Check 1 — nested YYYY-MM folders
    nested_ym: list[dict] = []
    for fid, info in folders.items():
        if not ym_re.match(info["name"]):
            continue
        parents = info.get("parents", [])
        for pid_ in parents:
            parent = folders.get(pid_)
            if parent and ym_re.match(parent["name"]):
                nested_ym.append(
                    {
                        "folder_id": fid,
                        "name": info["name"],
                        "parent_id": pid_,
                        "parent_name": parent["name"],
                    }
                )

    # Check 2 — duplicate siblings under the same parent (case-insensitive)
    siblings: dict[tuple[str, str], list[str]] = {}
    for fid, info in folders.items():
        for pid_ in info.get("parents", []):
            key = (pid_, info["name"].lower())
            siblings.setdefault(key, []).append(fid)
    duplicate_siblings: list[dict] = []
    for (parent_id, lower_name), ids in siblings.items():
        if len(ids) >= 2:
            parent = folders.get(parent_id) or {"name": "?"}
            duplicate_siblings.append(
                {
                    "parent_id": parent_id,
                    "parent_name": parent.get("name", ""),
                    "duplicate_name": lower_name,
                    "folder_ids": ids,
                    "count": len(ids),
                }
            )

    # Check 3 — YYYY-MM outside any managed category parent
    ym_orphans: list[dict] = []
    for fid, info in folders.items():
        if not ym_re.match(info["name"]):
            continue
        parents = info.get("parents", [])
        for pid_ in parents:
            parent = folders.get(pid_)
            if parent is None:
                continue  # parent is the root — fine
            if parent["name"] not in category_names:
                ym_orphans.append(
                    {
                        "folder_id": fid,
                        "name": info["name"],
                        "parent_id": pid_,
                        "parent_name": parent["name"],
                    }
                )

    return json.dumps(
        {
            "patient_id": pid,
            "root_folder_id": root_folder_id,
            "folders_scanned": len(folders),
            "nested_year_month": nested_ym,
            "duplicate_siblings": duplicate_siblings,
            "ym_outside_category": ym_orphans,
        },
        default=str,
    )


async def repair_gdrive_folder_hygiene(
    ctx: Context,
    patient_slug: str | None = None,
    dry_run: bool = True,
    fix_nested: bool = True,
    fix_duplicates: bool = False,
    fix_orphans: bool = False,
) -> str:
    """Repair GDrive folder hygiene problems surfaced by audit_gdrive_folder_hygiene (#457).

    Three independent classes of fix — each behind its own toggle so you can
    start narrow. dry_run=True by default: returns the plan without touching
    Drive. Always run with dry_run=True first and review the plan before
    flipping to dry_run=False.

    Fix classes:
      - fix_nested (default ON): for every YYYY-MM folder whose parent is
        also YYYY-MM (e.g., ``.../labs/2026-02/2026-02/``), move ALL of the
        inner folder's children (files + subfolders) up into the outer
        YYYY-MM parent, then trash the now-empty inner YYYY-MM.
      - fix_duplicates (default OFF — more dangerous): for every case where
        2+ folders share the same name under the same parent, keep the
        LARGEST (most direct children) folder, move the children of every
        smaller sibling into it, then trash each emptied sibling (a sibling
        is trashed only when all of its children moved). Largest wins
        because it means the fewest moves, and moves are the step that can
        fail (#445 permissions). This differs on purpose from
        ``gdrive_folders.find_or_create_folder``, which keeps the OLDEST
        duplicate and moves nothing: it only has to pick one stable folder
        to write into. Off by default — review the audit output (the dry
        run names the ``keeper``) and decide per-case if this is safe for
        you.
      - fix_orphans (default OFF): for every YYYY-MM whose parent is NOT a
        managed category folder, move it under the ``other`` category.

    All file moves are atomic GDrive operations (files.update add/remove
    parents). Trash is soft-delete (30-day recovery per the deletion policy).
    Nothing is hard-deleted.

    Args:
        patient_slug: Optional — explicit patient slug (#429).
        dry_run: If True (default), plan-only; no GDrive writes.
        fix_nested: Fix nested YYYY-MM/YYYY-MM folders (default True).
        fix_duplicates: Fix duplicate sibling folders (default False).
        fix_orphans: Fix YYYY-MM outside a managed category (default False).

    Returns JSON with plan (dry_run=True) or results (dry_run=False).
    """
    # #852: legacy trigger, admin-only in every ONBOARDING_MODE until #853.
    from oncofiles.onboarding_gate import mcp_legacy_refusal

    if (refused := mcp_legacy_refusal("repair_gdrive_folder_hygiene")) is not None:
        return refused
    import re

    from oncofiles.gdrive_folders import ALL_FOLDERS, bilingual_name

    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    token = await db.get_oauth_token(patient_id=pid)
    if not token or not token.gdrive_folder_id:
        return json.dumps(
            {
                # no Drive folder for this patient: call gdrive_set_folder first
                "error": "no_sync_folder",
                "patient_id": pid,
            }
        )
    root_folder_id = token.gdrive_folder_id

    # The Drive client of THIS patient (never the request's patient or the
    # lifespan client when an admin names another one, #839/#1223), and an
    # explicit code when it cannot be built.
    from oncofiles.tools.gdrive import _gdrive_for_patient

    gdrive = await _gdrive_for_patient(ctx, pid)
    if gdrive is None:
        code = _no_client_code(pid)
        logger.warning("repair_gdrive_folder_hygiene: %s", code)
        err = _audit_error(code, pid)
        err["dry_run"] = dry_run
        err["writes_performed"] = 0
        return json.dumps(err)

    ym_re = re.compile(r"^\d{4}-\d{2}$")
    category_names = {f for f in ALL_FOLDERS} | {bilingual_name(f) for f in ALL_FOLDERS}

    folders: dict[str, dict] = {}
    _queue: list[str] = [root_folder_id]
    visited: set[str] = set()
    page_field = "nextPageToken, files(id, name, mimeType, parents)"

    def _extract(parent_id: str) -> None:
        page_token = None
        while True:
            # A failure propagates: a failed listing must never look like
            # "nothing to repair", and nothing is written after it (#1223).
            resp = (
                gdrive._service.files()
                .list(
                    q=(
                        f"'{parent_id}' in parents "
                        f"and mimeType = 'application/vnd.google-apps.folder' "
                        f"and trashed = false"
                    ),
                    fields=page_field,
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute()
            )
            for f in resp.get("files", []):
                fid = f["id"]
                folders[fid] = {
                    "id": fid,
                    "name": f.get("name", ""),
                    "parents": f.get("parents", []),
                }
                if fid not in visited:
                    visited.add(fid)
                    _queue.append(fid)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break

    def _log_listing_failure(stage: str, code: str, exc: BaseException) -> None:
        # Code + exception class only, never the message (it may carry a
        # folder name, an id or a token fragment).
        logger.warning(
            "repair_gdrive_folder_hygiene: %s failed: %s (%s)",
            stage,
            code,
            type(exc).__name__,
        )

    # Walk the whole tree BEFORE any write: a failure here aborts with no write.
    visited.add(root_folder_id)
    while _queue:
        current = _queue.pop(0)
        try:
            await asyncio.to_thread(_extract, current)
        except Exception as exc:  # noqa: BLE001 - classified into a code
            code = _audit_drive_error_code(exc)
            _log_listing_failure("folder walk", code, exc)
            err = _audit_error(code, pid)
            err.update(
                {
                    "root_folder_id": root_folder_id,
                    "dry_run": dry_run,
                    "failed_at_root": current == root_folder_id,
                    "folders_listed_before_error": len(folders),
                    "error_type": type(exc).__name__,
                    "writes_performed": 0,
                }
            )
            return json.dumps(err)

    def _list_children_all(parent_id: str) -> list[dict]:
        """List ALL children of a folder (files + folders) with pagination.

        Raises on failure: a partial child list must never drive a move or a
        trash (#1223)."""
        out: list[dict] = []
        page_token = None
        while True:
            resp = (
                gdrive._service.files()
                .list(
                    q=f"'{parent_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id, name, mimeType)",
                    pageSize=200,
                    pageToken=page_token,
                )
                .execute()
            )
            out.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return out

    async def _children(parent_id: str) -> list[dict]:
        try:
            return await asyncio.to_thread(_list_children_all, parent_id)
        except Exception as exc:  # noqa: BLE001 - classified into a code
            code = _audit_drive_error_code(exc)
            _log_listing_failure("children listing", code, exc)
            raise _RepairListingError(code, type(exc).__name__, parent_id) from None

    writes = {"moved": 0, "trashed": 0}

    async def _move(file_id: str, target: str) -> None:
        await asyncio.to_thread(gdrive.move_file, file_id, target)
        writes["moved"] += 1

    report: dict = {
        "patient_id": pid,
        "root_folder_id": root_folder_id,
        "dry_run": dry_run,
        "folders_scanned": len(folders),
        "nested_fixed": [],
        "duplicates_fixed": [],
        "orphans_fixed": [],
        "errors": [],
    }

    try:
        if fix_nested:
            for fid, info in folders.items():
                if not ym_re.match(info["name"]):
                    continue
                parents = info.get("parents", [])
                for outer_parent_id in parents:
                    outer = folders.get(outer_parent_id)
                    if not (outer and ym_re.match(outer["name"])):
                        continue

                    kids = await _children(fid)
                    entry: dict = {
                        "inner_folder_id": fid,
                        "inner_folder_name": info["name"],
                        "outer_parent_id": outer_parent_id,
                        "outer_parent_name": outer["name"],
                        "children_to_move": len(kids),
                        "moved": 0,
                        "trashed_inner": False,
                    }

                    if dry_run:
                        entry["children_preview"] = [
                            {"id": c["id"], "name": c.get("name", "")} for c in kids[:5]
                        ]
                        report["nested_fixed"].append(entry)
                        continue

                    # Execute: move children to outer parent, then trash inner
                    move_failed = False
                    for child in kids:
                        try:
                            await _move(child["id"], outer_parent_id)
                            entry["moved"] += 1
                        except Exception as exc:  # noqa: BLE001 - reported by code
                            report["errors"].append(
                                _write_error(
                                    "move_file",
                                    exc,
                                    file_id=child["id"],
                                    file_name=child.get("name", ""),
                                    target_parent=outer_parent_id,
                                )
                            )
                            move_failed = True

                    if not move_failed:
                        try:
                            await asyncio.to_thread(gdrive.trash_file, fid)
                            writes["trashed"] += 1
                            entry["trashed_inner"] = True
                        except Exception as exc:  # noqa: BLE001 - reported by code
                            report["errors"].append(_write_error("trash_file", exc, file_id=fid))

                    report["nested_fixed"].append(entry)

        if fix_duplicates:
            siblings: dict[tuple[str, str], list[str]] = {}
            for fid, info in folders.items():
                for p_id in info.get("parents", []):
                    key = (p_id, info["name"].lower())
                    siblings.setdefault(key, []).append(fid)

            for (parent_id, lower_name), ids in siblings.items():
                if len(ids) < 2:
                    continue
                # Rank by child-count (ascending) — we merge smaller into the
                # largest. Every duplicate of the group is listed before any write.
                counts: list[tuple[str, list[dict]]] = [
                    (dup_id, await _children(dup_id)) for dup_id in ids
                ]
                counts.sort(key=lambda t: len(t[1]))  # smallest first
                winners = counts[-1][0]  # largest becomes the keeper
                entry = {
                    "parent_id": parent_id,
                    "duplicate_name": lower_name,
                    "keeper": winners,
                    "merged_from": [],
                    "errors": [],
                }

                for loser_id, loser_children in counts[:-1]:
                    if dry_run:
                        entry["merged_from"].append(
                            {
                                "folder_id": loser_id,
                                "children_count": len(loser_children),
                            }
                        )
                        continue
                    merge_ok = True
                    moved = 0
                    for child in loser_children:
                        try:
                            await _move(child["id"], winners)
                            moved += 1
                        except Exception as exc:  # noqa: BLE001 - reported by code
                            entry["errors"].append(
                                _write_error("move_file", exc, file_id=child["id"])
                            )
                            merge_ok = False
                    if merge_ok:
                        try:
                            await asyncio.to_thread(gdrive.trash_file, loser_id)
                            writes["trashed"] += 1
                            entry["merged_from"].append(
                                {"folder_id": loser_id, "moved": moved, "trashed": True}
                            )
                        except Exception as exc:  # noqa: BLE001 - reported by code
                            entry["errors"].append(
                                _write_error("trash_file", exc, file_id=loser_id)
                            )
                report["duplicates_fixed"].append(entry)

        if fix_orphans:
            other_folder_id: str | None = None
            for fid, info in folders.items():
                if info["name"] in {
                    "other",
                    bilingual_name("other"),
                } and root_folder_id in info.get("parents", []):
                    other_folder_id = fid
                    break

            for fid, info in folders.items():
                if not ym_re.match(info["name"]):
                    continue
                parents = info.get("parents", [])
                for p_id in parents:
                    parent = folders.get(p_id)
                    if parent is None:
                        continue
                    if parent["name"] in category_names:
                        continue
                    entry = {
                        "folder_id": fid,
                        "folder_name": info["name"],
                        "current_parent_id": p_id,
                        "current_parent_name": parent["name"],
                        "moved_to_other": False,
                    }
                    if not other_folder_id:
                        entry["error"] = "no_other_folder"  # no 'other' category folder under root
                        report["orphans_fixed"].append(entry)
                        continue
                    if dry_run:
                        entry["planned_target_parent"] = other_folder_id
                    else:
                        try:
                            await _move(fid, other_folder_id)
                            entry["moved_to_other"] = True
                        except Exception as exc:  # noqa: BLE001 - reported by code
                            entry["error"] = _audit_drive_error_code(exc)
                            entry["error_type"] = type(exc).__name__
                    report["orphans_fixed"].append(entry)
    except _RepairListingError as abort:
        # Stop: no write after a failed listing. Report what was already done.
        report["error"] = abort.code
        report["message"] = _AUDIT_ERROR_TEXT.get(abort.code, _AUDIT_ERROR_TEXT[AUDIT_DRIVE_ERROR])
        report["error_type"] = abort.exc_type
        report["aborted"] = True
        report["failed_listing_folder_id"] = abort.folder_id

    report["writes_performed"] = writes["moved"] + writes["trashed"]
    report["files_moved"] = writes["moved"]
    report["folders_trashed"] = writes["trashed"]
    return json.dumps(report, default=str)


async def consolidate_external_gdrive_files(
    ctx: Context,
    patient_slug: str | None = None,
    dry_run: bool = True,
    batch_size: int = 20,
) -> str:
    """Opt-in: move GDrive files flagged as gdrive_parent_outside_root back
    into the patient's sync root.

    Context (#477): when a 3rd-party service (PacientAdvokat, insurance
    portal, hospital export) registers a gdrive_id with us that points to a
    file in their own Drive folder, sync flags it as external_location. The
    file still works (gdrive_url is valid), but it's invisible to normal
    folder-structure queries and generates noise in reconciliation reports.

    This tool tries to ``move_file`` each flagged file into the patient's
    configured sync root. Moving requires WRITE access — if the caregiver's
    OAuth token only has READ access (3rd-party-owned files, see #445), the
    move returns 403 and we report it rather than crashing. The user can
    then arrange ownership transfer or replicate the file manually.

    Chunked: processes up to ``batch_size`` files per call (default 20) and
    returns ``remaining`` so the caller can loop. Same pattern as
    ``backfill_orphan_prompt_logs`` — avoids long-running transactions that
    can corrupt the Turso embedded replica (lesson from #476).

    Args:
        patient_slug: Optional — explicit patient slug (required in
            stateless HTTP to target a non-default patient).
        dry_run: If True (default), list the files that would be moved
            without calling the Drive API. Flip to False to actually move.
        batch_size: Max files to process per call. Clamped to [1, 100].
            Default 20.

    Returns:
        JSON with:
            - patient_id
            - dry_run (echo)
            - batch_size (effective)
            - moved: [{id, filename, gdrive_id, new_parent}]
            - skipped_permissions: [{id, filename, gdrive_id, error}]
            - failed: [{id, filename, gdrive_id, error}]
            - remaining: files still flagged after this batch (poll until 0)
    """
    # #852: legacy trigger, admin-only in every ONBOARDING_MODE until #853.
    from oncofiles.onboarding_gate import mcp_legacy_refusal

    if (refused := mcp_legacy_refusal("consolidate_external_gdrive_files")) is not None:
        return refused
    from oncofiles.server import _create_patient_clients

    db = _get_db(ctx)
    pid = await _resolve_patient_id(patient_slug, ctx)

    # Use _create_patient_clients so we get the RESOLVED patient's GDrive
    # client even when the caller's bearer resolves to a different patient
    # via the middleware ContextVar.
    clients = await _create_patient_clients(db, pid)
    if not clients:
        return json.dumps(
            {
                # the caregiver connects Google Drive in the dashboard first
                "error": "drive_not_connected",
                "patient_id": pid,
            }
        )
    gdrive, _gmail, _cal, root_folder_id = clients
    if gdrive is None or not root_folder_id:
        return json.dumps(
            {
                "error": "no_sync_folder",
                "patient_id": pid,
            }
        )

    effective_batch = max(1, min(batch_size, 100))

    async with db.db.execute(
        "SELECT id, filename, gdrive_id FROM documents "
        "WHERE patient_id = ? AND deleted_at IS NULL "
        "AND gdrive_parent_outside_root = 1 "
        "AND gdrive_id IS NOT NULL "
        "ORDER BY id ASC LIMIT ?",
        (pid, effective_batch),
    ) as cursor:
        rows = await cursor.fetchall()

    moved: list[dict] = []
    skipped_permissions: list[dict] = []
    failed: list[dict] = []

    for raw in rows:
        row = dict(raw) if not isinstance(raw, dict) else raw
        doc_id = row["id"]
        filename = row["filename"]
        gdrive_id = row["gdrive_id"]
        entry = {"id": doc_id, "filename": filename, "gdrive_id": gdrive_id}
        if dry_run:
            entry["planned_target_parent"] = root_folder_id
            moved.append(entry)
            continue
        try:
            await asyncio.to_thread(gdrive.move_file, gdrive_id, root_folder_id)
        except Exception as exc:
            msg = str(exc)[:300]
            # HttpError bodies from googleapiclient include the reason text —
            # match on the known markers so the caller can see "permission vs
            # something-else" without parsing error codes.
            if "insufficientFilePermissions" in msg or "forbidden" in msg.lower():
                # #1415: a code and the class, never the exception text
                entry["error"] = AUDIT_PERMISSION_DENIED
                entry["error_type"] = type(exc).__name__
                skipped_permissions.append(entry)
                logger.info(
                    "consolidate_external: doc %d (gdrive_id=%s) — 403, caregiver "
                    "can't move 3rd-party-owned file",
                    doc_id,
                    gdrive_id,
                )
            else:
                entry["error"] = _audit_drive_error_code(exc)
                entry["error_type"] = type(exc).__name__
                failed.append(entry)
                logger.warning(
                    "consolidate_external: doc %d (gdrive_id=%s) move failed: %s",
                    doc_id,
                    gdrive_id,
                    type(exc).__name__,
                )
            continue
        try:
            await db.set_gdrive_parent_outside_root(doc_id, False)
        except Exception as exc:
            # File physically moved but flag-clear failed. Next sync will
            # self-heal (the file is now in root → flag cleared by loop).
            logger.warning(
                "consolidate_external: move ok for doc %d but flag-clear failed: %s",
                doc_id,
                exc,
            )
        entry["new_parent"] = root_folder_id
        moved.append(entry)

    # Count remaining after this batch (for caller's loop)
    async with db.db.execute(
        "SELECT COUNT(*) AS c FROM documents "
        "WHERE patient_id = ? AND deleted_at IS NULL "
        "AND gdrive_parent_outside_root = 1",
        (pid,),
    ) as cursor:
        cnt_row = await cursor.fetchone()
    cnt_dict = dict(cnt_row) if cnt_row and not isinstance(cnt_row, dict) else (cnt_row or {})
    remaining = int(cnt_dict.get("c") or 0)
    # Subtract the batch we just processed successfully when dry_run (dry-run
    # doesn't touch the flag, so remaining is unchanged — that's correct).
    if not dry_run:
        # Post-move remaining already reflects cleared flags.
        pass

    return json.dumps(
        {
            "patient_id": pid,
            "dry_run": dry_run,
            "batch_size": effective_batch,
            "moved": moved,
            "skipped_permissions": skipped_permissions,
            "failed": failed,
            "remaining": remaining,
            "note": (
                "Files in skipped_permissions are owned by a 3rd party (see #445). "
                "Caregiver must either arrange ownership transfer in Google Drive "
                "or re-upload them into the sync root."
            )
            if skipped_permissions
            else None,
        },
        default=str,
    )


def register(mcp):
    mcp.tool()(reconcile_gdrive)
    mcp.tool()(validate_categories)
    mcp.tool()(qa_analysis)
    mcp.tool()(system_health)
    mcp.tool()(get_document_status_matrix)
    mcp.tool()(get_pipeline_status)
    mcp.tool()(audit_document_pipeline)
    mcp.tool()(list_tool_definitions)
    mcp.tool()(audit_gdrive_folder_hygiene)
    mcp.tool()(repair_gdrive_folder_hygiene)
    mcp.tool()(consolidate_external_gdrive_files)
