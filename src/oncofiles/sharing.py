"""Read-only sharing by invitation (#1173 slice A; first slice of #654, epic #650).

The owner of a patient (an address in ``patients.caregiver_email``) invites a
person by e-mail. The invitation is accepted by that person's own Google
sign-in on the dashboard (``/dashboard/verify``): the canonical form of the
signed-in address (``email_identity.canonical_email``) must hash to the
invitation's ``email_hash``. There is no token in the mail: the link is the
plain dashboard URL, so nothing in a mailbox can be replayed by someone else.

An accepted ``viewer`` READS the patient and nothing else:

* dashboard: only the GET routes listed in :data:`VIEWER_DASHBOARD_ROUTES`
  grant a viewer (``server._get_dashboard_patient_id(..., allow_viewer=True)``);
  every other route, every body route (``_dashboard_body_patient``) and every
  write (``_dashboard_write_refusal``) stays caregiver / admin only, so a new
  route refuses a viewer unless it opts in;
* MCP: only the tools in :data:`VIEWER_TOOLS` (read-only user tools, no
  export, no diary, no mail / calendar of the caregiver) resolve a viewer's
  patient (``tools._helpers._resolve_patient_id`` and
  ``patient_middleware``); any other tool sees no patient;
* no chat (it is caregiver only and stores history), no export, no upload, no
  inbound address, no quarantine, no tokens, no folder, no invitations.

Hardening (#1217, #1219):

* **AI connector off by default.** A viewer's MCP grant exists only when the
  owner set ``is_ai_connector_allowed`` on the invitation (when inviting, or
  later with :func:`set_ai_connector`). Without it, ``verify_token`` passes
  ``for_mcp=True`` and gets no grant, so the viewer's own Claude / ChatGPT
  connector never sees the patient (the document text would otherwise leave
  for that person's AI account). The dashboard read-only view is unaffected.
* **Bound to the Google account.** Acceptance stores a keyed hash of the
  Google ID token ``sub`` (:func:`sub_hash`); every later use must present the
  same hash (the dashboard session carries it inside its signed ``tid``, the
  MCP token row since the consent), so a recycled address or a lapsed domain
  with another Google account inherits nothing. A mismatch is the same
  neutral "no grant" as a stranger.
* **Expiry.** An accepted access ends :data:`ACCESS_TTL_DAYS` after the
  acceptance (``access_expires_at``) unless the owner renews it
  (:func:`renew_access`).

Fail closed: ``SHARING_ENABLED`` (runtime env, default false) and the
mandatory ``HOLDING_STORE_SECRET`` (the keys of the address hash and its
AES-GCM copy) must both be set, else there is no invitation and no viewer
grant at all. Grants are read from the DB on every request (no cache), so a
revocation takes effect at once. Logs carry codes, counts and id prefixes
only; never an address.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
import weakref
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

ENABLED_ENV = "SHARING_ENABLED"

ROLE_VIEWER = "viewer"
ROLE_CAREGIVER = "caregiver"  # reserved for #652/#653; refused by invite()
INVITE_ROLES = (ROLE_VIEWER,)

INVITE_TTL_DAYS = 14
# #1219: an accepted access lasts this long, then the owner may renew it.
ACCESS_TTL_DAYS = 365
RESEND_MIN_INTERVAL_S = 600
MAX_LIVE_MEMBERS_PER_PATIENT = 20
# 24-hour caps on invitation e-mails (first sends AND resends). Refusing caps
# (generic "daily_limit"), all within the caller's own tenant: per patient,
# per inviter (across all of their patients), per (inviter, address) and per
# (patient, address). The global per-address cap never refuses: past it only
# the mail is suppressed (nobody can mail-bomb an address, and no tenant
# learns about or uses up another's invitations).
MAX_INVITES_PER_DAY = 10
MAX_MAILS_PER_INVITER_DAY = 20
MAX_MAILS_PER_INVITER_ADDRESS_DAY = 3
MAX_MAILS_PER_PATIENT_ADDRESS_DAY = 3
MAX_GLOBAL_MAILS_PER_ADDRESS_DAY = 10
TOUCH_INTERVAL_S = 3600

# The dashboard GET routes (function names in server.py) that let an accepted
# viewer read the patient. Lock: tests/test_1173_viewer_lock.py (only these
# routes pass ``allow_viewer=True``, all of them are GET and read-only).
VIEWER_DASHBOARD_ROUTES: frozenset[str] = frozenset(
    {
        "api_documents",
        "api_activity",
        "api_doc_detail",
        "api_doc_thumbnails",
        "api_patient_context",
    }
)

# The MCP tools a viewer may call for a patient they view. Each is a user tool
# that only reads (READ_ONLY_TOOLS or registered with readOnlyHint), except
# ``select_patient``, which only stores the caller's own default patient.
# Deliberately left out: exports (EGRESS_TOOLS), the caregiver's session diary
# (conversations), the caregiver's Gmail / Calendar items, the trash, the
# record audit (caller hashes), integration / Drive status, view_document
# (it OCRs and stores on a cache miss) and every write. Lock:
# tests/test_1173_viewer_lock.py.
VIEWER_TOOLS: frozenset[str] = frozenset(
    {
        "dashboard_feed",
        "document_detail",
        "document_text",
        "encounter_detail",
        "exercise_program",
        "agent_rules",  # #1496: how an assistant works with this record (read)
        "fact_catalog",
        "fact_series",
        "fhir_capabilities",
        "fhir_read",
        "fhir_search",
        "get_clinical_record",
        "get_document",
        "get_document_by_id",
        "get_document_group",
        "get_document_versions",
        "get_journey_timeline",
        "get_patient_context",
        "get_preventive_care_status",
        "get_related_documents",
        "get_treatment_event",
        "imaging_overview",
        "list_clinical_record_notes",
        "list_clinical_records",
        "list_documents",
        "list_patients",
        "patient_overview",
        "people_and_places",
        "search_documents",
        "search_notes",
        "select_patient",
        "timeline",
        "visit_brief",
        "whoami",
    }
)

# Refusal codes → HTTP status of the dashboard routes.
STATUS_BY_CODE = {
    "sharing_unavailable": 503,
    "invalid_email": 400,
    "role_not_supported": 400,
    "already_caregiver": 409,
    "already_invited": 409,
    "too_many_members": 409,
    "daily_limit": 429,
    "not_found": 404,
    "not_pending": 409,
    "resend_too_soon": 429,
    "not_accepted": 409,
    "sign_in_again": 409,
    "bad_request": 400,
}

_invite_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def _invite_lock() -> asyncio.Lock:
    """One lock per event loop (the server has one; tests make many)."""
    loop = asyncio.get_running_loop()
    lock = _invite_locks.get(loop)
    if lock is None:
        lock = _invite_locks[loop] = asyncio.Lock()
    return lock


_touched: dict[int, float] = {}  # member id → monotonic instant of the last touch
_counters: dict[str, int] = {}


def _count(name: str, n: int = 1) -> None:
    _counters[name] = _counters.get(name, 0) + n


def counters() -> dict[str, int]:
    return dict(_counters)


def enabled() -> bool:
    """``SHARING_ENABLED`` is exactly ``true`` (case-insensitive)."""
    return os.environ.get(ENABLED_ENV, "").strip().lower() == "true"


def available() -> bool:
    """Enabled AND the keys can be derived (``HOLDING_STORE_SECRET`` set)."""
    if not enabled():
        return False
    from oncofiles.secrets_keys import holding_store_secret_set

    return holding_store_secret_set()


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ── address hash + encryption ────────────────────────────────────────────


def valid_address(raw) -> str | None:
    """The stripped address when it is a strict addr-spec we may mail, else None."""
    from oncofiles.lifecycle_mail import strict_address

    if not isinstance(raw, str):
        return None
    return strict_address(raw.strip())


def email_hash(email: str | None) -> str | None:
    """Keyed hash of the canonical address, None when there is no valid
    address or no key (never raises)."""
    import hashlib
    import hmac

    from oncofiles.email_identity import canonical_email

    canon = canonical_email(email or "")
    if not canon or "@" not in canon:
        return None
    try:
        from oncofiles.secrets_keys import member_email_hash_key

        key = member_email_hash_key()
    except Exception:  # noqa: BLE001 - no key = no grant (fail closed)
        return None
    return hmac.new(key, canon.encode(), hashlib.sha256).hexdigest()


_MAGIC = b"om1"


def _aad(patient_id: str, row_uuid: str) -> bytes:
    return f"member|{patient_id}|{row_uuid}".encode()


def seal_email(address: str, patient_id: str, row_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import member_email_key

    nonce = os.urandom(12)
    ct = AESGCM(member_email_key()).encrypt(
        nonce, address.encode("utf-8"), _aad(patient_id, row_uuid)
    )
    return _MAGIC + nonce + ct


def open_email(blob, patient_id: str, row_uuid: str) -> str | None:
    """The address, or None when the row cannot be read (counted, never raised)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import member_email_key

    try:
        raw = bytes(blob)
        if not raw.startswith(_MAGIC) or len(raw) < len(_MAGIC) + 12 + 16:
            raise ValueError("malformed")
        nonce = raw[len(_MAGIC) : len(_MAGIC) + 12]
        return (
            AESGCM(member_email_key())
            .decrypt(nonce, raw[len(_MAGIC) + 12 :], _aad(patient_id, row_uuid))
            .decode("utf-8")
        )
    except Exception as exc:  # noqa: BLE001 - one bad row never breaks the list
        _count("unreadable")
        logger.warning("sharing: unreadable member address (%s)", type(exc).__name__)
        return None


def sub_hash(sub) -> str | None:
    """Keyed hash (32 hex) of a Google ID token ``sub`` (#1219), None when
    there is no sub, sharing is unavailable or no key (never raises)."""
    import hashlib
    import hmac

    if not isinstance(sub, str) or not sub.strip() or not available():
        return None
    try:
        from oncofiles.secrets_keys import member_google_sub_key

        key = member_google_sub_key()
    except Exception:  # noqa: BLE001 - no key = no binding (fail closed)
        return None
    return hmac.new(key, sub.strip().encode(), hashlib.sha256).hexdigest()[:32]


def _same_sub(stored, presented) -> bool:
    import hmac

    if not isinstance(stored, str) or not stored or not isinstance(presented, str):
        return False
    return hmac.compare_digest(stored, presented)


# ── grants (read side) ───────────────────────────────────────────────────


async def viewer_grants(
    db, email: str | None, *, sub_hash: str | None, for_mcp: bool = False
) -> dict[str, int]:
    """``{patient_id: member_id}`` of the ACTIVE patients this address may
    view as an accepted viewer. Empty when sharing is off, there is no key,
    no address or any error (fail closed, never raises).

    #1219: a grant counts only when ``sub_hash`` (the caller's keyed Google
    sub, from the session or the MCP token) equals the one stored at
    acceptance and the access has not ended (``access_expires_at``). #1217:
    ``for_mcp=True`` (the MCP auth path) also needs the owner's
    ``is_ai_connector_allowed``. Every miss is the same empty answer."""
    if not email or not sub_hash or not available():
        return {}
    digest = email_hash(email)
    if not digest:
        return {}
    try:
        rows = await db.member_rows_for_email_hash(email_hash=digest)
    except Exception as exc:  # noqa: BLE001 - a DB error is no grant
        _count("grant_lookup_failed")
        logger.warning("sharing: grant lookup failed (%s)", type(exc).__name__)
        return {}
    from oncofiles.persistent_oauth import _email_matches_caregiver

    now_iso = _iso(_now())
    grants: dict[str, int] = {}
    for r in rows:
        # A patient the address is (also) a caregiver of is never a viewer
        # grant: the caregiver rule decides there, so a viewer limit never
        # narrows it.
        if r.get("role") != ROLE_VIEWER:
            continue
        if _email_matches_caregiver(email, r.get("caregiver_email")):
            continue
        if not _same_sub(r.get("google_sub_hash"), sub_hash):
            _count("grant_sub_mismatch")
            continue
        if str(r.get("access_expires_at") or "") <= now_iso:
            _count("grant_expired")
            continue
        if for_mcp and not r.get("is_ai_connector_allowed"):
            continue
        grants[r["patient_id"]] = int(r["id"])
    return grants


async def viewer_member(
    db, email: str | None, patient_id: str, *, sub_hash: str | None, for_mcp: bool = False
) -> int | None:
    """The accepted viewer row id of this address for this patient, or None."""
    return (await viewer_grants(db, email, sub_hash=sub_hash, for_mcp=for_mcp)).get(patient_id)


async def note_used(db, member_id: int) -> None:
    """``last_used_at`` at most once an hour per member (in memory + in SQL;
    never raises)."""
    now_mono = time.monotonic()
    last = _touched.get(member_id)
    if last is not None and now_mono - last < TOUCH_INTERVAL_S:
        return
    _touched[member_id] = now_mono
    now = _now()
    try:
        await db.touch_patient_member(
            member_id, now=_iso(now), not_after=_iso(now - timedelta(seconds=TOUCH_INTERVAL_S))
        )
    except Exception as exc:  # noqa: BLE001 - telemetry only
        logger.warning("sharing: last-used update failed (%s)", type(exc).__name__)


async def accept_for_sign_in(db, email: str | None) -> int:
    """At a verified Google sign-in: mark the address's pending invitations as
    SEEN (visible to this account). Never accepts: the invitee accepts or
    declines explicitly on the dashboard card. Never raises."""
    if not email or not available():
        return 0
    digest = email_hash(email)
    if not digest:
        return 0
    try:
        return await db.mark_patient_members_seen(email_hash=digest, now=_iso(_now()))
    except Exception as exc:  # noqa: BLE001 - never block a sign-in
        logger.warning("sharing: seen marking failed (%s)", type(exc).__name__)
        return 0


async def my_invitations(db, email: str | None) -> list[dict]:
    """The invitee's card: pending invitations of the signed-in address, with
    the patient's display name (the invitee must know what they accept; the
    card is shown only to that exact account, never in the e-mail) and no
    inviter (shown as "a caregiver")."""
    if not email or not available():
        return []
    digest = email_hash(email)
    if not digest:
        return []
    rows = await db.invitations_for_email_hash(email_hash=digest, now=_iso(_now()))
    return [
        {
            "id": int(r["id"]),
            "patient_name": r["display_name"],
            "invited_at": r["invited_at"],
            "expires_at": r["expires_at"],
        }
        for r in rows
    ]


async def decide(db, email: str | None, member_id, *, accept: bool, sub_hash: str | None) -> dict:
    """Accept or decline one invitation as the invited account itself
    (canonical address hash must match). Idempotent; anything else is the
    one ``not_found``.

    #1219: an acceptance binds the grant to the accepting Google account
    (``sub_hash`` of the session, keyed) and starts the
    :data:`ACCESS_TTL_DAYS` access. A session without a sub hash (issued
    before the binding existed, or while sharing was off) cannot accept:
    ``sign_in_again``."""
    if not available():
        return _refusal("sharing_unavailable")
    if not isinstance(member_id, int) or isinstance(member_id, bool):
        return _refusal("not_found")
    digest = email_hash(email)
    if not digest:
        return _refusal("not_found")
    if accept and not sub_hash:
        return _refusal("sign_in_again")
    now = _now()
    result = await db.decide_invitation(
        member_id,
        email_hash=digest,
        accept=accept,
        now=_iso(now),
        google_sub_hash=sub_hash if accept else None,
        access_expires_at=_iso(now + timedelta(days=ACCESS_TTL_DAYS)) if accept else None,
    )
    if result == "not_found":
        return _refusal("not_found")
    if result == "done":
        _count("accepted" if accept else "declined")
        logger.info("sharing: invitation %s", "accepted" if accept else "declined")
    return {"ok": True, "member_id": member_id, "already": result == "already"}


# ── owner side ───────────────────────────────────────────────────────────


def display_status(row: dict, now: datetime | None = None) -> str:
    """sent | accepted | access_expired | declined | revoked | expired (the
    settings panel). "sent" is
    the INVITATION (it exists and waits for acceptance), never the mail
    delivery: whether its mail went out now or is still owed is never shown
    (no oracle about other tenants' activity on the address)."""
    status = row.get("status")
    if status == "accepted":
        # #1219: an accepted access past its end (renewable by the owner)
        if str(row.get("access_expires_at") or "") <= _iso(now or _now()):
            return "access_expired"
        return "accepted"
    if status == "revoked":
        return "revoked"
    if status == "declined":
        return "declined"
    now_iso = _iso(now or _now())
    if str(row.get("expires_at") or "") <= now_iso:
        return "expired"
    return "sent"


async def list_members(db, patient_id: str) -> list[dict]:
    """The owner's view: address (decrypted), role, status and times."""
    rows = await db.list_patient_members(patient_id=patient_id)
    now = _now()
    out = []
    for r in rows:
        out.append(
            {
                "id": int(r["id"]),
                "email": open_email(r["email_enc"], patient_id, r["row_uuid"]),
                "role": r["role"],
                "status": display_status(r, now),
                "invited_at": r["invited_at"],
                "expires_at": r["expires_at"],
                "accepted_at": r["accepted_at"],
                "access_expires_at": r.get("access_expires_at"),
                "allow_ai_connector": bool(r.get("is_ai_connector_allowed")),
                "last_used_at": r["last_used_at"],
                "resent_at": r["resent_at"],
                "revoked_at": r["revoked_at"],
            }
        )
    return out


def _owner_hash(owner_email: str | None) -> str | None:
    from oncofiles.secrets_keys import caller_email_hash

    return caller_email_hash(owner_email or "")


async def _audit(db, patient_id: str, action: str, owner_email: str | None, data: dict) -> None:
    """One ``activity_log`` row per grant / resend / revoke: codes, ids and a
    keyed caller hash only (never an address). Never raises."""
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="sharing",
                agent_id="dashboard",
                tool_name=f"sharing_{action}",
                input_summary=json.dumps(
                    {"caller_email_hash": _owner_hash(owner_email), **data}, sort_keys=True
                ),
                output_summary=json.dumps({"result": data.get("result", "ok")}),
                status="ok",
                tags=json.dumps(["sharing", action]),
            )
        )
    except Exception as exc:  # noqa: BLE001 - the action stands without the audit row
        logger.warning("sharing: audit write failed (%s)", type(exc).__name__)


def _lang(value) -> str:
    return "sk" if value == "sk" else "en"


def invitation_mail(lang: str, expires_at: str) -> tuple[str, str]:
    """(subject, plain text) of the invitation. No patient name, no inviter
    name or address, no token, no tracking parameter: only that someone
    invited this address to view records read-only, how to accept (sign in,
    then Accept: a sign-in alone never accepts, #1173), the plain dashboard
    link and the expiry day (maintainer rule: no patient data in e-mails;
    copy: unslop U-009)."""
    from oncofiles import mail_text, site_lang
    from oncofiles.lifecycle_mail import BRAND

    lang = _lang(lang)
    brand = BRAND[lang]
    url = site_lang.mail_dashboard_url(lang)
    day = mail_text.format_day(lang, expires_at)
    if lang == "sk":
        subject = "Pozvánka na prezeranie zdravotných záznamov (len na čítanie)"
        text = (
            "Dobrý deň,\n\n"
            f"niekto, kto používa {brand}, pozval túto e-mailovú adresu, aby mohla "
            "prezerať zdravotné záznamy jednej osoby, len na čítanie.\n\n"
            "Pozvánku prijmete tak, že sa prihlásite cez Google touto adresou a pri "
            "„Niekto s vami zdieľa záznamy“ kliknete na „Prijať“:\n"
            f"{url}\n\n"
            f"Pozvánka platí do {day}. Ak neviete, kto vás pozval, tento e-mail "
            "ignorujte: kým pozvánku neprijmete, nič sa nestane. Kto vás pozval, môže "
            "prístup kedykoľvek zrušiť.\n\n"
            f"{brand}\n"
        )
    else:
        subject = "Invitation to view health records (read-only)"
        text = (
            "Hello,\n\n"
            f"Someone who uses {brand} invited this e-mail address to view one "
            "person's health records, read-only.\n\n"
            "To accept, sign in with Google using this address and click Accept under "
            '"Someone shares records with you":\n'
            f"{url}\n\n"
            f"The invitation is valid until {day}. If you do not know who invited "
            "you, ignore this e-mail: nothing happens unless you accept. The person "
            "who invited you can remove the access at any time.\n\n"
            f"{brand}\n"
        )
    return subject, text


async def _send_invitation(address: str, lang: str, expires_at: str) -> bool:
    from oncofiles import mail_kit, mailer

    subject, text = invitation_mail(lang, expires_at)
    # the sender of the invitee's language: Zdravomat for Slovak (MAIL_FROM_SK),
    # Oncofiles otherwise (#1177)
    return await mailer.send_mail(
        [address],
        subject,
        text,
        html=mail_kit.plain_mail_html(_lang(lang), subject, text),
        tags=["sharing_invitation"],
        headers={"Auto-Submitted": "auto-generated"},
        sender=mailer.sender_for(_lang(lang)),
    )


def _refusal(code: str) -> dict:
    return {"ok": False, "code": code}


async def _reserve_mail(db, *, pid: str, kind: str, inviter: str, digest: str, now) -> bool | None:
    """Take one e-mail slot: ``None`` = refused (generic ``daily_limit``),
    else whether the mail may go.

    Refusing caps are all within the caller's own tenant (per patient, per
    inviter across their patients, per (inviter, address), per (patient,
    address)), so a refusal never tells anything about another tenant and no
    inviter can use up another's budget. The GLOBAL per-address cap never
    refuses: past it the invitation stands and only its mail is suppressed
    (logged with a code only; the inviter may resend later). ONE conditional
    ``INSERT … SELECT … WHERE``: atomic even across containers. Resends take
    slots of the same caps as first invitations."""
    mailed = await db.reserve_member_mail(
        patient_id=pid,
        kind=kind,
        invited_by_hash=inviter,
        email_hash=digest,
        now=_iso(now),
        since=_iso(now - timedelta(days=1)),
        max_per_patient=MAX_INVITES_PER_DAY,
        max_per_inviter=MAX_MAILS_PER_INVITER_DAY,
        max_per_inviter_address=MAX_MAILS_PER_INVITER_ADDRESS_DAY,
        max_per_patient_address=MAX_MAILS_PER_PATIENT_ADDRESS_DAY,
        max_global_address_mails=MAX_GLOBAL_MAILS_PER_ADDRESS_DAY,
    )
    if mailed is None:
        _count("capped")
    elif not mailed:
        _count("mail_deferred")
        logger.info("sharing: invitation mail deferred code=address_global_cap")
    return mailed


async def _deliver(db, pid, member_id, address, lang, expires_at, mailed: bool) -> str:
    """Send the invitation mail now, or leave it owed (``mail_deferred_at``):
    the global per-address budget was full, or the relay refused it. An
    attempted send always counts (``mail_attempts``) and keeps its slot: a
    refusal after DATA may still have been delivered. The ``inbound_queue``
    loop retries an owed mail (:func:`retry_deferred_mails`) at most
    ``MAX_MAIL_ATTEMPTS`` times in all, until the invitation expires. Returns
    ``sent`` | ``deferred`` for the server's own audit row only; the inviter
    always gets ``"queued"``."""
    if not mailed:
        await db.set_member_mail_deferred(member_id, patient_id=pid, deferred_at=_iso(_now()))
        return "deferred"
    ok = await _send_invitation(address, lang, expires_at)
    await db.note_member_mail_attempt(
        member_id, patient_id=pid, ok=ok, now=_iso(_now()), max_attempts=MAX_MAIL_ATTEMPTS
    )
    return "sent" if ok else "deferred"


# Sends attempted per invitation mail (the first send and the retries); then
# the loop gives up (mail_failed_at) until the inviter presses Resend.
MAX_MAIL_ATTEMPTS = 3

RETRY_BATCH = 20


async def retry_deferred_mails(db, *, limit: int = RETRY_BATCH) -> dict[str, int]:
    """One pass of the owed invitation mails (piggybacks on the
    ``inbound_queue`` lifespan loop, ``oncofiles.inbound_loop``).

    Per owed mail, all under the invite lock (so a revoke never interleaves):
    a conditional UPDATE that must hit exactly one row proves the invitation
    is still pending and unexpired; an unreadable address or an unconfigured
    relay stops there and consumes nothing; then ONE atomic reservation that
    succeeds only when the mail may go now (every cap and the global budget);
    then the send. Only a slot with no attempted mail (relay not configured,
    address unreadable) is released; an attempted send keeps its slot and
    counts toward ``MAX_MAIL_ATTEMPTS``, after which the loop stops for that
    invitation (``mail_failed_at``). Counts only; never raises."""
    from oncofiles import mailer

    out = {"retry_sent": 0, "retry_waiting": 0, "retry_failed": 0}
    if not available():
        return out
    try:
        rows = await db.deferred_member_mails(now=_iso(_now()), limit=limit)
    except Exception as exc:  # noqa: BLE001 - the loop goes on
        logger.warning("sharing: deferred mail lookup failed (%s)", type(exc).__name__)
        return out
    for row in rows:
        pid = row["patient_id"]
        member_id = int(row["id"])
        try:
            async with _invite_lock():
                now = _now()
                if not await db.claim_deferred_member(member_id, patient_id=pid, now=_iso(now)):
                    continue  # revoked, accepted or expired meanwhile
                slot = await db.reserve_member_mail(
                    patient_id=pid,
                    kind="retry",
                    invited_by_hash=row.get("invited_by_hash") or "unkeyed",
                    email_hash=row["email_hash"],
                    now=_iso(now),
                    since=_iso(now - timedelta(days=1)),
                    max_per_patient=MAX_INVITES_PER_DAY,
                    max_per_inviter=MAX_MAILS_PER_INVITER_DAY,
                    max_per_inviter_address=MAX_MAILS_PER_INVITER_ADDRESS_DAY,
                    max_per_patient_address=MAX_MAILS_PER_PATIENT_ADDRESS_DAY,
                    max_global_address_mails=MAX_GLOBAL_MAILS_PER_ADDRESS_DAY,
                    only_if_mailed=True,
                    with_id=True,
                )
                if slot is None:
                    out["retry_waiting"] += 1
                    continue
                slot_id, _ = slot
                # no mail can be attempted: give the slot back, count nothing
                address = open_email(row["email_enc"], pid, row["row_uuid"])
                if address is None or not mailer.is_configured():
                    await db.release_member_mail(slot_id, now=_iso(_now()))
                    out["retry_failed" if address is None else "retry_waiting"] += 1
                    continue
                # an attempted send keeps its slot and counts as an attempt,
                # success or failure (a refusal after DATA may have delivered)
                ok = await _send_invitation(
                    address, row.get("mail_lang") or "en", row["expires_at"]
                )
                await db.note_member_mail_attempt(
                    member_id,
                    patient_id=pid,
                    ok=ok,
                    now=_iso(_now()),
                    max_attempts=MAX_MAIL_ATTEMPTS,
                )
                if not ok:
                    out["retry_failed"] += 1
                    continue
                out["retry_sent"] += 1
            await _audit(db, pid, "mail_retry", None, {"member_id": member_id, "mail": "sent"})
        except Exception as exc:  # noqa: BLE001 - one row never stops the pass
            out["retry_failed"] += 1
            logger.warning("sharing: deferred mail retry failed (%s)", type(exc).__name__)
    if any(out.values()):
        logger.info("sharing: deferred mails %s", out)
    return out


def _inviter_key(owner_email: str | None) -> str:
    """The inviter's keyed hash; without a key every inviter shares one bucket
    (stricter, never looser)."""
    return _owner_hash(owner_email) or "unkeyed"


async def invite(
    db,
    *,
    patient,
    owner_email: str | None,
    invitee_email,
    role="viewer",
    lang="en",
    allow_ai_connector=False,
) -> dict:
    """Create a pending invitation and mail it. The caller (the route) has
    already checked that ``owner_email`` is this patient's caregiver.
    ``allow_ai_connector`` (#1217) counts only as the JSON boolean ``true``;
    anything else is the default off."""
    if not available():
        return _refusal("sharing_unavailable")
    if role not in INVITE_ROLES:
        return _refusal("role_not_supported")
    ai_allowed = allow_ai_connector is True
    address = valid_address(invitee_email)
    if address is None:
        return _refusal("invalid_email")
    from oncofiles.persistent_oauth import _email_matches_caregiver

    if _email_matches_caregiver(address, patient.caregiver_email):
        return _refusal("already_caregiver")
    digest = email_hash(address)
    if not digest:
        return _refusal("sharing_unavailable")
    pid = patient.patient_id
    inviter = _inviter_key(owner_email)
    # One process holds the one DB connection: the lock keeps the checks, the
    # slot and the insert of one invitation together (the slot itself is
    # atomic in SQL too, so even two containers cannot both pass a cap).
    async with _invite_lock():
        now = _now()
        if await db.live_patient_member_exists(patient_id=pid, email_hash=digest):
            return _refusal("already_invited")
        if await db.count_patient_members(patient_id=pid, live_only=True) >= (
            MAX_LIVE_MEMBERS_PER_PATIENT
        ):
            return _refusal("too_many_members")
        mailed = await _reserve_mail(
            db, pid=pid, kind="invite", inviter=inviter, digest=digest, now=now
        )
        if mailed is None:
            return _refusal("daily_limit")
        row_uuid = str(uuid.uuid4())
        expires_at = _iso(now + timedelta(days=INVITE_TTL_DAYS))
        member_id = await db.insert_patient_member(
            patient_id=pid,
            row_uuid=row_uuid,
            role=role,
            email_hash=digest,
            email_enc=seal_email(address, pid, row_uuid),
            invited_by_hash=_owner_hash(owner_email),
            invited_at=_iso(now),
            expires_at=expires_at,
            mail_lang=_lang(lang),
            ai_connector_allowed=ai_allowed,
        )
    if member_id is None:  # another container inserted the same address first
        return _refusal("already_invited")
    delivery = await _deliver(db, pid, member_id, address, lang, expires_at, mailed)
    _count("invited")
    await _audit(
        db,
        pid,
        "grant",
        owner_email,
        {"member_id": member_id, "role": role, "mail": delivery, "ai_connector": ai_allowed},
    )
    logger.info("sharing: invitation created patient=%s mail=%s", pid[:4], delivery)
    # The SAME answer whether the mail went now or is owed (no oracle).
    return {"ok": True, "member_id": member_id, "mail": "queued", "expires_at": expires_at}


async def resend(db, *, patient, owner_email: str | None, member_id, lang="en") -> dict:
    """Mail a pending (or expired) invitation again and renew its expiry.
    A resend takes a slot of the same 24-hour caps as an invitation."""
    if not available():
        return _refusal("sharing_unavailable")
    if not isinstance(member_id, int) or isinstance(member_id, bool):
        return _refusal("not_found")
    pid = patient.patient_id
    async with _invite_lock():
        row = await db.get_patient_member(member_id, patient_id=pid)
        if row is None:
            return _refusal("not_found")
        if row["status"] != "pending":
            return _refusal("not_pending")
        now = _now()
        last = row.get("resent_at") or row.get("invited_at")
        if last and str(last) > _iso(now - timedelta(seconds=RESEND_MIN_INTERVAL_S)):
            return _refusal("resend_too_soon")
        address = open_email(row["email_enc"], pid, row["row_uuid"])
        if address is None:
            return _refusal("not_found")
        mailed = await _reserve_mail(
            db,
            pid=pid,
            kind="resend",
            inviter=_inviter_key(owner_email),
            digest=row["email_hash"],
            now=now,
        )
        if mailed is None:
            return _refusal("daily_limit")
        expires_at = _iso(now + timedelta(days=INVITE_TTL_DAYS))
        if not await db.mark_patient_member_resent(
            member_id, patient_id=pid, resent_at=_iso(now), expires_at=expires_at
        ):
            return _refusal("not_pending")
    await db.set_member_mail_lang(member_id, patient_id=pid, lang=_lang(lang))
    delivery = await _deliver(db, pid, member_id, address, lang, expires_at, mailed)
    _count("resent")
    await _audit(db, pid, "resend", owner_email, {"member_id": member_id, "mail": delivery})
    return {"ok": True, "member_id": member_id, "mail": "queued", "expires_at": expires_at}


async def revoke(db, *, patient, owner_email: str | None, member_id) -> dict:
    """Revoke an invitation or an accepted access; takes effect at once."""
    if not available():
        return _refusal("sharing_unavailable")
    if not isinstance(member_id, int) or isinstance(member_id, bool):
        return _refusal("not_found")
    pid = patient.patient_id
    # the same lock as the mail retry: a revoke never interleaves with a send
    async with _invite_lock():
        row = await db.get_patient_member(member_id, patient_id=pid)
        if row is None:
            return _refusal("not_found")
        if row["status"] == "revoked":
            return {"ok": True, "member_id": member_id, "already": True}
        if not await db.revoke_patient_member(member_id, patient_id=pid, revoked_at=_iso(_now())):
            return {"ok": True, "member_id": member_id, "already": True}
    _touched.pop(member_id, None)
    _count("revoked")
    await _audit(db, pid, "revoke", owner_email, {"member_id": member_id})
    return {"ok": True, "member_id": member_id}


async def set_ai_connector(db, *, patient, owner_email: str | None, member_id, allowed) -> dict:
    """The owner allows or forbids the viewer's own AI connector (#1217) on a
    live invitation or access. ``allowed`` must be a JSON boolean. Takes
    effect on the viewer's next MCP call (grants are read per request)."""
    if not available():
        return _refusal("sharing_unavailable")
    if not isinstance(member_id, int) or isinstance(member_id, bool):
        return _refusal("not_found")
    if not isinstance(allowed, bool):
        return _refusal("bad_request")
    pid = patient.patient_id
    if not await db.set_member_ai_connector(member_id, patient_id=pid, allowed=allowed):
        return _refusal("not_found")
    _count("ai_connector_on" if allowed else "ai_connector_off")
    await _audit(
        db, pid, "ai_connector", owner_email, {"member_id": member_id, "ai_connector": allowed}
    )
    return {"ok": True, "member_id": member_id, "allow_ai_connector": allowed}


async def renew_access(db, *, patient, owner_email: str | None, member_id) -> dict:
    """The owner renews an accepted access for another :data:`ACCESS_TTL_DAYS`
    (#1219), also one that already ended. The Google-account binding stays."""
    if not available():
        return _refusal("sharing_unavailable")
    if not isinstance(member_id, int) or isinstance(member_id, bool):
        return _refusal("not_found")
    pid = patient.patient_id
    row = await db.get_patient_member(member_id, patient_id=pid)
    if row is None:
        return _refusal("not_found")
    if row["status"] != "accepted":
        return _refusal("not_accepted")
    ends = _iso(_now() + timedelta(days=ACCESS_TTL_DAYS))
    if not await db.renew_member_access(member_id, patient_id=pid, access_expires_at=ends):
        return _refusal("not_accepted")
    _count("renewed")
    await _audit(db, pid, "renew", owner_email, {"member_id": member_id})
    return {"ok": True, "member_id": member_id, "access_expires_at": ends}
