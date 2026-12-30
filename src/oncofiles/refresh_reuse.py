"""An exchanged refresh token that is used again (#1618).

A refresh token works once. When an exchanged one comes back, two parties hold
the same connection: the assistant and somebody with a copy. The server cannot
tell which is which, so with ``MCP_REFRESH_REUSE_MODE=on`` the whole grant is
revoked and the person connects the assistant again.

Not every reuse is a theft: an answer lost on the network, or two processes of
one client refreshing together, repeat a token shortly after its exchange.
Within ``RACE_S`` it is only refused, as before.

Modes (runtime env, read at call time): ``report`` (default: count and log,
refuse only the token) | ``on``. Anything else counts as ``report``. Logs and
:func:`status` hold codes and counts only.
"""

from __future__ import annotations

import logging
import os
import time
from collections import Counter

logger = logging.getLogger(__name__)

MODE_ENV = "MCP_REFRESH_REUSE_MODE"
RACE_S = 10 * 60

_counts: Counter[str] = Counter()


def mode() -> str:
    return "on" if os.environ.get(MODE_ENV, "").strip().lower() == "on" else "report"


def status() -> dict:
    """Operator readiness: counts since the process started."""
    return {
        "mode": mode(),
        "counted_since": "process_start",
        "race": _counts["race"],
        "reused": _counts["reused"],
        "grants_revoked": _counts["grants_revoked"],
        "errors": _counts["errors"],
    }


async def note_exchanged(db, *, digest: str, grant_uuid: str) -> None:
    """Remember an exchanged token. Never raises: without the row its reuse is
    refused like any unknown token."""
    from oncofiles.persistent_oauth import iso_now

    try:
        await db.db.execute(
            "INSERT OR IGNORE INTO mcp_oauth_rotated_tokens "
            "(refresh_digest, grant_uuid, rotated_at) VALUES (?, ?, ?)",
            (digest, grant_uuid, iso_now()),
        )
        await db.db.commit()
    except Exception as exc:  # noqa: BLE001 - never breaks a refresh
        _counts["errors"] += 1
        logger.warning("refresh token reuse: code=note_failed (%s)", type(exc).__name__)


async def check(db, *, digest: str, client_id: str, provider) -> None:
    """A refresh with a token that is not live. Never raises; the caller
    refuses the token in every case."""
    from oncofiles import connected_assistants
    from oncofiles.persistent_oauth import iso_now

    try:
        async with db.db.execute(
            "SELECT grant_uuid, rotated_at FROM mcp_oauth_rotated_tokens WHERE refresh_digest = ?",
            (digest,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return
        async with db.db.execute(
            "SELECT 1 FROM mcp_oauth_tokens WHERE grant_uuid = ? AND client_id = ? "
            "AND revoked_at IS NULL LIMIT 1",
            (row["grant_uuid"], client_id),
        ) as cursor:
            if await cursor.fetchone() is None:
                return  # the connection is over already, or another client's
        if row["rotated_at"] >= iso_now(time.time() - RACE_S):
            _counts["race"] += 1
            logger.info("refresh token reuse: code=race")
            return
        _counts["reused"] += 1
        if mode() != "on":
            logger.warning("refresh token reuse: code=reused mode=report")
            return
        await connected_assistants.revoke_reused_grant(db, row["grant_uuid"], provider=provider)
        _counts["grants_revoked"] += 1
        logger.warning("refresh token reuse: code=grant_revoked")
    except Exception as exc:  # noqa: BLE001 - the token is refused anyway
        _counts["errors"] += 1
        logger.warning("refresh token reuse: code=check_failed (%s)", type(exc).__name__)
