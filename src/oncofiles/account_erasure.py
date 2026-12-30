"""What an ERASED person's account leaves outside the patient tables (#1618).

``erase_patient`` removes every row of the patient. When a caregiver address of
that record has no record left at all, these rows still name or describe the
account; they go too (maintainer decision 2026-12-30):

* ``mcp_oauth_tokens``: the address and Google id on ended assistant
  connections are blanked. The rows stay until the daily token cleanup, so a
  revoked connection stays revoked;
* ``account_preferences``: the language and mail choices of the account;
* ``newsletter_subscribers``: its address on the closed waitlist.

Only ever part of an erasure on request: no scheduled job may reach this
(``tests/test_no_automatic_deletion.py``). An account that still views somebody
else's record, or is an administrator, keeps everything. What remains on
purpose are keyed hashes without the address (revocation markers, access logs).
"""

from __future__ import annotations

import logging
import time

from oncofiles.email_identity import canonical_email

logger = logging.getLogger(__name__)


def _canon(address: str | None) -> str:
    return canonical_email(address or "").strip().lower()


async def accounts_without_record(
    db, caregiver_email: str | None, *, erased_patient_id: str | None = None
) -> list[str]:
    """The addresses of ``caregiver_email`` that are a caregiver of no record
    (active or archived), leaving out ``erased_patient_id`` (the dry run)."""
    from oncofiles.persistent_oauth import _email_matches_caregiver

    addresses = [a.strip().lower() for a in (caregiver_email or "").split(",") if a.strip()]
    if not addresses:
        return []
    others = [
        p for p in await db.list_patients(active_only=False) if p.patient_id != erased_patient_id
    ]
    return [
        a
        for a in dict.fromkeys(addresses)
        if not any(_email_matches_caregiver(a, p.caregiver_email) for p in others)
    ]


async def _still_used(db, address: str) -> bool:
    """An accepted viewer of another record, or an administrator."""
    from oncofiles import config, sharing

    if _canon(address) in {_canon(a) for a in config.DASHBOARD_ADMIN_EMAILS}:
        return True
    digest = sharing.email_hash(address)
    return bool(digest and await db.member_rows_for_email_hash(email_hash=digest))


def _work_sync(conn, canon: str, pref_hash: str | None, now: int, dry_run: bool) -> dict[str, int]:
    """Runs as one job on the database thread, in one transaction."""
    if not dry_run and conn.in_transaction:
        raise RuntimeError("db_busy")
    ended = "(revoked_at IS NOT NULL OR (expires_at IS NOT NULL AND expires_at < ?))"

    def same(sql: str) -> list[str]:
        return [r[0] for r in conn.execute(sql).fetchall() if _canon(r[0]) == canon]

    token_addresses = same(
        "SELECT DISTINCT user_email FROM mcp_oauth_tokens WHERE user_email IS NOT NULL"
    )
    waitlist = same("SELECT email FROM newsletter_subscribers")
    counts = {"connection_rows": 0, "preferences": 0, "waitlist": 0}
    if dry_run:
        for address in token_addresses:  # a real run revokes the live ones first
            counts["connection_rows"] += conn.execute(
                "SELECT COUNT(*) FROM mcp_oauth_tokens WHERE user_email = ?", (address,)
            ).fetchone()[0]
        counts["preferences"] = conn.execute(
            "SELECT COUNT(*) FROM account_preferences WHERE account_hash = ?", (pref_hash or "",)
        ).fetchone()[0]
        counts["waitlist"] = len(waitlist)
        return counts
    secure = conn.execute("PRAGMA secure_delete").fetchone()[0]
    conn.execute("PRAGMA secure_delete = ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for address in token_addresses:
                counts["connection_rows"] += conn.execute(
                    "UPDATE mcp_oauth_tokens SET user_email = NULL, user_sub_hash = NULL "
                    f"WHERE user_email = ? AND {ended}",
                    (address, now),
                ).rowcount
            counts["preferences"] = conn.execute(
                "DELETE FROM account_preferences WHERE account_hash = ?", (pref_hash or "",)
            ).rowcount
            for address in waitlist:
                counts["waitlist"] += conn.execute(
                    "DELETE FROM newsletter_subscribers WHERE email = ?", (address,)
                ).rowcount
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.execute(f"PRAGMA secure_delete = {int(secure)}")
    return counts


async def forget_accounts(db, addresses: list[str], *, dry_run: bool = False) -> dict:
    """Remove (or count) the traces of accounts without a record. Never
    raises: the erasure is already committed. Counts and codes only."""
    from oncofiles.secrets_keys import account_pref_hash

    out = {"accounts": 0, "still_used": 0, "connection_rows": 0, "preferences": 0, "waitlist": 0}
    try:
        for address in addresses:
            if await _still_used(db, address):
                out["still_used"] += 1
                continue
            canon = _canon(address)
            counts = await db.db._execute(
                _work_sync, db.db._conn, canon, account_pref_hash(canon), int(time.time()), dry_run
            )
            out["accounts"] += 1
            for key, n in counts.items():
                out[key] += n
    except Exception as exc:  # noqa: BLE001 - reported, the operator runs it again
        logger.warning("erasure: account traces not removed (%s)", type(exc).__name__)
        out["error"] = "forget_failed"
    return out
