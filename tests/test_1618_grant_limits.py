"""Limits on one account's assistant connections (#1618).

The day's limit refuses a further connection before anything is issued; over
the limit of live ones the connection unused for the longest time is revoked,
never the new one and never another account's. Synthetic accounts only.
"""

from __future__ import annotations

import asyncio
import time

import pytest
from mcp.server.auth.provider import TokenError

from oncofiles import connected_assistants, grant_limits
from oncofiles.persistent_oauth import iso_now
from tests.test_connected_assistants import (  # noqa: F401 (fixtures)
    GPT,
    OTHER,
    OWNER,
    _clean,
    _grant,
    _row,
    _rows,
    provider,
)


async def _age(db, tok, *, granted_days: float, used_days: float | None = None) -> str:
    """Move a grant into the past; returns its id."""
    grant = (await _row(db, tok.access_token))["grant_uuid"]
    now = time.time()
    used = iso_now(now - used_days * 86400) if used_days is not None else None
    await db.db.execute(
        "UPDATE mcp_oauth_tokens SET granted_at = ?, last_used_at = ? WHERE grant_uuid = ?",
        (iso_now(now - granted_days * 86400), used, grant),
    )
    await db.db.commit()
    return grant


async def _live_ids(db) -> set[str]:
    return {r["grant_uuid"] for r in await _rows(db) if not r["revoked_at"]}


async def test_the_longest_unused_connection_goes_first(db, provider, monkeypatch):  # noqa: F811
    monkeypatch.setattr(grant_limits, "MAX_LIVE_GRANTS", 2)
    _, old_but_used = await _grant(provider, OWNER, challenge="c1")
    used = await _age(db, old_but_used, granted_days=90, used_days=0.1)
    client, newer_unused = await _grant(provider, OWNER, client_id=GPT, challenge="c2")
    unused = await _age(db, newer_unused, granted_days=30)
    _, other = await _grant(provider, OTHER, challenge="c3")
    foreign = await _age(db, other, granted_days=200)

    _, new = await _grant(provider, OWNER, challenge="c4")
    new_id = (await _row(db, new.access_token))["grant_uuid"]
    assert await _live_ids(db) == {used, foreign, new_id}
    assert unused not in await _live_ids(db)
    assert await provider.verify_token(newer_unused.access_token) is None
    assert await provider.load_refresh_token(client, newer_unused.refresh_token) is None
    assert await provider.verify_token(old_but_used.access_token) is not None
    assert await provider.verify_token(new.access_token) is not None


async def test_the_days_limit_refuses_before_anything_is_issued(
    db,
    provider,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(grant_limits, "MAX_NEW_GRANTS_PER_DAY", 2)
    _, first = await _grant(provider, OWNER, challenge="c1")
    await _grant(provider, OWNER, challenge="c2")
    await connected_assistants.revoke_all(
        db, OWNER, provider=provider
    )  # a revoked one still counts
    before, memory = await _rows(db), len(provider.access_tokens)
    with pytest.raises(TokenError) as refused:
        await _grant(provider, OWNER, challenge="c3")
    assert refused.value.error == "invalid_grant" and "tomorrow" in refused.value.error_description
    assert await _rows(db) == before and len(provider.access_tokens) == memory
    await _grant(provider, OTHER, challenge="c4")  # another account is not affected
    await _age(db, first, granted_days=1.1)
    await _grant(provider, OWNER, challenge="c5")  # the window moved on


async def test_exchanges_at_the_same_moment_do_not_pass_the_limit(
    db,
    provider,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(grant_limits, "MAX_NEW_GRANTS_PER_DAY", 3)
    done = await asyncio.gather(
        *(_grant(provider, OWNER, challenge=f"c{i}") for i in range(8)), return_exceptions=True
    )
    assert sum(isinstance(r, TokenError) for r in done) == 5
    assert len(await _live_ids(db)) == 3


async def test_a_refresh_is_no_new_connection(db, provider, monkeypatch):  # noqa: F811
    monkeypatch.setattr(grant_limits, "MAX_NEW_GRANTS_PER_DAY", 1)
    client, tok = await _grant(provider, OWNER)
    for _ in range(3):
        refresh = await provider.load_refresh_token(client, tok.refresh_token)
        tok = await provider.exchange_refresh_token(client, refresh, [])
    assert await provider.verify_token(tok.access_token) is not None


async def test_a_failed_trim_never_breaks_the_connection(db, provider, monkeypatch):  # noqa: F811
    async def broken(*_a, **_k):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(grant_limits, "_trim_grants", broken)
    _, tok = await _grant(provider, OWNER)
    assert await provider.verify_token(tok.access_token) is not None
