"""The stored Google tokens are sealed behind a switch, both forms are read.

Synthetic tokens and accounts only; Google is never called.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from oncofiles import google_token_seal as gs
from oncofiles import oauth, tool_surface
from oncofiles.database import Database
from oncofiles.google_link import GOOGLE_ACCOUNT_HASH_VERSION
from oncofiles.models import OAuthToken
from oncofiles.tools import patient as patient_tools
from tests.helpers import PRIMARY_TEST_UUID as A

B = "00000000-0000-4000-8000-00000000c002"
ACCESS = "synthetic-access-token"
REFRESH = "synthetic-refresh-token"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-for-this-test")
    monkeypatch.delenv("GOOGLE_TOKEN_SEALING", raising=False)
    monkeypatch.setitem(gs._counts, "unreadable", 0)


def _token(pid=A, access=ACCESS, refresh=REFRESH, account="account-a"):
    return OAuthToken(
        patient_id=pid,
        provider="google",
        access_token=access,
        refresh_token=refresh,
        token_expiry=datetime.now(UTC) + timedelta(hours=1),
        gdrive_folder_id="synthetic-folder",
        google_account_hash=account,
        google_account_hash_v=GOOGLE_ACCOUNT_HASH_VERSION,
    )


async def _second_patient(db):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) "
        "VALUES (?, 'synth-b', 'Synthetic B')",
        (B,),
    )
    await db.db.commit()


async def _raw(db, pid=A) -> tuple[str, str]:
    async with db.db.execute(
        "SELECT access_token, refresh_token FROM oauth_tokens WHERE patient_id = ?", (pid,)
    ) as cur:
        return tuple(await cur.fetchone())


async def test_off_by_default_rows_stay_as_they_are(db):
    await db.upsert_oauth_token(_token())
    assert await _raw(db) == (ACCESS, REFRESH)


async def test_with_the_switch_every_write_is_sealed_and_reads_back(db, monkeypatch):
    monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    stored = await db.upsert_oauth_token(_token())
    assert (stored.access_token, stored.refresh_token) == (ACCESS, REFRESH)
    await db.update_oauth_access_token(A, "google", "synthetic-second-access", None)
    raw = await _raw(db)
    assert all(gs.is_sealed(v) and "synthetic" not in v for v in raw)
    again = await db.get_oauth_token(A)
    assert (again.access_token, again.refresh_token) == ("synthetic-second-access", REFRESH)
    # the version with the switch off still reads them: the way back
    monkeypatch.delenv("GOOGLE_TOKEN_SEALING")
    assert (await db.get_oauth_token(A)).refresh_token == REFRESH


async def test_a_value_copied_to_another_row_or_column_never_opens(db, monkeypatch):
    monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    await _second_patient(db)
    await db.upsert_oauth_token(_token())
    access, refresh = await _raw(db)
    await db.upsert_oauth_token(_token(B, "other-access", "other-refresh", "account-b"))
    await db.db.execute(
        "UPDATE oauth_tokens SET refresh_token = ? WHERE patient_id = ?", (refresh, B)
    )
    assert (await db.get_oauth_token(B)).refresh_token == ""
    await db.db.execute("UPDATE oauth_tokens SET refresh_token = access_token")
    assert (await db.get_oauth_token(A)).refresh_token == ""


async def test_an_unreadable_token_keeps_the_connection_and_never_asks_google(db, monkeypatch):
    monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    await db.upsert_oauth_token(_token())
    before = await _raw(db)
    monkeypatch.setenv("HOLDING_STORE_SECRET", "another-synthetic-secret-for-this-test")
    token = await db.get_oauth_token(A)
    assert token.gdrive_folder_id == "synthetic-folder"
    assert token.access_token == "" and oauth.is_token_expired(token.token_expiry)
    with pytest.raises(ValueError, match="no refresh token"):
        oauth.refresh_access_token(token.refresh_token)
    assert gs.status()["unreadable_since_start"] > 0
    assert await _raw(db) == before


async def test_without_the_secret_nothing_is_stored_in_clear(db, monkeypatch):
    monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    with pytest.raises(Exception):  # noqa: B017 - whatever the missing secret raises
        await db.upsert_oauth_token(_token())
    assert await db.get_oauth_token(A) is None


@pytest.mark.parametrize("sealed", [False, True])
async def test_a_shared_grant_is_recognised_in_either_form(db, monkeypatch, sealed):
    await _second_patient(db)
    await db.upsert_oauth_token(_token())
    if sealed:
        monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    await db.upsert_oauth_token(_token(B, "other-access", REFRESH, "account-b"))
    (grant,) = await db.oauth_grants_for_disconnect(patient_id=A)
    assert grant == {"refresh_token": REFRESH, "revocable": False}
    await db.upsert_oauth_token(_token(B, "other-access", "other-refresh", "account-b"))
    assert (await db.oauth_grants_for_disconnect(patient_id=A))[0]["revocable"] is True


async def test_an_unreadable_row_elsewhere_means_no_revocation(db):
    await _second_patient(db)
    await db.upsert_oauth_token(_token())
    await db.upsert_oauth_token(_token(B, "other-access", gs.PREFIX + "broken", "account-b"))
    assert (await db.oauth_grants_for_disconnect(patient_id=A))[0]["revocable"] is False


async def test_convert_seals_and_opens_again(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.db"
    db = Database(str(path))
    await db.connect()
    await db.migrate()
    await db.db.execute(
        "INSERT OR IGNORE INTO patients (patient_id, slug, display_name) "
        "VALUES (?, 'synth-a', 'Synthetic A')",
        (A,),
    )
    await _second_patient(db)
    await db.upsert_oauth_token(_token())
    await db.upsert_oauth_token(_token(B, "other-access", "other-refresh", "account-b"))
    try:
        assert (await gs.convert_all(db, dry_run=False))["already"] == 2
        monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
        planned = await gs.convert_all(db)
        assert planned["to_convert"] == 2 and planned["converted"] == 0
        assert await _raw(db) == (ACCESS, REFRESH)  # a dry run writes nothing

        done = await gs.convert_all(db, dry_run=False)
        assert done["converted"] == 2 and done["unreadable"] == 0 and done["wal_emptied"] is True
        assert (await db.get_oauth_token(B)).refresh_token == "other-refresh"
        on_disk = b"".join(f.read_bytes() for f in tmp_path.iterdir())
        for plain in (ACCESS, REFRESH, "other-refresh"):
            assert plain.encode() not in on_disk
        assert (await gs.convert_all(db, dry_run=False))["already"] == 2  # again: nothing

        monkeypatch.delenv("GOOGLE_TOKEN_SEALING")
        back = await gs.convert_all(db, dry_run=False)
        assert back["target"] == "plain" and back["converted"] == 2
        assert await _raw(db) == (ACCESS, REFRESH)
    finally:
        await db.close()


async def test_convert_leaves_unreadable_and_just_refreshed_rows_alone(db, monkeypatch):
    await _second_patient(db)
    await db.upsert_oauth_token(_token())
    await db.upsert_oauth_token(_token(B, "other-access", gs.PREFIX + "broken", "account-b"))
    broken = await _raw(db, B)
    monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    original = db.db.execute

    def execute(sql, *args):
        if sql != "PRAGMA secure_delete = ON":
            return original(sql, *args)

        async def refreshed_meanwhile():  # between the read and the write
            await original(
                "UPDATE oauth_tokens SET access_token = 'newer' WHERE patient_id = ?", (A,)
            )
            return await original(sql)

        return refreshed_meanwhile()

    monkeypatch.setattr(db.db, "execute", execute)
    out = await gs.convert_all(db, dry_run=False)
    assert out["converted"] == 0
    assert out["unreadable"] == out["changed_meanwhile"] == len([B])
    assert await _raw(db, B) == broken and await _raw(db) == ("newer", REFRESH)


async def test_convert_needs_the_secret(db, monkeypatch):
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    assert (await gs.convert_all(db, dry_run=False))["error"] == "key_missing"


async def test_the_operator_tool_is_admin_only_and_answers_counts(db, monkeypatch):
    assert "google_tokens_convert" in tool_surface.OPERATOR_TOOLS
    await db.upsert_oauth_token(_token())
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context={"db": db}))
    assert json.loads(await patient_tools.google_tokens_convert(ctx)) == {"error": "forbidden"}
    monkeypatch.setattr("oncofiles.tools._helpers._require_admin_or_raise", lambda *_a: None)
    monkeypatch.setenv("GOOGLE_TOKEN_SEALING", "true")
    answer = await patient_tools.google_tokens_convert(ctx, dry_run=False)
    result = json.loads(answer)
    assert result["converted"] == result["rows"] and result["rows"]
    assert "synthetic" not in answer
    async with db.db.execute(
        "SELECT output_summary FROM activity_log WHERE tool_name = 'google_tokens_convert'"
    ) as cur:
        (audit,) = await cur.fetchall()
    assert "synthetic" not in audit["output_summary"]
