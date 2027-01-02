"""Patient context tools — get and update patient clinical data."""

from __future__ import annotations

import json
import logging

from fastmcp import Context

from oncofiles import patient_context
from oncofiles.tools._helpers import _get_db, _get_patient_id, _resolve_patient_id

logger = logging.getLogger(__name__)


async def get_patient_context(ctx: Context, patient_slug: str | None = None) -> str:
    """Get the current patient clinical context.

    Returns structured patient data including diagnosis, biomarkers,
    treatment, metastases, comorbidities, and excluded therapies.

    Scoping (#493 + #497/#498): admin callers see every patient; non-admin
    OAuth callers see only patients whose `caregiver_email` matches the
    caller's Google email; app-key callers see only the
    single patient their key is bound to. Unauthorized slug lookups return
    the same empty-plus-guidance shape as `list_patients` — never PHI
    (name, DOB, surgeries, etc.).

    Implementation note: ACL is enforced centrally by `_resolve_patient_id`
    (#497/#498). When that resolver raises an "access denied" ValueError,
    this tool intentionally swallows it and returns the empty-guidance shape
    documented in #493 — the resolver's raised error is the canonical signal
    everywhere else, but get_patient_context preserves the graceful shape
    for chat-client UX (claude.ai / dashboard) so an unauthorized probe
    looks like "no patients" rather than an ugly error.

    Args:
        patient_slug: Optional — explicit patient slug (e.g. 'jana-testova'). Required
            in stateless HTTP contexts (Claude.ai connector, ChatGPT) where
            select_patient() state does not persist across tool calls (#429).
            Stdio + single-patient bearer flows can omit.
    """
    from oncofiles.tools._helpers import _with_clinical_disclaimer

    try:
        pid = await _resolve_patient_id(patient_slug, ctx)
    except ValueError as exc:
        # The resolver raises ValueError for both "Patient not found" and
        # "access denied". Either way, return the canonical empty shape so
        # we never leak existence/PHI through error message variation.
        if "access denied" in str(exc) or "Patient not found" in str(exc):
            return json.dumps(
                {
                    "patients": [],
                    "guidance": (
                        "No patient access resolved for this slug. "
                        "Use list_patients() to see patients you can access. "
                        "If you expect access, ensure your Google email appears in "
                        "the patient's caregiver_email on the dashboard."
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        raise

    # Try loading from DB if not cached yet
    ctx_data = patient_context.get_context(pid)
    if not ctx_data or not ctx_data.get("name"):
        db = _get_db(ctx)
        ctx_data = await patient_context.load_from_db(db.db, patient_id=pid)
        if not ctx_data:
            ctx_data = patient_context.get_context(pid)
    return json.dumps(_with_clinical_disclaimer(ctx_data or {}), ensure_ascii=False, indent=2)


# Bounds of one ``update_patient_context`` call. The context is read back by
# every later session of the record, so a write is limited to the context's
# own fields and to a size no clinical summary needs.
CONTEXT_UPDATE_MAX_CHARS = 16_000  # the whole updates_json
CONTEXT_TEXT_MAX_CHARS = 2_000  # one text value
CONTEXT_KEY_MAX_CHARS = 64
CONTEXT_MAX_ITEMS = 100  # entries of one list or one object
CONTEXT_MAX_DEPTH = 4  # objects / lists inside a top-level field
CONTEXT_STORED_MAX_CHARS = 64_000  # the context after the merge
# Fields code reads that the default template does not list.
CONTEXT_EXTRA_FIELDS = frozenset({"primary_institution"})
# Who the record is about and what kind it is. Filing checks printed dates
# and names against these, so an assistant never changes them (maintainer
# decision 2027-01-02); the operator does, on the person's request.
CONTEXT_IDENTITY_FIELDS = frozenset({"name", "date_of_birth", "patient_type"})
IDENTITY_FIELD_LOCKED = "identity_field_locked"


def _is_operator_call() -> bool:
    """The static operator token, which the server takes only from itself
    (``operator_token_gate``). An admin signed in through an assistant is
    not the operator here."""
    from oncofiles.persistent_oauth import caller_auth_method

    return caller_auth_method() == "static_bearer"


def locked_identity_field(updates: dict, current: dict) -> str | None:
    """The first identity field the update would change, or None. Pure.

    A value equal to the stored one is no change, so a client that sends the
    whole context back keeps working."""
    for field in sorted(CONTEXT_IDENTITY_FIELDS & set(updates)):
        if updates[field] != (current or {}).get(field, ""):
            return field
    return None


def _value_problem(value, depth: int) -> str | None:
    """A bound the value breaks (a reason code), or None."""
    if isinstance(value, str):
        return "too_long" if len(value) > CONTEXT_TEXT_MAX_CHARS else None
    if isinstance(value, dict | list):
        if depth >= CONTEXT_MAX_DEPTH or len(value) > CONTEXT_MAX_ITEMS:
            return "too_long"
        if isinstance(value, dict):
            for key, item in value.items():
                if not key or len(key) > CONTEXT_KEY_MAX_CHARS:
                    return "invalid_input"
                problem = _value_problem(item, depth + 1)
                if problem:
                    return problem
            return None
        for item in value:
            problem = _value_problem(item, depth + 1)
            if problem:
                return problem
    return None


def context_update_problem(updates: dict, current: dict) -> tuple[str, str] | None:
    """Why an update of the patient context is refused: (reason code, the
    top-level field), or None. Pure.

    Allowed top-level fields: the default template's, ``CONTEXT_EXTRA_FIELDS``
    and the fields the record's context already holds (so existing records
    keep working). A new field of any other name is refused."""
    allowed = set(patient_context._default_context()) | CONTEXT_EXTRA_FIELDS | set(current or {})
    for field, value in updates.items():
        if field not in allowed:
            # The name is the caller's own text: never echoed back.
            return ("unknown_field", "")
        problem = _value_problem(value, 0)
        if problem:
            return (problem, field)
    merged = dict(current or {})
    for field, value in updates.items():
        if isinstance(value, dict) and isinstance(merged.get(field), dict):
            merged[field] = {**merged[field], **value}
        else:
            merged[field] = value
    if len(json.dumps(merged, ensure_ascii=False)) > CONTEXT_STORED_MAX_CHARS:
        return ("too_long", "context")
    return None


async def update_patient_context(
    ctx: Context,
    updates_json: str,
    patient_slug: str | None = None,
) -> str:
    """Update specific fields in the patient clinical context.

    Merges the provided updates into the current context. Nested dicts
    (like biomarkers, treatment, physicians) are merged recursively.
    Persisted to database for durability.

    The patient's name, date of birth and patient type cannot be changed
    with this tool: an update that would change one writes nothing and
    answers `identity_field_locked`.

    Args:
        updates_json: JSON object with fields to update. Example:
            '{"treatment": {"current_cycle": 3}}'
        patient_slug: Optional — explicit patient slug (e.g. 'jana-testova'). Required
            in stateless HTTP contexts (Claude.ai connector, ChatGPT) where
            select_patient() state does not persist across tool calls (#429).

    Only the context's own fields can be written: the standard fields and
    the fields this record already holds. An update is bounded in size
    (the whole update, each text, lists, nesting); beyond a bound nothing
    is written and the answer names the field.
    """
    if len(updates_json) > CONTEXT_UPDATE_MAX_CHARS:
        return json.dumps({"error": "too_long", "field": "updates_json"})
    try:
        updates = json.loads(updates_json)
    except json.JSONDecodeError:
        return json.dumps({"error": "invalid_json"})

    if not isinstance(updates, dict):
        return json.dumps({"error": "invalid_json"})

    pid = await _resolve_patient_id(patient_slug, ctx)
    db = _get_db(ctx)
    # Hydrate from the stored row before merging (#713): on a cold cache the
    # merge would otherwise start from the default context and save
    # default + update over the patient's stored context. DB errors propagate.
    await patient_context.ensure_loaded(db.db, pid)
    problem = context_update_problem(updates, patient_context.get_context(pid))
    if problem:
        code, field = problem
        logger.info("update_patient_context refused: code=%s", code)
        if code == "unknown_field":
            return json.dumps({"error": "unknown_field"})
        if code == "invalid_input":
            return json.dumps({"error": "invalid_input", "field": field})
        return json.dumps({"error": "too_long", "field": field})
    locked = locked_identity_field(updates, patient_context.get_context(pid))
    if locked and not _is_operator_call():
        logger.info("update_patient_context refused: code=%s", IDENTITY_FIELD_LOCKED)
        return json.dumps({"error": "identity_field_locked", "field": locked})
    updated = patient_context.update_context(updates, patient_id=pid)
    await patient_context.save_to_db(db.db, updated, patient_id=pid)

    return json.dumps(
        {
            "status": "updated",
            "updated_fields": list(updates.keys()),
            "patient_name": updated.get("name", ""),
            "patient_slug": patient_slug or "current",
        }
    )


ADMIN_EMPTY_LIST_GUIDANCE = (
    "As an admin you can still read a patient you know by passing patient_slug "
    "on each call; the full patient list is shown only on the dashboard "
    "(https://oncofiles.com/dashboard)."
)


async def _own_record_refs(ctx: Context, db) -> dict[str, dict[str, str]]:
    """``{patient_id: {record_ref, record_label}}`` for the caller's OWN
    writable records (record_target.caller_records: the OAuth account's
    caregiver records, or stdio), so an assistant can target a write.
    Viewed records, operator and patient-token callers get nothing."""
    from oncofiles import record_target as rt

    try:
        transport = ctx.request_context.lifespan_context.get("transport", "") or ""
    except Exception:  # noqa: BLE001 - a fake / missing context is "no transport"
        transport = ""
    records = await rt.caller_records(db, rt.Caller.from_context(transport))
    if isinstance(records, rt.Refusal):
        return {}
    return {
        r.patient_id: {"record_ref": r.public_ref, "record_label": r.record_label} for r in records
    }


async def list_patients(ctx: Context) -> str:
    """List the patients you can access.

    Scoping (#487 / #483 / #590): never more than the caller's own access.
    OAuth callers (admin or not) see only patients whose `caregiver_email`
    matches their Google email; app-key and stdio callers
    see only their bound patient; the static operator bearer keeps the full
    list for server-to-server use. See `_accessible_patients`. Your OWN
    records also carry `record_ref` + `record_label` (what the health_facts
    tools take); a record shared with you read-only does not.
    """
    from oncofiles.persistent_oauth import caller_auth_method
    from oncofiles.tools._helpers import _accessible_patients, _caller_email, _is_admin_caller

    db = _get_db(ctx)
    current_pid = _get_patient_id(required=False)
    patients = await _accessible_patients(db)

    if not patients:
        auth_method = caller_auth_method(ctx.request_context.lifespan_context.get("transport", ""))
        if _is_admin_caller() and auth_method == "oauth" and _caller_email().strip():
            # #1112: an OAuth admin with no caregiver link lists nobody (#590);
            # say how to read a known patient instead of the onboarding steps.
            return json.dumps(
                {"patients": [], "guidance": ADMIN_EMPTY_LIST_GUIDANCE},
                ensure_ascii=False,
                indent=2,
            )
        return json.dumps(
            {
                "patients": [],
                "guidance": (
                    "No patients found. To get started:\n"
                    "1. Go to https://oncofiles.com/dashboard\n"
                    "2. Sign in with Google\n"
                    "3. Click '+ New Patient' to create your first patient\n"
                    "4. Connect Google Drive to start uploading documents"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    from oncofiles.persistent_oauth import viewer_grants_for_caller

    viewed = viewer_grants_for_caller()
    own = await _own_record_refs(ctx, db)
    result = []
    for p in patients:
        doc_count = await db.count_documents(patient_id=p.patient_id)
        ctx_data = patient_context.get_context(p.patient_id)
        entry = {
            "patient_id": p.patient_id,
            "slug": p.slug,
            "name": p.display_name,
            "patient_type": ctx_data.get("patient_type", "oncology"),
            "documents": doc_count,
            "is_current": p.patient_id == current_pid,
        }
        if p.patient_id in viewed:
            entry["access"] = "viewer"  # #1173: shared with you read-only
        elif p.patient_id in own:
            entry.update(own[p.patient_id])  # record_ref + record_label (#1560)
        result.append(entry)
    return json.dumps(result, ensure_ascii=False, indent=2)


async def select_patient(
    ctx: Context,
    patient_slug: str,
) -> str:
    """Switch to a different patient for this connection.

    After calling this, all subsequent tool calls will use the selected
    patient's data. The selection persists across requests for OAuth callers
    who are a caregiver of the selected patient.

    Access (#590): the target goes through the same ACL as every other
    patient-scoped tool (`_resolve_patient_id`). An unknown slug and a slug
    you may not access return the same error.

    Args:
        patient_slug: Patient slug or UUID (e.g. 'jana-testova', 'test-patient').
    """
    from oncofiles.persistent_oauth import _email_matches_caregiver, _verified_patient_id
    from oncofiles.tools._helpers import _caller_email

    db = _get_db(ctx)

    # Accept a UUID as well as a slug, then run the ACL on the slug. Both
    # failure paths return the identical message (no existence oracle).
    target = None
    for p in await db.list_patients(active_only=True):
        if p.slug == patient_slug or p.patient_id == patient_slug:
            target = p
            break
    if target is None:
        return json.dumps({"error": "patient_not_accessible"})
    try:
        await _resolve_patient_id(target.slug, ctx)
    except ValueError:
        return json.dumps({"error": "patient_not_accessible"})

    # Persist the selection under the caller's own OAuth email, and only when
    # that email is a caregiver of the target: `_resolve_oauth_patient` ignores
    # any other stored selection. Never write a selection for someone else's
    # email (the old fallback keyed it by a Drive token's owner_email, so an
    # operator call could change another user's default patient).
    from oncofiles.persistent_oauth import viewer_grants_for_caller

    caller_email = _caller_email().strip()
    persisted_across_requests = False
    # #1173: a read-only viewer may store its own default patient too (only the
    # caller's own selection; the viewer tool limit still applies on every call).
    if caller_email and (
        _email_matches_caregiver(caller_email, target.caregiver_email)
        or target.patient_id in viewer_grants_for_caller()
    ):
        await db.set_patient_selection(caller_email, target.patient_id)
        persisted_across_requests = True

    # Also update the ContextVar for immediate effect in this request
    _verified_patient_id.set(target.patient_id)

    ctx_data = patient_context.get_context(target.patient_id)
    doc_count = await db.count_documents(patient_id=target.patient_id)

    # #408: when the selection is not persisted (bearer-token auth in
    # stateless HTTP, or an OAuth account that is not a caregiver of the
    # target), say so instead of a misleading plain "switched".
    if persisted_across_requests:
        note = "Selection persisted. All subsequent tool calls will use this patient's data."
        status = "switched"
    else:
        note = (
            "Selection applied to THIS request only. It cannot persist across "
            "requests in stateless HTTP for this identity (bearer token, or an "
            "OAuth account that is not a caregiver of this patient). Subsequent "
            "tool calls revert to your bound patient unless you pass "
            "patient_slug explicitly on each call (Option A, #429)."
        )
        status = "switched_single_request"

    return json.dumps(
        {
            "status": status,
            "patient_id": target.patient_id,
            "slug": target.slug,
            "name": target.display_name,
            "patient_type": ctx_data.get("patient_type", "oncology"),
            "documents": doc_count,
            "persisted_across_requests": persisted_across_requests,
            "note": note,
        },
        ensure_ascii=False,
    )


async def whoami(ctx: Context) -> str:
    """Show who you are calling as: identity, auth method, admin flag, patients.

    Read-only, no PHI (#604). Use it to understand why a patient is or is not
    visible ("why can't I see patient X?").

    Returns:
        auth_method: "oauth" (Claude.ai / ChatGPT connector), "static_bearer"
            (operator token), "builder_key" (app key),
            "stdio" (local process) or "none".
        email: the Google email bound to an OAuth connection, else null.
        is_admin: whether admin-only tools are available to this caller.
        bound_patient: slug + name of the patient tool calls default to, or null.
        patients: slug + display name of every patient you may list
            (the same scope as list_patients); your OWN records also carry
            record_ref + record_label, the values the health_facts tools take.
    """
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
    from oncofiles.patient_middleware import get_current_patient_id
    from oncofiles.persistent_oauth import caller_auth_method
    from oncofiles.tools._helpers import (
        _accessible_patients,
        _caller_email,
        _is_admin_caller,
    )

    db = _get_db(ctx)
    auth_method = caller_auth_method(ctx.request_context.lifespan_context.get("transport", ""))

    patients = await _accessible_patients(db)
    bound_pid = get_current_patient_id()
    if bound_pid == NO_PATIENT_ACCESS_SENTINEL:
        bound_pid = ""
    # Report the bound patient only when it is inside the listed scope, so
    # whoami can never reveal a patient that list_patients would hide.
    bound = next((p for p in patients if p.patient_id == bound_pid), None)

    is_admin = _is_admin_caller()
    from oncofiles.persistent_oauth import viewer_grants_for_caller

    viewed = viewer_grants_for_caller()
    own = {pid: v for pid, v in (await _own_record_refs(ctx, db)).items() if pid not in viewed}
    result: dict = {
        "auth_method": auth_method,
        "email": _caller_email().strip() or None,
        "is_admin": is_admin,
        "bound_patient": {"slug": bound.slug, "name": bound.display_name} if bound else None,
        "patients": [
            {"slug": p.slug, "name": p.display_name, **own.get(p.patient_id, {})} for p in patients
        ],
    }
    if auth_method == "oauth" and not result["email"]:
        # #898: a connection made before the fix (or with the single-user
        # opt-out) carries no signed-in account and can never see a patient.
        result["guidance"] = (
            "This connection is not linked to a signed-in account. Sign in at "
            "https://oncofiles.com/dashboard with your Google account, then "
            "disconnect and reconnect the Oncofiles connector."
        )
    elif not patients and is_admin and auth_method == "oauth":
        # #1112: the #590 rule keeps the list empty; tell the admin how to
        # read a known patient instead of the caregiver-onboarding text.
        result["guidance"] = ADMIN_EMPTY_LIST_GUIDANCE
    elif not patients:
        result["guidance"] = (
            "No patients are linked to this identity. Sign in at "
            "https://oncofiles.com/dashboard with the Google account that is the "
            "patient's caregiver, or ask the patient's caregiver to add your email."
        )
    elif is_admin and auth_method == "oauth":
        result["note"] = (
            "Admin scope: admin tools are available and a known patient_slug can be "
            "passed to any tool. Only your own caregiver patients are listed (#590)."
        )
    return json.dumps(result, ensure_ascii=False, indent=2)


READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}


async def list_patient_tokens(ctx: Context, patient_slug: str) -> str:
    """List one patient's bearer tokens without any secret (admin only, #824).

    Returns id, label, created_at and is_active for every token of the
    patient (active and revoked). Never the token, never its hash: the
    plaintext is shown once at creation and is not stored.

    Args:
        patient_slug: Required. The patient's slug (e.g. 'jana-testova').
    """
    from oncofiles.tools._helpers import _require_admin_or_raise

    try:
        _require_admin_or_raise("list_patient_tokens")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    pid = await _resolve_patient_id(patient_slug.strip(), ctx)
    tokens = await _get_db(ctx).list_patient_tokens(patient_id=pid)
    return json.dumps(
        {
            "patient_slug": patient_slug.strip(),
            "tokens": tokens,
            "active": sum(1 for t in tokens if t["is_active"]),
            "total": len(tokens),
        },
        ensure_ascii=False,
        default=str,
    )


async def revoke_patient_tokens(
    ctx: Context,
    patient_slug: str,
    label: str | None = None,
    dry_run: bool = True,
) -> str:
    """Revoke one patient's bearer tokens without knowing them (admin only, #824).

    Soft revoke: matching active tokens are marked inactive and stop
    authenticating at once; nothing is deleted. A dry run (the default) only
    reports which tokens would be revoked. A real run (dry_run=false) leaves
    one activity_log row (patient, label, count; no token material).
    Revocation is final (#835): there is no un-revoke; create a new token
    (dashboard Share button) instead.

    Args:
        patient_slug: Required. The patient's slug (e.g. 'jana-testova').
        label: Optional. Revoke only tokens with exactly this label
            (see list_patient_tokens). Omitted = all active tokens.
        dry_run: True (default) reports only; False revokes.
    """
    from oncofiles.models import ActivityLogEntry
    from oncofiles.secrets_keys import caller_email_hash
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("revoke_patient_tokens")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    slug = patient_slug.strip()
    pid = await _resolve_patient_id(slug, ctx)
    db = _get_db(ctx)
    matching = await db.list_patient_tokens(patient_id=pid, label=label, active_only=True)
    out: dict = {"patient_slug": slug, "label": label, "dry_run": bool(dry_run)}
    if dry_run:
        out.update({"would_revoke": len(matching), "tokens": matching})
        return json.dumps(out, ensure_ascii=False, default=str)

    revoked = await db.revoke_patient_tokens(patient_id=pid, label=label)
    out["revoked"] = revoked
    # One audit row per REAL run: ids and counts only, the caller as a keyed
    # hash (never the e-mail), never any token material.
    await db.insert_activity_log(
        ActivityLogEntry(
            patient_id=pid,
            session_id="token-revoke",
            agent_id="mcp",
            tool_name="revoke_patient_tokens",
            input_summary=json.dumps(
                {
                    "caller_email_hash": caller_email_hash(_caller_email()),
                    "patient_slug": slug,
                    "label": label,
                    "dry_run": False,
                }
            ),
            output_summary=json.dumps(
                {"revoked": revoked, "token_ids": [t["id"] for t in matching]}
            ),
        )
    )
    return json.dumps(out, ensure_ascii=False, default=str)


async def lifecycle_send(
    ctx: Context,
    patient_slug: str,
    kind: str = "welcome",
    dry_run: bool = True,
    resend: bool = False,
) -> str:
    """Send ONE lifecycle e-mail to one named patient (admin only, operator, #1136).

    For a retroactive welcome with the maintainer's OK: it ignores
    LIFECYCLE_MAILS_SINCE, nothing else. The switch, mail configuration, an
    active non-trial patient, the VERIFIED recipient and once-per-patient all
    still hold. A dry run (default) says what would happen; a real run leaves
    one activity_log row (patient, kind, result code; caller as keyed hash).

    Args:
        patient_slug: Required. The patient's slug.
        kind: Only "welcome".
        dry_run: True (default) reports only; False sends.
        resend: True re-sends a welcome the patient already got (e.g. the new
            visual version): skips only "already_sent", every other gate holds;
            one send per call, counted as resend_count (the first sent_at
            stays). A dry run answers "would_resend".
    """
    from oncofiles import lifecycle_mail
    from oncofiles.models import ActivityLogEntry
    from oncofiles.secrets_keys import caller_email_hash
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("lifecycle_send")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not (patient_slug or "").strip():
        return json.dumps({"error": "patient_slug_required"})
    slug = patient_slug.strip()
    pid = await _resolve_patient_id(slug, ctx)
    db = _get_db(ctx)
    out = await lifecycle_mail.operator_send(
        db, pid, kind, dry_run=bool(dry_run), resend=bool(resend)
    )
    out.update({"patient_slug": slug, "dry_run": bool(dry_run)})
    if not dry_run:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=pid,
                session_id="lifecycle-send",
                agent_id="mcp",
                tool_name="lifecycle_send",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_email_hash(_caller_email()),
                        "patient_slug": slug,
                        "kind": kind,
                        "dry_run": False,
                        "resend": bool(resend),
                    }
                ),
                output_summary=json.dumps({"result": out.get("result"), "code": out.get("code")}),
            )
        )
    return json.dumps(out, ensure_ascii=False)


# A capture handed over by infra for the operator import: only this directory,
# which is the container's tmpfs (gone on restart, never on the data volume).
DTC_IMPORT_DIR = "/tmp/dtc-import"


async def dtc_genetics_import(
    ctx: Context, patient_slug: str, file_name: str, dry_run: bool = True
) -> str:
    """Import one DTC genetics capture file for a listed patient (admin, operator, #1456).

    The capture (format ``oncofiles.dtc_capture.v1``) is read from
    ``/tmp/dtc-import/<file_name>`` inside the container (infra copies it
    there; tmpfs, gone on restart). The same switch and allowlist as the
    dashboard route apply. A dry run (default) parses and returns counts only;
    a real run stores the sealed snapshot and its diff exactly like the route
    and leaves one activity_log row. Never a model call; nothing is deleted.

    Args:
        patient_slug: Required. The patient's slug (must be on the allowlist).
        file_name: A plain file name inside the import directory.
        dry_run: True (default) parses only; False imports.
    """
    import asyncio
    from pathlib import Path

    from oncofiles import dtc_genetics
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("dtc_genetics_import")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    if not dtc_genetics.enabled():
        return json.dumps({"error": "feature_disabled"})
    slug = (patient_slug or "").strip()
    name = (file_name or "").strip()
    if not slug:
        return json.dumps({"error": "patient_slug_required"})
    if not name or name != Path(name).name or name.startswith("."):
        return json.dumps({"error": "bad_file_name"})
    pid = await _resolve_patient_id(slug, ctx)
    db = _get_db(ctx)
    if not await dtc_genetics.patient_allowed(db, pid):
        return json.dumps({"error": "patient_not_allowed"})
    path = Path(DTC_IMPORT_DIR) / name
    if path.is_symlink() or not path.is_file():
        return json.dumps({"error": "file_not_found"})
    if path.stat().st_size > dtc_genetics.UPLOAD_MAX_BYTES:
        return json.dumps({"error": "body_too_large"})
    raw = await asyncio.to_thread(path.read_bytes)
    if dry_run:
        try:
            parsed = await asyncio.to_thread(dtc_genetics.parse_capture, raw)
        except dtc_genetics.CaptureError as exc:
            return json.dumps({"error": "invalid_capture", "capture_error": exc.code})
        return json.dumps(
            {"dry_run": True, "patient_slug": slug, "provider": parsed.provider,
             "results": len(parsed.results), "parse": parsed.counts},
            default=str,
        )  # fmt: skip
    out = await dtc_genetics.import_capture(db, pid, raw, email=_caller_email())
    return json.dumps({"dry_run": False, "patient_slug": slug, **out}, default=str)


async def adoption_digest_send(ctx: Context, dry_run: bool = True, rearm: bool = False) -> str:
    """Send this week's adoption digest NOW to NOTIFY_TO_EMAIL (admin, operator, #709).

    A one-off preview of the Monday mail: it never touches the once-per-week
    marker, so the scheduled Monday digest still goes out. Ignores
    ADOPTION_DIGEST_ENABLED; ADOPTION_DIGEST_NAMES still decides names vs
    slugs. Dry run (default) reports counts only; a real run leaves one
    activity_log row (result code, caller as keyed hash).

    With rearm=true nothing is sent now: the scheduled loop sends this week's
    digest once more at tomorrow's slot (no test mark), then goes on weekly.

    Args:
        dry_run: True (default) reports only; False sends (or rearms).
        rearm: True schedules one more send for tomorrow instead of sending now.
    """
    from oncofiles import adoption_digest
    from oncofiles.constants import SYSTEM_NO_PATIENT
    from oncofiles.models import ActivityLogEntry
    from oncofiles.secrets_keys import caller_email_hash
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("adoption_digest_send")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    db = _get_db(ctx)
    action = adoption_digest.rearm if rearm else adoption_digest.send_test
    out = await action(db, dry_run=bool(dry_run))
    out["dry_run"] = bool(dry_run)
    if not dry_run:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=SYSTEM_NO_PATIENT,
                session_id="adoption-digest-send",
                agent_id="mcp",
                tool_name="adoption_digest_send",
                input_summary=json.dumps(
                    {
                        "caller_email_hash": caller_email_hash(_caller_email()),
                        "dry_run": False,
                        "rearm": bool(rearm),
                    }
                ),
                output_summary=json.dumps({"result": out.get("result"), "code": out.get("code")}),
            )
        )
    return json.dumps(out, ensure_ascii=False)


async def erase_patient(
    ctx: Context,
    patient_slug: str,
    confirm_slug: str | None = None,
    dry_run: bool = True,
    reason: str | None = None,
) -> str:
    """Erase ONE patient on request (admin only, operator surface, #856).

    Deletes everything Oncofiles stores about the patient in its database
    (documents index, page text, facts, diary, context, consent record,
    tokens, document e-mail address, mail queue and quarantine with their
    encrypted files, a trial's held files, access logs about the patient) and
    then the patient. NEVER touches the person's Google Drive files.

    A dry run (the default) only counts per table and writes nothing. A real
    run (dry_run=false) needs confirm_slug equal to patient_slug and a reason
    (at most 200 characters; checked, never stored or logged), refuses while
    curated work of the patient runs, makes a verified pre-store copy of the
    database first (no copy, no erasure), revokes the Google grant, and leaves
    one activity_log row with counts and the caller's keyed hash only. Not
    reversible except from that copy or a backup.

    Args:
        patient_slug: Required. The patient's slug.
        confirm_slug: Required for a real run; must equal patient_slug.
        dry_run: True (default) counts only; False erases.
        reason: Required for a real run, e.g. the request's date and channel.
    """
    from oncofiles import patient_erasure
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("erase_patient")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    slug = (patient_slug or "").strip()
    if not slug:
        return json.dumps({"error": "patient_slug_required"})
    db = _get_db(ctx)
    patient = await db.get_patient_by_slug(slug, active_only=False)
    if patient is None:
        return json.dumps({"status": "not_found", "patient_slug": slug})
    result = await patient_erasure.erase_patient(
        db,
        patient_id=patient.patient_id,
        confirm_slug=confirm_slug,
        dry_run=bool(dry_run),
        reason=reason,
        caller_email=_caller_email(),
    )
    return json.dumps({"patient_slug": slug, "dry_run": bool(dry_run), **result}, default=str)


async def erase_account_traces(
    ctx: Context,
    account_email: str,
    confirm_email: str | None = None,
    dry_run: bool = True,
    reason: str | None = None,
) -> str:
    """Finish an erasure on request for ONE account (admin only, operator surface, #1618).

    For an address whose last record was erased, when erase_patient answered
    account_traces.error: ends its remaining assistant connections and removes what
    still names it (the address on ended connections, language and mail preferences,
    the waitlist address). Refused while the address is a caregiver of any record,
    views somebody else's record or is an administrator. Makes a verified pre-store
    copy first. Answers counts and codes, never the address.

    Args:
        account_email: Required. The address of the erased person's account.
        confirm_email: Required for a real run; must equal account_email.
        dry_run: True (default) counts only; False erases.
        reason: Required for a real run, e.g. the request's date and channel.
    """
    from oncofiles import account_erasure, patient_erasure
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("erase_account_traces")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    result = await account_erasure.erase_account(
        _get_db(ctx),
        account_email,
        confirm=confirm_email,
        reason=reason,
        dry_run=bool(dry_run),
        caller_email=_caller_email(),
        provider=patient_erasure._oauth_provider(),
    )
    return json.dumps(result, default=str)


async def google_tokens_convert(ctx: Context, dry_run: bool = True) -> str:
    """Bring the stored Google tokens to the current setting (admin only, operator surface).

    With GOOGLE_TOKEN_SEALING=true every token still stored in clear is sealed;
    with the switch off every sealed one is opened again, which is the way back
    before an older version is deployed or HOLDING_STORE_SECRET is replaced.
    Safe to repeat. Answers counts and codes, never a token or a record.

    Args:
        dry_run: True (default) counts only; False writes.
    """
    from oncofiles import data_rights, google_token_seal
    from oncofiles.constants import SYSTEM_NO_PATIENT
    from oncofiles.tools._helpers import _caller_email, _require_admin_or_raise

    try:
        _require_admin_or_raise("google_tokens_convert")
    except ValueError:
        return json.dumps({"error": "forbidden"})
    db = _get_db(ctx)
    result = await google_token_seal.convert_all(db, dry_run=bool(dry_run))
    if not dry_run:
        await data_rights.audit(
            db,
            patient_id=SYSTEM_NO_PATIENT,
            tool="google_tokens_convert",
            caller_email=_caller_email(),
            data={**result, "status": "failed" if "error" in result else "ok"},
        )
    return json.dumps(result)


def register(mcp):
    mcp.tool()(get_patient_context)
    mcp.tool()(update_patient_context)
    mcp.tool()(list_patients)
    mcp.tool()(select_patient)
    mcp.tool(annotations=READ_ONLY)(whoami)
    mcp.tool(annotations=READ_ONLY)(list_patient_tokens)
    mcp.tool()(revoke_patient_tokens)
    mcp.tool()(lifecycle_send)
    mcp.tool()(dtc_genetics_import)
    mcp.tool()(adoption_digest_send)
    mcp.tool()(erase_patient)
    mcp.tool()(erase_account_traces)
    mcp.tool()(google_tokens_convert)
