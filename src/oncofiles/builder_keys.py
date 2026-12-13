"""Builder keys ``ofk_live_`` / ``ofk_test_`` (#1386 stage 1).

A builder key lets a caregiver's own script or app (Claude Code, a cron job,
a small Python tool) read ONE patient over MCP without OAuth. Rules:

* **Shape** ``ofk_<kind>_<key_id>_<secret><checksum>``: ``kind`` = ``live`` |
  ``test``, ``key_id`` = 12 lower-case letters / digits (public, names the key
  in logs, audit rows and the panel), ``secret`` = 40 base62 characters
  (about 238 bits), ``checksum`` = 6 base62 characters of the CRC-32 of
  everything before it. A typo, a truncated paste or a key of the other kind
  is refused by ``parse`` without any DB call. The house accepts only
  ``live`` keys; ``test`` is reserved for the play cell and refused here
  before any lookup.
* **At rest** only a keyed HMAC (``secrets_keys.builder_key_hash_key``) in
  ``patient_tokens.token_hash``; the key is shown once, in the create answer
  (``no-store``), and never logged (``app_log.RedactFilter`` masks ``ofk_``).
* **Scope** ``read`` = ``sharing.VIEWER_TOOLS``: any other tool answers
  ``{"error": "key_scope_insufficient"}`` and runs not at all. **No key ever
  approves**: ``verify_fact``, ``unverify_fact``, ``correct_fact`` and
  ``confirm_lesion_link`` answer ``{"error": "human_approval_required"}``
  (``tool_refusal``; enforced in ``patient_middleware`` and again in the
  ``tools._helpers`` resolvers).
* **Life** 7, 30 or 90 days (never more, never "no expiry"); soft revoke
  (``revoked_at`` + ``is_active = 0``), checked on every request; a key of a
  caregiver who is no longer one of the patient's caregivers is refused;
  ``last_used_at`` written at most once an hour.
* Revoked, expired, unknown, malformed, test, former-caregiver key and the
  feature switched off all end in ``authenticate`` returning None, so
  ``verify_token`` returns None and the caller gets FastMCP's one 401.
* Off by default: ``BUILDER_KEYS_ENABLED=true`` (runtime env) AND a key hash
  key (``BUILDER_KEY_SECRET`` or ``HOLDING_STORE_SECRET``). While off, the
  dashboard routes are the unknown-path 404 and no key is accepted.

``onco_*`` patient tokens are frozen as legacy: they keep working exactly as
before, the panel lists them with Revoke, the panel never mints one.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

ENABLED_ENV = "BUILDER_KEYS_ENABLED"
FAMILY_PREFIX = "ofk_"
LIVE = "live"
TEST = "test"
KINDS = (LIVE, TEST)
SCOPE_READ = "read"
SCOPES = (SCOPE_READ,)

KEY_ID_LEN = 12
SECRET_LEN = 40
CHECKSUM_LEN = 6
_KEY_ID_ALPHABET = "abcdefghijkmnpqrstuvwxyz23456789"  # no 0/o/1/l confusion
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_KEY_RE = re.compile(
    rf"^ofk_(live|test)_([a-z0-9]{{{KEY_ID_LEN}}})_"
    rf"([A-Za-z0-9]{{{SECRET_LEN}}})([A-Za-z0-9]{{{CHECKSUM_LEN}}})$"
)
_KEY_ID_RE = re.compile(rf"^[a-z0-9]{{{KEY_ID_LEN}}}$")

EXPIRY_DAYS = (7, 30, 90)
DEFAULT_EXPIRY_DAYS = 30
MAX_EXPIRY_DAYS = max(EXPIRY_DAYS)
LABEL_MAX = 40
MAX_LIVE_KEYS_PER_PATIENT = 10
MAX_CREATES_PER_DAY = 10
LAST_USED_INTERVAL_S = 3600

# No key ever approves (#1386 HUMAN_ONLY): a person confirms in the dashboard.
HUMAN_APPROVAL_TOOLS: frozenset[str] = frozenset(
    {"verify_fact", "unverify_fact", "correct_fact", "confirm_lesion_link"}
)
KEY_SCOPE_INSUFFICIENT = "key_scope_insufficient"
HUMAN_APPROVAL_REQUIRED = "human_approval_required"

STATUS_BY_CODE = {
    "builder_keys_unavailable": 503,
    "invalid_expiry": 400,
    "invalid_scope": 400,
    "invalid_label": 400,
    "too_many_keys": 409,
    "daily_limit": 429,
    "not_found": 404,
}

_counters: dict[str, int] = {}
_last_used_noted: dict[str, float] = {}


@dataclass(frozen=True)
class BuilderKey:
    """The verified key of the current request (never the secret)."""

    key_id: str
    patient_id: str
    scope: str
    row_id: int


def _count(name: str) -> None:
    _counters[name] = _counters.get(name, 0) + 1


def counters() -> dict[str, int]:
    return dict(_counters)


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip().lower() == "true"


def available() -> bool:
    if not enabled():
        return False
    from oncofiles.secrets_keys import builder_key_secret_set

    return builder_key_secret_set()


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value) -> datetime | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


# ── shape ────────────────────────────────────────────────────────────────


def _base62(n: int, width: int) -> str:
    out = []
    for _ in range(width):
        n, r = divmod(n, 62)
        out.append(_BASE62[r])
    return "".join(reversed(out))


def checksum(body: str) -> str:
    """6 base62 characters of the CRC-32 of ``body`` (prefix + id + secret)."""
    return _base62(zlib.crc32(body.encode()) & 0xFFFFFFFF, CHECKSUM_LEN)


def mint(kind: str = LIVE) -> tuple[str, str]:
    """A new ``(key, key_id)``; nothing is stored here."""
    if kind not in KINDS:
        raise ValueError("unknown key kind")
    key_id = "".join(secrets.choice(_KEY_ID_ALPHABET) for _ in range(KEY_ID_LEN))
    secret = "".join(secrets.choice(_BASE62) for _ in range(SECRET_LEN))
    body = f"{FAMILY_PREFIX}{kind}_{key_id}_{secret}"
    return body + checksum(body), key_id


def parse(token) -> tuple[str, str] | None:
    """``(kind, key_id)`` of a well-formed key with a valid checksum, else None.

    Pure: no DB, no secret, never raises."""
    if not isinstance(token, str):
        return None
    m = _KEY_RE.match(token)
    if not m:
        return None
    kind, key_id, secret, check = m.groups()
    body = f"{FAMILY_PREFIX}{kind}_{key_id}_{secret}"
    if not hmac.compare_digest(checksum(body), check):
        return None
    return kind, key_id


def looks_like_builder_key(token) -> bool:
    """Anything in the ``ofk_`` family goes to the builder key path only."""
    return isinstance(token, str) and token.startswith(FAMILY_PREFIX)


def key_hash(token: str) -> str | None:
    """Keyed hash of a key, or None when no hash key is available (never raises)."""
    try:
        from oncofiles.secrets_keys import builder_key_hash_key

        k = builder_key_hash_key()
    except Exception:  # noqa: BLE001 - no key material = no key accepted
        return None
    return hmac.new(k, token.encode(), hashlib.sha256).hexdigest()


# ── caregiver identity ───────────────────────────────────────────────────


def owner_hash(email: str | None) -> str | None:
    """Keyed caller hash of the CANONICAL address (Gmail variants are one person)."""
    from oncofiles.email_identity import canonical_email
    from oncofiles.secrets_keys import caller_email_hash

    return caller_email_hash(canonical_email(email or ""))


def creator_is_caregiver(created_by_hash: str | None, caregiver_email: str | None) -> bool:
    """True while the key's creator is still listed as a caregiver."""
    if not created_by_hash or not caregiver_email:
        return False
    for addr in str(caregiver_email).split(","):
        h = owner_hash(addr)
        if h and hmac.compare_digest(h, created_by_hash):
            return True
    return False


# ── authentication (the one verify path, called by verify_token) ─────────


async def authenticate(db, token: str) -> BuilderKey | None:
    """The key's identity, or None for every refusal (one 401 for all).

    Order: switch, shape + checksum + kind (no DB), hash, one row lookup by
    key id, constant-time hash compare, active / revoked / expired, patient
    active, creator still a caregiver. Logs a reason code only."""
    if not available():
        _count("refused_off")
        return None
    parsed = parse(token)
    if parsed is None:
        _count("refused_shape")
        return None
    kind, key_id = parsed
    if kind != LIVE:
        _count("refused_test_key")
        return None
    digest = key_hash(token)
    if digest is None:
        _count("refused_no_secret")
        return None
    try:
        row = await db.get_builder_key_auth_row(key_id)
    except Exception as exc:  # noqa: BLE001 - a lookup failure is a refusal
        logger.warning("builder_keys: lookup failed (%s)", type(exc).__name__)
        return None
    if row is None or not hmac.compare_digest(str(row.get("token_hash") or ""), digest):
        _count("refused_unknown")
        return None
    now = _now()
    expires = _parse_iso(row.get("expires_at"))
    if (
        not row.get("is_active")
        or row.get("revoked_at")
        or row.get("key_kind") != LIVE
        or expires is None
        or expires <= now
        or not row.get("patient_active")
    ):
        _count("refused_inactive")
        return None
    if not creator_is_caregiver(row.get("created_by_hash"), row.get("caregiver_email")):
        _count("refused_former_caregiver")
        return None
    await _note_used(db, key_id, row, now)
    _count("accepted")
    return BuilderKey(
        key_id=key_id,
        patient_id=str(row["patient_id"]),
        scope=str(row.get("scope") or SCOPE_READ),
        row_id=int(row["id"]),
    )


async def _note_used(db, key_id: str, row: dict, now: datetime) -> None:
    """``last_used_at`` at most once an hour (memory first, then a conditional UPDATE)."""
    ts = now.timestamp()
    if ts - _last_used_noted.get(key_id, 0.0) < LAST_USED_INTERVAL_S:
        return
    last = _parse_iso(row.get("last_used_at"))
    if last is not None and (now - last).total_seconds() < LAST_USED_INTERVAL_S:
        _last_used_noted[key_id] = last.timestamp()
        return
    _last_used_noted[key_id] = ts
    try:
        await db.touch_builder_key(
            key_id, used_at=_iso(now), cutoff=_iso(now - timedelta(seconds=LAST_USED_INTERVAL_S))
        )
    except Exception as exc:  # noqa: BLE001 - never block a call on the counter
        logger.debug("builder_keys: last-used update skipped (%s)", type(exc).__name__)


# ── scope ────────────────────────────────────────────────────────────────


def tool_refusal(key: BuilderKey | None, tool: str) -> str | None:
    """The refusal code for ``tool`` under ``key``, or None when allowed."""
    if key is None:
        return None
    if tool in HUMAN_APPROVAL_TOOLS:
        return HUMAN_APPROVAL_REQUIRED
    from oncofiles.sharing import VIEWER_TOOLS

    if key.scope == SCOPE_READ and tool in VIEWER_TOOLS:
        return None
    return KEY_SCOPE_INSUFFICIENT


def refusal_payload(code: str) -> str:
    """The tool answer of a refused call (JSON text)."""
    if code == HUMAN_APPROVAL_REQUIRED:
        message = "A builder key never approves. A person confirms this in the Oncofiles dashboard."
    else:
        message = "This builder key is read-only; this tool is not in its scope."
    return json.dumps({"error": code, "message": message})


# ── dashboard: create / list / revoke (owner only, routes in server.py) ──


def _valid_expiry(expiry_days) -> bool:
    return (
        isinstance(expiry_days, int)
        and not isinstance(expiry_days, bool)
        and expiry_days in EXPIRY_DAYS
    )


def _refusal(code: str) -> dict:
    return {"ok": False, "code": code}


def _clean_label(raw) -> str | None:
    """A short plain label ('' / None = none). Control characters refused."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        return None
    label = " ".join(raw.split())
    if len(label) > LABEL_MAX or any(not c.isprintable() for c in label):
        return None
    return label


async def _audit(
    db, patient_id: str, action: str, owner_email: str | None, data: dict, key_id: str | None
) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="builder_keys",
                agent_id="dashboard",
                tool_name=f"builder_key_{action}",
                input_summary=json.dumps(
                    {"caller_email_hash": owner_hash(owner_email), **data}, sort_keys=True
                ),
                output_summary=json.dumps({"result": "ok"}),
                status="ok",
                tags=json.dumps(["builder_keys", action]),
                key_id=key_id,
            )
        )
    except Exception as exc:  # noqa: BLE001 - the action stands without the audit row
        logger.warning("builder_keys: audit write failed (%s)", type(exc).__name__)


def display_status(row: dict, now: datetime | None = None) -> str:
    now = now or _now()
    if row.get("revoked_at") or not row.get("is_active"):
        return "revoked"
    expires = _parse_iso(row.get("expires_at"))
    if expires is None or expires <= now:
        return "expired"
    return "active"


async def create(
    db,
    *,
    patient,
    owner_email: str | None,
    expiry_days=DEFAULT_EXPIRY_DAYS,
    scope=SCOPE_READ,
    label=None,
) -> dict:
    """Create a key; the ONLY place it exists in clear is this answer."""
    if not available():
        return _refusal("builder_keys_unavailable")
    if not _valid_expiry(expiry_days):
        return _refusal("invalid_expiry")
    if scope not in SCOPES:
        return _refusal("invalid_scope")
    clean = _clean_label(label)
    if clean is None:
        return _refusal("invalid_label")
    created_by = owner_hash(owner_email)
    if not created_by:
        return _refusal("builder_keys_unavailable")
    pid = patient.patient_id
    now = _now()
    if await db.count_builder_keys(patient_id=pid, live_at=_iso(now)) >= MAX_LIVE_KEYS_PER_PATIENT:
        return _refusal("too_many_keys")
    if (
        await db.count_builder_keys(patient_id=pid, created_since=_iso(now - timedelta(days=1)))
        >= MAX_CREATES_PER_DAY
    ):
        return _refusal("daily_limit")
    key, key_id = mint(LIVE)
    digest = key_hash(key)
    if digest is None:
        return _refusal("builder_keys_unavailable")
    expires_at = _iso(now + timedelta(days=int(expiry_days)))
    row_id = await db.insert_builder_key(
        patient_id=pid,
        token_hash=digest,
        label=clean,
        key_id=key_id,
        key_kind=LIVE,
        scope=scope,
        created_at=_iso(now),
        expires_at=expires_at,
        created_by_hash=created_by,
    )
    _count("created")
    await _audit(
        db,
        pid,
        "create",
        owner_email,
        {"key_id": key_id, "scope": scope, "expiry_days": expiry_days, "row_id": row_id},
        key_id,
    )
    logger.info("builder_keys: created patient=%s", pid[:4])
    return {
        "ok": True,
        "key": key,
        "key_id": key_id,
        "scope": scope,
        "expires_at": expires_at,
    }


async def list_keys(db, patient_id: str) -> list[dict]:
    """The owner's view: never the key or its hash."""
    now = _now()
    out = []
    for r in await db.list_builder_keys(patient_id=patient_id):
        out.append(
            {
                "key_id": r["key_id"],
                "label": r["label"] or "",
                "scope": r["scope"] or SCOPE_READ,
                "status": display_status(r, now),
                "created_at": r["created_at"],
                "expires_at": r["expires_at"],
                "last_used_at": r["last_used_at"],
                "revoked_at": r["revoked_at"],
            }
        )
    return out


async def list_legacy(db, patient_id: str) -> list[dict]:
    """The patient's ``onco_*`` tokens (id, label, created, active); never a hash."""
    return [
        {
            "id": int(r["id"]),
            "label": r["label"] or "",
            "created_at": r["created_at"],
            "status": "active" if r["is_active"] else "revoked",
        }
        for r in await db.list_legacy_patient_tokens(patient_id=patient_id)
    ]


async def revoke(db, *, patient, owner_email: str | None, key_id) -> dict:
    if not available():
        return _refusal("builder_keys_unavailable")
    if not isinstance(key_id, str) or not _KEY_ID_RE.match(key_id):
        return _refusal("not_found")
    pid = patient.patient_id
    row = await db.get_builder_key(key_id, patient_id=pid)
    if row is None:
        return _refusal("not_found")
    if row.get("revoked_at") or not row.get("is_active"):
        return {"ok": True, "key_id": key_id, "already": True}
    await db.revoke_builder_key(key_id, patient_id=pid, revoked_at=_iso(_now()))
    _last_used_noted.pop(key_id, None)
    _count("revoked")
    await _audit(db, pid, "revoke", owner_email, {"key_id": key_id}, key_id)
    logger.info("builder_keys: revoked patient=%s", pid[:4])
    return {"ok": True, "key_id": key_id}


async def revoke_legacy(db, *, patient, owner_email: str | None, token_id) -> dict:
    """Soft-revoke one ``onco_*`` token of this patient (``is_active = 0``)."""
    if not available():
        return _refusal("builder_keys_unavailable")
    if not isinstance(token_id, int) or isinstance(token_id, bool):
        return _refusal("not_found")
    pid = patient.patient_id
    result = await db.revoke_legacy_patient_token(token_id, patient_id=pid)
    if result is None:
        return _refusal("not_found")
    if result is False:
        return {"ok": True, "token_id": token_id, "already": True}
    _count("legacy_revoked")
    await _audit(db, pid, "revoke_legacy", owner_email, {"token_id": token_id}, None)
    logger.info("builder_keys: legacy revoked patient=%s", pid[:4])
    return {"ok": True, "token_id": token_id}
