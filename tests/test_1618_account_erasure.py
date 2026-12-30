# ruff: noqa: F811 - pytest fixtures imported from the erasure tests
"""#1618: an erasure on request also removes what still names the person's
account outside the patient tables, when no record of it is left."""

from __future__ import annotations

import pytest

from oncofiles import account_erasure, config, connected_assistants, patient_erasure, sharing
from oncofiles.secrets_keys import account_pref_hash
from tests.test_856_data_rights import (  # noqa: F401 - fixtures
    A_EMAIL,
    A_SLUG,
    B_EMAIL,
    A,
    B,
    _all_counts,
    fake_copy,
    fake_revoke,
    two,
)
from tests.test_connected_assistants import _grant, _provider, _rows


@pytest.fixture
async def edb(two, fake_copy, fake_revoke, monkeypatch):
    monkeypatch.setenv("AUDIT_EMAIL_HASH_SECRET", "synthetic-audit-key-1618")
    monkeypatch.setattr(config, "DASHBOARD_ADMIN_EMAILS", [])
    for email in (A_EMAIL, B_EMAIL):
        await two.set_account_pref(account_pref_hash(email.lower()), "sk", "explicit")
        await two.db.execute(
            "INSERT INTO newsletter_subscribers (id, email) VALUES (?, ?)", (email, email.upper())
        )
    await two.db.commit()
    return two


async def _erase(db, **kw) -> dict:
    kw = {"confirm_slug": A_SLUG, "dry_run": False, "reason": "synthetic"} | kw
    return await patient_erasure.erase_patient(db, patient_id=A, **kw)


async def _left(db, email: str) -> tuple[int, bool, int]:
    """(rows naming the address, preference kept, waitlist rows)"""
    named = sum(r["user_email"] == email for r in await _rows(db))
    async with db.db.execute(
        "SELECT COUNT(*) FROM newsletter_subscribers WHERE lower(email) = ?", (email.lower(),)
    ) as cur:
        waitlist = (await cur.fetchone())[0]
    pref = await db.get_account_pref(account_pref_hash(email.lower()))
    return named, pref is not None, waitlist


async def test_the_last_record_takes_the_accounts_traces_along(edb, monkeypatch):
    p = await _provider(edb, monkeypatch)
    _, tok = await _grant(p, A_EMAIL, challenge="ca")
    _, other = await _grant(p, B_EMAIL, challenge="cb")
    rows = len(await _rows(edb))
    plan = (await _erase(edb, dry_run=True))["account_traces"]
    assert await _left(edb, A_EMAIL) == (2, True, 1)  # a dry run changes nothing
    out = await _erase(edb)
    assert out["status"] == "erased" and out["account_traces"] == plan
    assert plan["accounts"] == plan["preferences"] == plan["waitlist"] == 1
    assert plan["connection_rows"] == 2 and not plan["still_used"]
    # the connection stays revoked, and nobody else lost anything
    assert len(await _rows(edb)) == rows
    assert await p.verify_token(tok.access_token) is None
    assert await _left(edb, B_EMAIL) == (2, True, 1)
    assert await p.verify_token(other.access_token) is not None


async def test_an_account_with_another_record_keeps_everything(edb):
    await edb.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (f"{B_EMAIL}, {A_EMAIL}", B)
    )
    await edb.db.commit()
    assert (await _erase(edb))["account_traces"]["accounts"] == 0
    assert await _left(edb, A_EMAIL) == (0, True, 1)


@pytest.mark.parametrize("why", ["viewer", "admin"])
async def test_an_account_still_in_use_keeps_everything(edb, monkeypatch, why):
    if why == "admin":
        monkeypatch.setattr(config, "DASHBOARD_ADMIN_EMAILS", [A_EMAIL.upper()])
    else:
        monkeypatch.setattr(sharing, "email_hash", lambda address: "synthetic-digest")

        async def members(*, email_hash):
            return [{"patient_id": B}]

        monkeypatch.setattr(edb, "member_rows_for_email_hash", members)
    traces = (await _erase(edb))["account_traces"]
    assert (traces["accounts"], traces["still_used"]) == (0, 1)
    assert await _left(edb, A_EMAIL) == (0, True, 1)


async def test_a_live_connection_never_loses_its_account(edb, monkeypatch):
    """Should the revocation fail, the address stays: the owner must still be
    able to see and end the connection."""
    p = await _provider(edb, monkeypatch)
    await _grant(p, A_EMAIL, challenge="ca")

    async def failed(*_args, **_kw):
        return {"accounts": 0, "grants": 0, "error": "revoke_failed"}

    monkeypatch.setattr(connected_assistants, "revoke_for_erased_accounts", failed)
    assert (await _erase(edb))["account_traces"]["connection_rows"] == 0
    assert (await _left(edb, A_EMAIL))[0] == 2


async def test_a_failure_changes_nothing_and_is_reported(edb, monkeypatch, caplog):
    await edb.db.execute(
        "CREATE TEMP TRIGGER keep_waitlist BEFORE DELETE ON newsletter_subscribers "
        "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
    )
    await edb.db.commit()
    before = await _all_counts(edb)
    out = await account_erasure.forget_accounts(edb, [A_EMAIL])
    assert out["error"] == "forget_failed"
    assert await _all_counts(edb) == before and A_EMAIL not in caplog.text
