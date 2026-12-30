"""#1618: an exchanged refresh token that comes back, and the yearly sign-in
of an assistant."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from mcp.server.auth.provider import TokenError

from oncofiles import oauth_cleanup_sql, persistent_oauth, refresh_reuse
from oncofiles.persistent_oauth import iso_now, token_digest
from tests.test_connected_assistants import GPT, OTHER, OWNER, _grant, _rows, provider  # noqa: F401


@pytest.fixture(autouse=True)
def counts(monkeypatch):
    monkeypatch.delenv(refresh_reuse.MODE_ENV, raising=False)
    refresh_reuse._counts.clear()
    yield
    refresh_reuse._counts.clear()


async def _refresh(p, client, value: str):
    token = await p.load_refresh_token(client, value)
    return token and await p.exchange_refresh_token(client, token, [])


async def _age_exchanges(db) -> None:
    """Every exchange so far happened before the race window."""
    await db.db.execute(
        "UPDATE mcp_oauth_rotated_tokens SET rotated_at = ?",
        (iso_now(time.time() - refresh_reuse.RACE_S - 60),),
    )
    await db.db.commit()


async def _exchanged(db) -> list[dict]:
    async with db.db.execute("SELECT * FROM mcp_oauth_rotated_tokens ORDER BY id") as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_an_exchange_keeps_only_the_digest_apart_from_the_live_tokens(db, provider):  # noqa: F811
    client, tok = await _grant(provider, OWNER)
    assert await _refresh(provider, client, tok.refresh_token)
    (row,) = await _exchanged(db)
    assert row["refresh_digest"] == token_digest(tok.refresh_token)
    assert tok.refresh_token not in repr(row) and OWNER not in repr(row)
    assert row["refresh_digest"] not in {r["token"] for r in await _rows(db)}


async def test_a_repeat_right_after_the_exchange_only_refuses_the_token(
    db,
    provider,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv(refresh_reuse.MODE_ENV, "on")
    client, tok = await _grant(provider, OWNER)
    new = await _refresh(provider, client, tok.refresh_token)
    assert await provider.load_refresh_token(client, tok.refresh_token) is None
    assert await _refresh(provider, client, new.refresh_token)
    status = refresh_reuse.status()
    assert (status["race"], status["reused"]) == (1, 0)


async def test_report_mode_counts_and_keeps_the_connection(db, provider):  # noqa: F811
    client, tok = await _grant(provider, OWNER)
    new = await _refresh(provider, client, tok.refresh_token)
    await _age_exchanges(db)
    assert await provider.load_refresh_token(client, tok.refresh_token) is None
    status = refresh_reuse.status()
    assert (status["mode"], status["reused"], status["grants_revoked"]) == ("report", 1, 0)
    assert await _refresh(provider, client, new.refresh_token)


async def test_a_reused_token_ends_its_own_grant_only(db, provider, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setenv(refresh_reuse.MODE_ENV, "on")
    client, tok = await _grant(provider, OWNER)
    other_client, other = await _grant(provider, OTHER, client_id=GPT, challenge="c2")
    second = await _refresh(provider, client, tok.refresh_token)
    third = await _refresh(provider, client, second.refresh_token)
    await _age_exchanges(db)
    # the oldest copy, two exchanges back
    assert await provider.load_refresh_token(client, tok.refresh_token) is None
    assert await provider.load_refresh_token(client, third.refresh_token) is None
    assert await provider.verify_token(third.access_token) is None
    assert refresh_reuse.status()["grants_revoked"] == 1
    assert await _refresh(provider, other_client, other.refresh_token)
    # once: the grant is over, a further repeat finds nothing to revoke
    assert await provider.load_refresh_token(client, tok.refresh_token) is None
    assert refresh_reuse.status()["reused"] == 1
    assert tok.refresh_token not in caplog.text and OWNER not in caplog.text


async def test_another_client_or_an_unknown_token_revokes_nothing(db, provider, monkeypatch):  # noqa: F811
    monkeypatch.setenv(refresh_reuse.MODE_ENV, "on")
    client, tok = await _grant(provider, OWNER)
    foreign, _ = await _grant(provider, OTHER, client_id=GPT, challenge="c2")
    new = await _refresh(provider, client, tok.refresh_token)
    await _age_exchanges(db)
    assert await provider.load_refresh_token(foreign, tok.refresh_token) is None
    assert await provider.load_refresh_token(client, "synthetic-unknown") is None
    assert refresh_reuse.status()["reused"] == 0
    assert await _refresh(provider, client, new.refresh_token)


async def test_an_assistant_signs_in_again_after_a_year(db, provider):  # noqa: F811
    client, tok = await _grant(provider, OWNER)
    almost = persistent_oauth.GRANT_MAX_AGE_DAYS - 1

    async def connected(days: int) -> None:
        await db.db.execute(
            "UPDATE mcp_oauth_tokens SET granted_at = ?", (iso_now(time.time() - days * 86400),)
        )
        await db.db.commit()

    await connected(almost)
    new = await _refresh(provider, client, tok.refresh_token)
    await connected(almost + 2)
    token = await provider.load_refresh_token(client, new.refresh_token)
    with pytest.raises(TokenError) as refused:
        await provider.exchange_refresh_token(client, token, [])
    assert refused.value.error == "invalid_grant"
    assert await _rows(db) == []  # no longer listed as connected
    assert await provider.load_refresh_token(client, new.refresh_token) is None


async def test_the_cleanup_removes_only_old_digests(db):
    now = datetime.now(UTC)
    keep = oauth_cleanup_sql.ROTATED_KEEP_DAYS
    for name, days in (("old", keep + 1), ("recent", keep - 1)):
        await db.db.execute(
            "INSERT INTO mcp_oauth_rotated_tokens (refresh_digest, grant_uuid, rotated_at) "
            "VALUES (?, 'g', ?)",
            (name, iso_now((now - timedelta(days=days)).timestamp())),
        )
    assert await persistent_oauth.delete_expired_oauth_tokens(db, now=now) == 1
    assert [r["refresh_digest"] for r in await _exchanged(db)] == ["recent"]


def test_digests_outlive_every_refresh_token():
    assert (
        persistent_oauth.refresh_token_ttl_seconds() < oauth_cleanup_sql.ROTATED_KEEP_DAYS * 86400
    )
