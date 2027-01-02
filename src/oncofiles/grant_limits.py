"""Limits on the assistant connections (MCP OAuth grants) of one account (#1618).

Asked by the code exchange (``persistent_oauth``): the day's limit refuses a
further connection before anything is issued; over the limit of live ones the
connection unused for the longest time is revoked. Both are far above what a
person connects; they bound the token table and the memory one account can take
(every live token is loaded at start). Nothing here sends mail. Logs: counts.
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

MAX_LIVE_GRANTS = 50
MAX_NEW_GRANTS_PER_DAY = 30


async def too_many_new_grants(db, email: str) -> bool:
    """True when the account made its day's number of connections already
    (rolling 24 hours, revoked ones included)."""
    from oncofiles.persistent_oauth import _email_matches_caregiver, iso_now

    async with db.db.execute(
        "SELECT DISTINCT grant_uuid, user_email FROM mcp_oauth_tokens "
        "WHERE granted_at >= ? AND grant_uuid IS NOT NULL AND user_email IS NOT NULL",
        (iso_now(time.time() - 86400),),
    ) as cursor:
        rows = await cursor.fetchall()
    made = {r[0] for r in rows if _email_matches_caregiver(email, r[1])}
    return len(made) >= MAX_NEW_GRANTS_PER_DAY


async def trim_grants(db, email: str, *, keep: str, provider=None) -> int:
    """Keep at most ``MAX_LIVE_GRANTS`` live connections of the account: the
    ones unused for the longest time are revoked, never ``keep`` (the one just
    made). Returns how many were revoked. Never raises: the connection just
    made stays valid and the next one tries again."""
    try:
        return await _trim_grants(db, email, keep=keep, provider=provider)
    except Exception as exc:  # noqa: BLE001
        logger.warning("grant limits: trim failed (%s)", type(exc).__name__)
        return 0


async def _trim_grants(db, email: str, *, keep: str, provider) -> int:
    from oncofiles import connected_assistants

    live = await connected_assistants.live_grants(db, email)
    over = len(live) - MAX_LIVE_GRANTS
    if over <= 0:
        return 0

    def last_seen(grant_id: str) -> float:
        rs = live[grant_id]
        seen = [
            connected_assistants._instant(r["last_used_at"] or r["granted_at"] or r["created_at"])
            for r in rs
        ]
        return max((t.timestamp() for t in seen if t), default=0.0)

    gone = sorted((g for g in live if g != keep), key=last_seen)[:over]
    await connected_assistants.revoke_grants(db, gone, provider=provider)
    logger.info("grant limits: over the limit of live grants, revoked=%d", len(gone))
    return len(gone)
