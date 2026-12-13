"""Artifact registry tools (#1408, epic #1386 stage 1).

A builder's own tool made with AI (a Claude artifact that reads Oncofiles
live, a small app, a Claude Code script) is recorded per patient: title, an
https link, the verified MCP client that registered it, the stable fact ids it
shows, and append-only versions with an optional source text sealed at rest
(rules in ``oncofiles.artifacts``, tables of migration 133).

* **Off by default.** ``ARTIFACT_REGISTRY_ENABLED`` (runtime env, exact
  ``true``): while off these tools are hidden from ``tools/list`` and every
  call answers ``{"error": "feature_disabled"}``.
* **Patient scope.** Every tool resolves the patient through
  ``_resolve_patient_id`` (caregiver ACL, #497); an admin must pass
  ``patient_slug``. An artifact of another patient is ``not_found``.
* **The artifact id is attribution, never access control.** ``artifact_id``
  only names a registry row; what a caller may read or write always comes
  from its own token or OAuth grant. Sending another patient's artifact id
  gets ``not_found``, never that patient's data.
* **No deletion** (#734): ``artifact_archive`` sets the status; versions are
  append-only. Read-only viewers (#1173) get none of these tools.
* **Privacy.** The source is AES-GCM sealed, never logged, and the audit
  trail keeps no free-text argument (allowlist redaction, #758).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from typing import Any

from fastmcp import Context

from oncofiles import artifacts as rules
from oncofiles.artifacts import ArtifactError, SourceKeyMissingError
from oncofiles.tools._helpers import _get_db, _is_admin_caller, _resolve_patient_id

logger = logging.getLogger(__name__)

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
        "openWorldHint": False}  # fmt: skip
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}

ARTIFACT_READ_TOOLS = frozenset({"artifact_list", "artifact_get"})
ARTIFACT_WRITE_TOOLS = frozenset({"artifact_register", "artifact_add_version", "artifact_archive"})
ARTIFACT_TOOLS = ARTIFACT_READ_TOOLS | ARTIFACT_WRITE_TOOLS


def _out(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _err(exc: ArtifactError) -> str:
    return _out(exc.to_dict())


def _disabled() -> str:
    return _out({"error": "feature_disabled"})


def _not_found() -> str:
    return _out({"error": "not_found"})


async def _patient(ctx: Context, patient_slug: str | None) -> str:
    if _is_admin_caller() and not patient_slug:
        raise ValueError(
            "Admin callers must pass patient_slug=<slug>: artifacts are per patient and "
            "have no implicit admin scope."
        )
    return await _resolve_patient_id(patient_slug, ctx)


def _who() -> str:
    from oncofiles.tools.fact_review import _agent_user

    return _agent_user()


async def _find(db, pid: str, artifact_id: Any) -> dict | None:
    ref = rules.artifact_uuid(artifact_id)
    if ref is None:
        return None
    return await db.artifact_by_uuid(patient_id=pid, artifact_uuid=ref)


async def _check_facts(db, pid: str, ids: list[str] | None) -> None:
    if not ids:
        return
    known = await db.artifact_known_fact_ids(patient_id=pid, fact_ids=ids)
    unknown = [f for f in ids if f not in known]
    if unknown:
        raise ArtifactError("unknown_fact_ids", "fact_ids", f"{len(unknown)} not this patient's")


def _sealed(source: str | None, pid: str) -> dict:
    try:
        return rules.sealed_source(source, pid)
    except SourceKeyMissingError as exc:
        raise ArtifactError("source_key_missing", "source") from exc


# ── reads ──────────────────────────────────────────────────────────────────


async def artifact_list(
    ctx: Context,
    patient_slug: str | None = None,
    include_archived: bool = False,
) -> str:
    """List the patient's registered artifacts (tools built with AI over this
    patient's records: a Claude artifact, an app, a script), newest change
    first. Never includes the source text.

    Args:
        patient_slug: The patient (required for an admin caller).
        include_archived: Also list archived artifacts.
    """
    if not rules.enabled():
        return _disabled()
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    rows = await db.artifacts_list(
        patient_id=pid, include_archived=bool(include_archived), limit=rules.LIST_MAX
    )
    items = [rules.artifact_view(r, last_version_at=r.get("last_version_at")) for r in rows]
    return _out({"artifacts": items, "count": len(items)})


async def artifact_get(
    ctx: Context,
    artifact_id: str,
    patient_slug: str | None = None,
    include_source: bool = False,
) -> str:
    """One registered artifact with its versions.

    ``artifact_id`` is attribution only: it names a registry row, it never
    grants access. An id of another patient is ``not_found``.

    Args:
        artifact_id: The artifact's id (a uuid, as ``artifact_register`` returned it).
        patient_slug: The patient (required for an admin caller).
        include_source: Also return each version's decrypted source text.
    """
    if not rules.enabled():
        return _disabled()
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    row = await _find(db, pid, artifact_id)
    if row is None:
        return _not_found()
    versions = await db.artifact_versions(patient_id=pid, artifact_id=row["id"])
    views = [rules.version_view(v, pid, with_source=bool(include_source)) for v in versions]
    last = versions[-1]["created_at"] if versions else None
    return _out({"artifact": rules.artifact_view(row, last_version_at=last), "versions": views})


# ── writes ─────────────────────────────────────────────────────────────────


async def artifact_register(
    ctx: Context,
    title: str,
    url: str | None = None,
    fact_ids: list[str] | None = None,
    source: str | None = None,
    note: str | None = None,
    patient_slug: str | None = None,
) -> str:
    """Register an artifact you built over this patient's records (a Claude
    artifact, a small app, a script) as version 1.

    The returned ``artifact_id`` is for attribution only: an artifact may send
    it along so the patient can see which tool did what, but it never grants
    access; access always comes from the caller's own sign-in.

    Args:
        title: A short title (at most 120 characters).
        url: An https link to the artifact (e.g. its claude.ai link).
        fact_ids: Stable fact ids (``fact_id`` / ``fhir_id`` in fact_series,
            document_detail, dashboard_feed) the artifact shows; each must be
            one of this patient's facts.
        source: Optional source text of this version (at most 256 KB), stored
            encrypted.
        note: Optional short note about this version.
        patient_slug: The patient (required for an admin caller).
    """
    if not rules.enabled():
        return _disabled()
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    try:
        clean_title = rules.title(title)
        clean_url = rules.url(url)
        ids = rules.fact_ids(fact_ids)
        text = rules.source(source)
        clean_note = rules.note(note)
        await _check_facts(db, pid, ids)
        if await db.artifact_count(patient_id=pid) >= rules.MAX_ARTIFACTS_PER_PATIENT:
            raise ArtifactError(
                "too_many", "artifacts", f"at most {rules.MAX_ARTIFACTS_PER_PATIENT}"
            )
        version_row = _sealed(text, pid)
    except ArtifactError as exc:
        return _err(exc)
    public_id = str(uuid.uuid4())
    try:
        await db.artifact_insert(
            patient_id=pid, artifact_uuid=public_id, title=clean_title, url=clean_url,
            client_kind=rules.client_kind(), created_by_hash=_who(), fact_ids=ids,
            version_row=version_row, note=clean_note,
        )  # fmt: skip
    except (sqlite3.IntegrityError, ValueError) as exc:
        logger.warning("artifact_register: refused (%s)", type(exc).__name__)
        return _out({"error": "store_failed"})
    row = await db.artifact_by_uuid(patient_id=pid, artifact_uuid=public_id)
    return _out({"status": "registered", "artifact": rules.artifact_view(row)})


async def artifact_add_version(
    ctx: Context,
    artifact_id: str,
    expected_version: int,
    source: str | None = None,
    note: str | None = None,
    fact_ids: list[str] | None = None,
    url: str | None = None,
    title: str | None = None,
    patient_slug: str | None = None,
) -> str:
    """Record a new version of a registered (active) artifact.

    Versions are append-only. ``expected_version`` must be the artifact's
    current ``version``; otherwise ``{"error": "conflict", "current_version": n}``
    and nothing is written. ``fact_ids``, ``url`` and ``title``, when given,
    replace the artifact's current ones.

    Args:
        artifact_id: The artifact's id (attribution only, never access control).
        expected_version: The artifact's current version.
        source: Optional source text of this version (at most 256 KB), stored encrypted.
        note: Optional short note about this version.
        fact_ids: Stable fact ids the artifact now shows (this patient's only).
        url: A new https link.
        title: A new title.
        patient_slug: The patient (required for an admin caller).
    """
    if not rules.enabled():
        return _disabled()
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    row = await _find(db, pid, artifact_id)
    if row is None:
        return _not_found()
    if row["status"] != "active":
        return _out({"error": "archived"})
    if isinstance(expected_version, bool) or not isinstance(expected_version, int):
        return _err(ArtifactError("invalid_value", "expected_version", "integer"))
    if expected_version != row["version"]:
        return _out({"error": "conflict", "current_version": row["version"]})
    try:
        text = rules.source(source)
        clean_note = rules.note(note)
        ids = rules.fact_ids(fact_ids)
        clean_url = rules.url(url)
        clean_title = rules.title(title) if title is not None else None
        await _check_facts(db, pid, ids)
        if row["version"] >= rules.MAX_VERSIONS_PER_ARTIFACT:
            raise ArtifactError(
                "too_many", "versions", f"at most {rules.MAX_VERSIONS_PER_ARTIFACT}"
            )
        version_row = _sealed(text, pid)
    except ArtifactError as exc:
        return _err(exc)
    try:
        new_version = await db.artifact_add_version_row(
            patient_id=pid, artifact_id=row["id"], expected_version=expected_version,
            version_row=version_row, note=clean_note, created_by_hash=_who(),
            fact_ids=ids, url=clean_url, title=clean_title,
        )  # fmt: skip
    except (sqlite3.IntegrityError, ValueError) as exc:
        logger.warning("artifact_add_version: refused (%s)", type(exc).__name__)
        return _out({"error": "store_failed"})
    fresh = await db.artifact_by_uuid(patient_id=pid, artifact_uuid=row["artifact_uuid"])
    if new_version is None:
        if fresh is not None and fresh["status"] != "active":
            return _out({"error": "archived"})
        return _out({"error": "conflict", "current_version": (fresh or row)["version"]})
    return _out(
        {"status": "version_added", "version": new_version, "artifact": rules.artifact_view(fresh)}
    )


async def artifact_archive(
    ctx: Context,
    artifact_id: str,
    patient_slug: str | None = None,
) -> str:
    """Archive a registered artifact (soft delete: it stays listed with
    ``include_archived`` and nothing is removed). Idempotent.

    Args:
        artifact_id: The artifact's id (attribution only, never access control).
        patient_slug: The patient (required for an admin caller).
    """
    if not rules.enabled():
        return _disabled()
    db = _get_db(ctx)
    pid = await _patient(ctx, patient_slug)
    row = await _find(db, pid, artifact_id)
    if row is None:
        return _not_found()
    changed = await db.artifact_set_archived(
        patient_id=pid, artifact_id=row["id"], archived_by_hash=_who()
    )
    fresh = await db.artifact_by_uuid(patient_id=pid, artifact_uuid=row["artifact_uuid"])
    return _out(
        {"status": "archived" if changed else "already_archived",
         "artifact": rules.artifact_view(fresh)}
    )  # fmt: skip


def register(mcp):
    for fn in (artifact_list, artifact_get):
        mcp.tool(annotations=READ)(fn)
    mcp.tool(annotations={**WRITE, "idempotentHint": False})(artifact_register)
    mcp.tool(annotations={**WRITE, "idempotentHint": False})(artifact_add_version)
    mcp.tool(annotations={**WRITE, "destructiveHint": True, "idempotentHint": True})(
        artifact_archive
    )
