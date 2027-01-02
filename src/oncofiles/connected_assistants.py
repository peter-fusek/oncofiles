"""Connected assistants: the MCP OAuth grants of a signed-in account (#1557).

A *grant* is one consented connection of an AI assistant (Claude.ai, ChatGPT,
Claude Code, ...) to a Google account, made at ``/authorize/consent``. Its
access / refresh pair rotates on every refresh; the rows of one grant share
``mcp_oauth_tokens.grant_uuid`` (migration 145), the opaque grant id the
dashboard shows. Nothing here ever returns, logs or stores a token or a
digest.

- :func:`list_grants`: the account's live grants (client kind from the
  registered redirect URIs, the client name *as supplied by the app*,
  connected at, last used at, whether a missing last use is only
  unknown (connected before migration 145 started tracking it), scopes).
- :func:`revoke_grant` / :func:`revoke_all`: soft revoke. Every row of the
  grant gets ``revoked_at``; a revoked row never verifies, never refreshes and
  is not restored at startup (``persistent_oauth``). Rows are marked, never
  deleted here: credential cleanup by expiry stays the existing
  ``oauth_token_cleanup`` job.
- :func:`revoke_for_erased_accounts`: after ``erase_patient``, an account
  that no longer has any record loses its grants.
- The new-grant notice e-mail (:func:`send_due_grant_notices`, run by the
  ``inbound_queue`` lifespan loop, never from the OAuth endpoints), behind
  the runtime flag ``OAUTH_GRANT_NOTICE_ENABLED`` (exact ``true``, default
  off): plain text, the account's language, no patient data, the plain
  dashboard link, tag ``oauth_grant_notice``, once per grant
  (``notice_sent_at`` is claimed by a conditional UPDATE before the send and
  released when the relay refuses, so the next pass retries).

Logs carry codes and counts only, never an address or a grant id.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime

from oncofiles import account_erasure
from oncofiles.persistent_oauth import (
    _email_matches_caregiver,
    account_revocation_hash,
    client_kind_for_redirects,
    iso_now,
    new_grant_uuid,
)

logger = logging.getLogger(__name__)

NOTICE_TAG = "oauth_grant_notice"
MAX_GRANTS_LISTED = 100

_ROW_COLUMNS = (
    "token, token_type, client_id, scopes_json, expires_at, linked_token, user_email, "
    "grant_uuid, granted_at, last_used_at, created_at"
)


def is_grant_id(value: object) -> bool:
    """True for a canonical (lower-case, hyphenated) UUID string."""
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _live(row, now: float) -> bool:
    exp = row["expires_at"]
    return exp is None or exp > now


async def _account_rows(db, email: str) -> list[dict]:
    """Unrevoked token rows bound to ``email`` (case-insensitive; Gmail by its
    canonical form, the same rule as the caregiver match)."""
    if not email or not email.strip():
        return []
    async with db.db.execute(
        f"SELECT {_ROW_COLUMNS} FROM mcp_oauth_tokens "
        "WHERE user_email IS NOT NULL AND revoked_at IS NULL"
    ) as cursor:
        rows = [dict(r) for r in await cursor.fetchall()]
    return [r for r in rows if _email_matches_caregiver(email, r["user_email"])]


async def _assign_missing_grant_ids(db, rows: list[dict]) -> bool:
    """Give rows written before migration 145 a grant id (one per refresh row
    and the access rows linked to it; a lone access row is its own grant).
    Returns True when anything was written."""
    legacy = [r for r in rows if not r["grant_uuid"]]
    if not legacy:
        return False
    done: set[str] = set()
    for r in sorted(legacy, key=lambda r: r["token_type"] != "refresh"):
        if r["token"] in done:
            continue
        keys = {r["token"]}
        if r["linked_token"]:
            keys.add(r["linked_token"])
        if r["token_type"] == "refresh":
            keys |= {x["token"] for x in legacy if x["linked_token"] == r["token"]}
        keys -= done
        marks = ",".join("?" * len(keys))
        await db.db.execute(
            f"UPDATE mcp_oauth_tokens SET grant_uuid = ? WHERE grant_uuid IS NULL "
            f"AND token IN ({marks})",
            (new_grant_uuid(), *sorted(keys)),
        )
        done |= keys
    await db.db.commit()
    return True


async def _client_info(db, client_ids: set[str]) -> dict[str, dict]:
    if not client_ids:
        return {}
    marks = ",".join("?" * len(client_ids))
    async with db.db.execute(
        f"SELECT client_id, client_info_json FROM mcp_oauth_clients WHERE client_id IN ({marks})",
        tuple(sorted(client_ids)),
    ) as cursor:
        rows = await cursor.fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        try:
            info = json.loads(r["client_info_json"])
        except (TypeError, ValueError):
            info = {}
        out[r["client_id"]] = info if isinstance(info, dict) else {}
    return out


def _supplied_name(info: dict) -> str | None:
    name = info.get("client_name")
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip()[:64]


async def _grants(db, email: str) -> dict[str, list[dict]]:
    rows = await _account_rows(db, email)
    if await _assign_missing_grant_ids(db, rows):
        rows = await _account_rows(db, email)
    by_grant: dict[str, list[dict]] = {}
    for r in rows:
        if r["grant_uuid"]:
            by_grant.setdefault(r["grant_uuid"], []).append(r)
    return by_grant


TRACKING_MIGRATION = "145_mcp_oauth_grants"


def _instant(value: object) -> datetime | None:
    """An ISO-8601 instant, or SQLite's ``YYYY-MM-DD HH:MM:SS`` (UTC)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _tracking_start(db) -> datetime | None:
    """When ``last_used_at`` started to be recorded (migration 145 applied)."""
    try:
        async with db.db.execute(
            "SELECT applied_at FROM schema_migrations WHERE version = ?",
            (TRACKING_MIGRATION,),
        ) as cursor:
            row = await cursor.fetchone()
    except Exception as exc:  # no tracking table: nothing to say
        logger.debug("tracking start unavailable (%s)", type(exc).__name__)
        return None
    return _instant(row["applied_at"]) if row else None


def _last_use_known(connected_at: object, last_used_at: object, start: datetime | None) -> bool:
    """False only for a grant never seen in use that was connected before
    tracking started: it may well have been used, we just cannot tell."""
    if last_used_at or start is None:
        return True
    connected = _instant(connected_at)
    return connected is None or connected >= start


async def list_grants(db, email: str) -> list[dict]:
    """The account's live grants, newest first (see the module docstring)."""
    now = time.time()
    by_grant = await _grants(db, email)
    tracking_start = await _tracking_start(db)
    live = {g: rs for g, rs in by_grant.items() if any(_live(r, now) for r in rs)}
    clients = await _client_info(db, {r["client_id"] for rs in live.values() for r in rs})
    out = []
    for grant_id, rs in live.items():
        refresh = next((r for r in rs if r["token_type"] == "refresh"), rs[0])
        info = clients.get(refresh["client_id"], {})
        try:
            scopes = json.loads(refresh["scopes_json"] or "[]")
        except (TypeError, ValueError):
            scopes = []
        used = [r["last_used_at"] for r in rs if r["last_used_at"]]
        connected_at = min((r["granted_at"] or r["created_at"]) for r in rs)
        last_used_at = max(used) if used else None
        out.append(
            {
                "grant_id": grant_id,
                "client_kind": client_kind_for_redirects(info.get("redirect_uris")),
                "client_name": _supplied_name(info),
                "client_name_source": "supplied_by_app",
                "connected_at": connected_at,
                "last_used_at": last_used_at,
                # False: connected before last use was tracked, never seen since.
                "last_used_known": _last_use_known(connected_at, last_used_at, tracking_start),
                "scopes": [s for s in scopes if isinstance(s, str)],
            }
        )
    out.sort(key=lambda g: g["connected_at"] or "", reverse=True)
    return out[:MAX_GRANTS_LISTED]


async def _mark_revoked(db, grant_ids: list[str], *, account: str | None = None) -> int:
    """Record the revocation durably, then mark EVERY row of the grants.

    First the tombstones (``mcp_oauth_revocations``): one per grant id and,
    with ``account``, an account marker "every grant made at or before now".
    Token verification and refresh check them, so a pair a concurrent refresh
    writes later (same grant id, or an older grant of the account) is refused
    whatever the order. Then the rows of the grants get ``revoked_at`` (by
    grant id, not only the digests seen now)."""
    stamp = iso_now()
    marker = account_revocation_hash(account) if account else None
    if marker:
        await db.db.execute(
            "INSERT INTO mcp_oauth_revocations (account_hash, revoked_at) VALUES (?, ?)",
            (marker, stamp),
        )
    for grant_id in grant_ids:
        await db.db.execute(
            "INSERT INTO mcp_oauth_revocations (grant_uuid, revoked_at) VALUES (?, ?)",
            (grant_id, stamp),
        )
    await db.db.commit()
    if not grant_ids:
        return 0
    revoked = 0
    for start in range(0, len(grant_ids), 200):
        chunk = grant_ids[start : start + 200]
        marks = ",".join("?" * len(chunk))
        async with db.db.execute(
            f"UPDATE mcp_oauth_tokens SET revoked_at = ? WHERE revoked_at IS NULL "
            f"AND grant_uuid IN ({marks})",
            (stamp, *chunk),
        ) as cursor:
            revoked += cursor.rowcount
    await db.db.commit()
    return revoked


async def _grant_keys(db, grant_ids: list[str]) -> list[str]:
    """Every token digest of the grants (for the in-memory forget)."""
    keys: list[str] = []
    for start in range(0, len(grant_ids), 200):
        chunk = grant_ids[start : start + 200]
        marks = ",".join("?" * len(chunk))
        async with db.db.execute(
            f"SELECT token FROM mcp_oauth_tokens WHERE grant_uuid IN ({marks})", tuple(chunk)
        ) as cursor:
            keys += [r[0] for r in await cursor.fetchall()]
    return keys


def forget_in_memory(provider, keys: list[str]) -> None:
    """Drop the revoked digests from the running provider's memory (the DB
    mark alone already refuses them; this only frees memory at once)."""
    forget = getattr(provider, "forget_tokens", None)
    if callable(forget) and keys:
        try:
            forget(keys)
        except Exception as exc:  # noqa: BLE001 - the DB mark is authoritative
            logger.warning("connected assistants: in-memory forget failed (%s)", type(exc).__name__)


async def revoke_grant(db, email: str, grant_id: str, *, provider=None) -> dict:
    """Revoke ONE grant of the account. ``{"status": "revoked", "rows": n}``
    or ``{"status": "not_found"}`` (unknown, malformed, another account's or
    already revoked: one answer)."""
    if not is_grant_id(grant_id):
        return {"status": "not_found"}
    if not (await _grants(db, email)).get(grant_id):
        return {"status": "not_found"}
    n = await _mark_revoked(db, [grant_id])
    forget_in_memory(provider, await _grant_keys(db, [grant_id]))
    logger.info("connected assistants: grant revoked, rows=%d", n)
    return {"status": "revoked", "grants": 1, "rows": n}


async def live_grants(db, email: str) -> dict[str, list[dict]]:
    """Grant id → its token rows, the account's live grants only."""
    now = time.time()
    return {g: rs for g, rs in (await _grants(db, email)).items() if any(_live(r, now) for r in rs)}


async def revoke_grants(db, grant_ids: list[str], *, provider=None) -> None:
    """Revoke grants the server itself chose (``grant_limits``)."""
    await _mark_revoked(db, grant_ids)
    forget_in_memory(provider, await _grant_keys(db, grant_ids))


async def revoke_reused_grant(db, grant_id: str, *, provider=None) -> None:
    """Revoke a grant whose exchanged refresh token came back (#1618,
    ``refresh_reuse``): decided by the server, so no account is checked."""
    await _mark_revoked(db, [grant_id])
    forget_in_memory(provider, await _grant_keys(db, [grant_id]))


async def revoke_all(db, email: str, *, provider=None) -> dict:
    """Revoke every grant of the account ("sign out all assistants")."""
    by_grant = await _grants(db, email)
    ids = list(by_grant)
    n = await _mark_revoked(db, ids, account=email)
    forget_in_memory(provider, await _grant_keys(db, ids))
    logger.info("connected assistants: all grants revoked, grants=%d rows=%d", len(by_grant), n)
    return {"status": "revoked", "grants": len(by_grant), "rows": n}


async def revoke_for_erased_accounts(db, caregiver_email: str | None, *, provider=None) -> dict:
    """After an erasure: every caregiver address of the erased record that now
    has no record left (active or archived) loses all its grants. Never
    raises; counts only."""
    out = {"accounts": 0, "grants": 0}
    try:
        for address in await account_erasure.accounts_without_record(db, caregiver_email):
            res = await revoke_all(db, address, provider=provider)
            if res["grants"]:
                out["accounts"] += 1
                out["grants"] += res["grants"]
    except Exception as exc:  # noqa: BLE001 - the erasure is already committed
        logger.warning("connected assistants: erasure revoke failed (%s)", type(exc).__name__)
        out["error"] = "revoke_failed"
    return out


# ── new-grant notice ─────────────────────────────────────────────────────

_KIND_LABELS = {
    "sk": {
        "claude": "Claude",
        "chatgpt": "ChatGPT",
        "loopback": "aplikácia vo vašom počítači",
        "other": "iná aplikácia",
    },
    "en": {
        "claude": "Claude",
        "chatgpt": "ChatGPT",
        "loopback": "an app on your computer",
        "other": "another app",
    },
}

# A notice is owed only for grants this recent (so enabling the flag later
# never mails old grants), at most this many per loop pass.
NOTICE_MAX_AGE_S = 24 * 3600
NOTICE_BATCH = 20
# Failed sends in a row per address digest (this process only): an address that
# keeps failing goes behind everybody else (#1618).
_notice_failures: dict[str, int] = {}


def _address_key(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()


def notice_enabled() -> bool:
    return os.environ.get("OAUTH_GRANT_NOTICE_ENABLED", "").strip() == "true"


def dashboard_link(lang: str) -> str:
    """The Connected assistants card in the mail's language (U-012, U-072)."""
    from oncofiles import site_lang

    return site_lang.mail_dashboard_url("sk" if lang == "sk" else "en", "assistants-card")


def notice_text(lang: str, client_kind: str, granted_at: str) -> tuple[str, str]:
    """(subject, plain text) of the notice in ONE language. No patient data,
    no client-supplied name, no token: the kind, the day, where to remove the
    access (card and button by name, U-127 / B9) and the link."""
    from oncofiles import mail_text

    lang = "sk" if lang == "sk" else "en"
    labels = _KIND_LABELS[lang]
    kind = labels.get(client_kind, labels["other"])
    try:
        day = datetime.strptime(granted_at[:10], "%Y-%m-%d").replace(tzinfo=UTC)
    except (TypeError, ValueError):
        day = datetime.now(UTC)
    when = mail_text.format_day(lang, day)
    link = dashboard_link(lang)
    if lang == "sk":
        return (
            "Nové pripojenie k vašim záznamom",
            f"Dňa {when} bolo k vašim záznamom v Zdravomate pripojené: {kind}.\n\n"
            "Neboli ste to vy? V Zdravomate v časti „Pripojení asistenti“ kliknite na "
            f"„Zrušiť prístup“: {link}\n\n"
            "Zdravomat\n",
        )
    return (
        "New connection to your records",
        f"On {when}, {kind} was connected to your Oncofiles records.\n\n"
        'Not you? In the dashboard, under "Connected assistants", click "Remove access": '
        f"{link}\n\n"
        "Oncofiles\n",
    )


async def send_due_grant_notices(db, *, limit: int = NOTICE_BATCH) -> dict[str, int]:
    """Send the notices still owed (run by the ``inbound_queue`` lifespan
    loop, never from the OAuth endpoints): grants made within
    ``NOTICE_MAX_AGE_S`` that are bound to an account, not revoked and not yet
    announced. Rows from before migration 145 (no ``granted_at``) are never
    announced, and turning the flag on never mails old grants. Counts only."""
    from oncofiles import mailer

    out = {"sent": 0, "failed": 0}
    if not notice_enabled():
        return out
    cutoff = iso_now(time.time() - NOTICE_MAX_AGE_S)
    try:
        async with db.db.execute(
            "SELECT grant_uuid, MIN(granted_at) AS g, MIN(user_email) FROM mcp_oauth_tokens "
            "WHERE grant_uuid IS NOT NULL AND notice_sent_at IS NULL AND revoked_at IS NULL "
            "AND user_email IS NOT NULL AND granted_at IS NOT NULL AND granted_at >= ? "
            "GROUP BY grant_uuid ORDER BY g",
            (cutoff,),
        ) as cursor:
            owed = [(r[0], r[2]) for r in await cursor.fetchall()]
    except Exception as exc:  # noqa: BLE001 - next pass tries again
        logger.warning("connected assistants: notice scan failed (%s)", type(exc).__name__)
        return out
    keys = {_address_key(address) for _grant, address in owed}
    for gone in [k for k in _notice_failures if k not in keys]:
        del _notice_failures[gone]
    owed.sort(key=lambda row: _notice_failures.get(_address_key(row[1]), 0))  # stable: oldest first
    tried = 0
    failed_now: set[str] = set()
    for grant_uuid, address in owed:
        if tried >= limit:
            break
        # #1618: one account never holds back everybody else's notices: not
        # after its day's limit, and not after a failure in this pass
        key = _address_key(address)
        if key in failed_now or mailer.security_notice_capped(address):
            continue
        tried += 1
        code = await send_grant_notice(db, grant_uuid)
        if code == "sent":
            out["sent"] += 1
            _notice_failures.pop(key, None)
        elif code in ("send_failed", "failed"):
            out["failed"] += 1
            failed_now.add(key)
            _notice_failures[key] = _notice_failures.get(key, 0) + 1
    return out


async def send_grant_notice(db, grant_uuid: str) -> str:
    """Send the notice of one grant, at most once. Returns a code:
    ``disabled`` | ``already`` | ``no_account`` | ``sent`` | ``send_failed`` |
    ``failed``. Never raises."""
    if not notice_enabled():
        return "disabled"
    from oncofiles import account_prefs, mailer

    try:
        stamp = iso_now()
        async with db.db.execute(
            "UPDATE mcp_oauth_tokens SET notice_sent_at = ? WHERE grant_uuid = ? "
            "AND notice_sent_at IS NULL AND revoked_at IS NULL AND user_email IS NOT NULL",
            (stamp, grant_uuid),
        ) as cursor:
            claimed = cursor.rowcount
        await db.db.commit()
        if not claimed:
            return "already"
        async with db.db.execute(
            "SELECT user_email, client_id, granted_at, created_at FROM mcp_oauth_tokens "
            "WHERE grant_uuid = ? AND user_email IS NOT NULL LIMIT 1",
            (grant_uuid,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return "no_account"
        info = (await _client_info(db, {row["client_id"]})).get(row["client_id"], {})
        kind = client_kind_for_redirects(info.get("redirect_uris"))
        lang = await account_prefs.mail_lang(db, row["user_email"])
        sender = mailer.sender_for(lang)
        subject, text = notice_text(sender.lang, kind, row["granted_at"] or row["created_at"])
        from oncofiles import mail_kit

        ok = await mailer.send_mail(
            [row["user_email"]],
            subject,
            text,
            # the same words in the look of every other mail (#1262)
            html=mail_kit.plain_mail_html(sender.lang, subject, text),
            tags=[NOTICE_TAG],
            headers={"Auto-Submitted": "auto-generated"},
            sender=sender,
        )
        if not ok:
            # released: the next loop pass tries again (within NOTICE_MAX_AGE_S)
            await db.db.execute(
                "UPDATE mcp_oauth_tokens SET notice_sent_at = NULL "
                "WHERE grant_uuid = ? AND notice_sent_at = ?",
                (grant_uuid, stamp),
            )
            await db.db.commit()
            logger.info("connected assistants: grant notice code=send_failed")
            return "send_failed"
        logger.info("connected assistants: grant notice code=sent kind=%s", kind)
        return "sent"
    except Exception as exc:  # noqa: BLE001 - a notice never breaks a sign-in
        logger.warning("connected assistants: grant notice failed (%s)", type(exc).__name__)
        return "failed"
