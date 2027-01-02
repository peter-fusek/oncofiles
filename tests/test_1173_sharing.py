"""#1173 slice A: read-only invitations (patient_members), viewer access.

Invented patients and addresses only (example.test), dates in 2031 or later
where a date is written by hand.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import server, sharing
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OWNER = "owner-1173@example.test"
VIEWER = "viewer.one+family@gmail.com"  # canonical: viewerone@gmail.com
VIEWER_SIGNIN = "ViewerOne@googlemail.com"  # the same Gmail mailbox
STRANGER = "stranger-1173@example.test"
A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-000000001173"
VIEWER_GOOGLE_SUB = "109876543210000001173"  # invented Google account id


def _subh() -> str | None:
    """The viewer's keyed Google-sub hash (#1219), as its session carries it."""
    return sharing.sub_hash(VIEWER_GOOGLE_SUB)


@pytest.fixture
def sharing_on(monkeypatch):
    monkeypatch.setenv("SHARING_ENABLED", "true")
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-1173")
    # a key for the keyed inviter hash (without one every inviter shares one bucket)
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1173")
    # a configured relay (send_mail itself is faked per test)
    monkeypatch.setattr("oncofiles.mailer.is_configured", lambda: True)
    sharing._touched.clear()
    yield


@pytest.fixture
def sent(monkeypatch):
    mails: list[tuple[list[str], str, str, dict]] = []

    async def fake_send(to, subject, text, **kw):
        mails.append((list(to), subject, text, kw))
        return True

    monkeypatch.setattr("oncofiles.mailer.send_mail", fake_send)
    return mails


@pytest.fixture
async def sdb(db: Database, sharing_on) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("share-a", "Synthia Invented", OWNER, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "share-b", "Bert Invented", STRANGER),
    )
    await db.db.commit()
    await db.insert_document(
        make_doc(file_id="share-a-1", filename="20310311_A_SynthClinic_Labs_ShareA.pdf"),
        patient_id=A,
    )
    return db


async def _accept(db, email) -> int:
    """The invitee's explicit acceptance of every invitation on its card."""
    n = 0
    for inv in await sharing.my_invitations(db, email):
        res = await sharing.decide(db, email, inv["id"], accept=True, sub_hash=_subh())
        assert res["ok"], res
        n += 1
    return n


async def _patient(db, pid=A):
    return await db.get_patient(pid)


async def _invite_and_accept(db, sent=None) -> int:
    res = await sharing.invite(
        db, patient=await _patient(db), owner_email=OWNER, invitee_email=VIEWER, lang="en"
    )
    assert res["ok"], res
    assert await sharing.accept_for_sign_in(db, VIEWER_SIGNIN) == 1  # seen, not accepted
    assert await sharing.viewer_grants(db, VIEWER_SIGNIN, sub_hash=_subh()) == {}
    assert await _accept(db, VIEWER_SIGNIN) == 1
    return res["member_id"]


# ── invite / mail ────────────────────────────────────────────────────────


async def test_invite_creates_pending_row_and_mail_without_patient_data(sdb, sent):
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER, lang="sk"
    )
    assert res["ok"] and res["mail"] == "queued"
    rows = await sdb.list_patient_members(patient_id=A)
    (only,) = rows
    assert (only["status"], only["role"]) == ("pending", "viewer")
    # the address is never stored in clear
    assert VIEWER not in json.dumps({k: str(v) for k, v in rows[0].items()})
    (to, subject, text, kw) = sent[0]
    assert to == [VIEWER]
    assert "Synthia" not in subject + text and "Invented" not in subject + text
    assert OWNER not in text
    assert "/dashboard?lang=sk" in text
    # no token or code in the link: just the dashboard
    assert "invite=" not in text and "token" not in text.lower()
    assert kw["tags"] == ["sharing_invitation"]
    assert kw["sender"].lang == "sk"  # #1177: the Zdravomat sender for Slovak


async def test_invitation_text_has_no_patient_or_inviter_and_both_languages():
    sk_subject, sk = sharing.invitation_mail("sk", "2031-02-03T10:00:00Z")
    en_subject, en = sharing.invitation_mail("en", "2031-02-03T10:00:00Z")
    # U-033: the day as people write it, never ISO
    assert "Pozvánka platí do 3. 2. 2031." in sk and "2031-02-03" not in sk
    assert "valid until 3 February 2031." in en and "2031-02-03" not in en
    assert "/dashboard" in sk and "/dashboard" in en
    # U-009: the mail names the Accept step; a sign-in alone never accepts (#1173)
    assert "kliknete na „Prijať“" in sk and "click Accept" in en
    assert "nothing happens unless you accept" in en
    # U-063: no brand prefix; the brand is in the body
    assert sk_subject == "Pozvánka na prezeranie zdravotných záznamov (len na čítanie)"
    assert en_subject == "Invitation to view health records (read-only)"
    assert "používa Zdravomat" in sk and "uses Oncofiles" in en


async def test_invite_audit_row_has_hashes_only(sdb, sent):
    await sharing.invite(sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER)
    async with sdb.db.execute(
        "SELECT tool_name, input_summary FROM activity_log WHERE tool_name LIKE 'sharing_%'"
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    assert [r["tool_name"] for r in rows] == ["sharing_grant"]
    assert OWNER not in rows[0]["input_summary"] and VIEWER not in rows[0]["input_summary"]


@pytest.mark.parametrize(
    "kwargs,code",
    [
        ({"invitee_email": "not an address"}, "invalid_email"),
        ({"invitee_email": VIEWER, "role": "caregiver"}, "role_not_supported"),
        ({"invitee_email": OWNER.upper()}, "already_caregiver"),
    ],
)
async def test_invite_refusals(sdb, sent, kwargs, code):
    res = await sharing.invite(sdb, patient=await _patient(sdb), owner_email=OWNER, **kwargs)
    assert res == {"ok": False, "code": code}
    assert not sent


async def test_same_mailbox_twice_is_already_invited(sdb, sent):
    p = await _patient(sdb)
    assert (await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER))["ok"]
    again = await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER_SIGNIN)
    assert again == {"ok": False, "code": "already_invited"}


async def test_daily_invite_limit(sdb, sent, monkeypatch):
    monkeypatch.setattr(sharing, "MAX_INVITES_PER_DAY", 2)
    p = await _patient(sdb)
    for i in range(2):
        res = await sharing.invite(
            sdb, patient=p, owner_email=OWNER, invitee_email=f"x{i}@example.test"
        )
        assert res["ok"]
    res = await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email="x9@example.test")
    assert res == {"ok": False, "code": "daily_limit"}
    assert len(sent) == 2


async def _second_patient_of_owner(db, pid="00000000-0000-4000-8000-0000000011c2"):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (pid, "share-c", "Cora Invented", OWNER),
    )
    await db.db.commit()
    return await db.get_patient(pid)


async def test_per_inviter_cap_spans_all_their_patients(sdb, sent, monkeypatch):
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_INVITER_DAY", 3)
    pa, pc = await _patient(sdb), await _second_patient_of_owner(sdb)
    for i, p in enumerate((pa, pa, pc)):
        res = await sharing.invite(
            sdb, patient=p, owner_email=OWNER, invitee_email=f"inv{i}@example.test"
        )
        assert res["ok"], res
    res = await sharing.invite(
        sdb, patient=pc, owner_email=OWNER, invitee_email="inv9@example.test"
    )
    assert res == {"ok": False, "code": "daily_limit"}
    assert len(sent) == 3


async def test_per_inviter_and_address_cap_is_generic(sdb, sent, monkeypatch):
    """One inviter, one address, across that inviter's patients."""
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_INVITER_ADDRESS_DAY", 1)
    pa, pc = await _patient(sdb), await _second_patient_of_owner(sdb)
    assert (await sharing.invite(sdb, patient=pa, owner_email=OWNER, invitee_email=VIEWER))["ok"]
    res = await sharing.invite(sdb, patient=pc, owner_email=OWNER, invitee_email=VIEWER_SIGNIN)
    assert res == {"ok": False, "code": "daily_limit"}


async def test_per_patient_and_address_cap_counts_resends(sdb, sent, monkeypatch):
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_PATIENT_ADDRESS_DAY", 2)
    monkeypatch.setattr(sharing, "RESEND_MIN_INTERVAL_S", 0)
    p = await _patient(sdb)
    res = await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER)
    mid = res["member_id"]

    async def _age():
        await sdb.db.execute(
            "UPDATE patient_members SET invited_at = '1999-12-31T23:59:59Z', "
            "resent_at = NULL WHERE id = ?",
            (mid,),
        )
        await sdb.db.commit()

    await _age()
    assert (await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id=mid))["ok"]
    await _age()
    second = await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id=mid)
    assert second == {"ok": False, "code": "daily_limit"}
    async with sdb.db.execute("SELECT kind FROM patient_member_mails ORDER BY id") as cur:
        assert [r[0] for r in await cur.fetchall()] == ["invite", "resend"]
    assert len(sent) == 2


async def test_one_inviter_cannot_block_another_inviter_to_the_same_address(sdb, sent, monkeypatch):
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_INVITER_ADDRESS_DAY", 1)
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_PATIENT_ADDRESS_DAY", 1)
    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 100)
    pa, pb = await _patient(sdb), await _patient(sdb, B)
    # the stranger uses up everything it may do for this address
    assert (await sharing.invite(sdb, patient=pb, owner_email=STRANGER, invitee_email=VIEWER))["ok"]
    assert (
        await sharing.invite(sdb, patient=pb, owner_email=STRANGER, invitee_email=VIEWER_SIGNIN)
    )["code"] in ("already_invited", "daily_limit")
    # the owner's invitation to the same mailbox is unaffected and mailed
    res = await sharing.invite(sdb, patient=pa, owner_email=OWNER, invitee_email=VIEWER)
    assert res["ok"] and res["mail"] == "queued"
    assert len(sent) == 2


async def _audit_mail(db, pid):
    async with db.db.execute(
        "SELECT input_summary FROM activity_log WHERE tool_name = 'sharing_grant' "
        "AND patient_id = ? ORDER BY id DESC",
        (pid,),
    ) as cur:
        return json.loads((await cur.fetchone())[0])["mail"]


async def _age_out_mails(db, pid):
    """Move a patient's mail slots out of the 24-hour window."""
    await db.db.execute(
        "UPDATE patient_member_mails SET reserved_at = '1999-12-31T23:59:59Z' WHERE patient_id = ?",
        (pid,),
    )
    await db.db.commit()


async def test_global_budget_defers_the_mail_silently(sdb, sent, monkeypatch, caplog):
    import logging

    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 1)
    pa, pb = await _patient(sdb), await _patient(sdb, B)
    assert (await sharing.invite(sdb, patient=pb, owner_email=STRANGER, invitee_email=VIEWER))["ok"]
    caplog.set_level(logging.INFO, logger="oncofiles.sharing")
    res = await sharing.invite(sdb, patient=pa, owner_email=OWNER, invitee_email=VIEWER)
    assert set(res) == {"ok", "member_id", "mail", "expires_at"}
    assert res["mail"] == "queued"  # never "sent", never a reason
    assert len(sent) == 1  # only the stranger's mail went out
    assert (await sharing.list_members(sdb, A))[0]["status"] == "sent"  # the invitation
    assert await _audit_mail(sdb, A) == "deferred"  # server side only
    lines = [r.getMessage() for r in caplog.records]
    assert any("code=address_global_cap" in line for line in lines)
    assert not any(VIEWER in line or OWNER in line for line in lines)
    row = (await sdb.list_patient_members(patient_id=A))[0]
    assert row["mail_deferred_at"]


async def test_deferred_invitation_is_mailed_after_the_window_passes(sdb, sent, monkeypatch):
    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 1)
    pa, pb = await _patient(sdb), await _patient(sdb, B)
    await sharing.invite(sdb, patient=pb, owner_email=STRANGER, invitee_email=VIEWER)
    res = await sharing.invite(sdb, patient=pa, owner_email=OWNER, invitee_email=VIEWER, lang="sk")
    assert len(sent) == 1
    # still busy: the retry waits and writes nothing
    before = await sdb.db.execute_fetchall("SELECT COUNT(*) FROM patient_member_mails")
    assert await sharing.retry_deferred_mails(sdb) == {
        "retry_sent": 0,
        "retry_waiting": 1,
        "retry_failed": 0,
    }
    after = await sdb.db.execute_fetchall("SELECT COUNT(*) FROM patient_member_mails")
    assert list(before) == list(after) and len(sent) == 1
    # the other tenant's mail ages out of the window: the loop mails it
    await _age_out_mails(sdb, B)
    assert (await sharing.retry_deferred_mails(sdb))["retry_sent"] == 1
    assert len(sent) == len(["first", "retried"])
    assert sent[-1][0] == [VIEWER]
    assert "Pozvánka" in sent[1][1]  # the language chosen at the invitation
    row = await sdb.get_patient_member(res["member_id"], patient_id=A)
    assert row["mail_deferred_at"] is None
    # nothing left to do
    assert (await sharing.retry_deferred_mails(sdb))["retry_sent"] == 0


async def test_retry_stops_at_expiry_and_on_revoke(sdb, sent, monkeypatch):
    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 1)
    pa, pb = await _patient(sdb), await _patient(sdb, B)
    await sharing.invite(sdb, patient=pb, owner_email=STRANGER, invitee_email=VIEWER)
    res = await sharing.invite(sdb, patient=pa, owner_email=OWNER, invitee_email=VIEWER)
    await _age_out_mails(sdb, B)
    await sdb.db.execute(
        "UPDATE patient_members SET expires_at = '1999-12-31T23:59:59Z' WHERE id = ?",
        (res["member_id"],),
    )
    await sdb.db.commit()
    assert await sharing.retry_deferred_mails(sdb) == {
        "retry_sent": 0,
        "retry_waiting": 0,
        "retry_failed": 0,
    }
    assert len(sent) == 1


async def test_relay_refusal_is_retried_too(sdb, monkeypatch):
    calls = []

    async def refuse(to, subject, text, **kw):
        calls.append(to)
        return len(calls) > 1  # the first attempt fails, the retry works

    monkeypatch.setattr("oncofiles.mailer.send_mail", refuse)
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER
    )
    assert res["mail"] == "queued"
    assert await _audit_mail(sdb, A) == "deferred"
    assert (await sharing.retry_deferred_mails(sdb))["retry_sent"] == 1
    assert len(calls) == 2


async def test_inbound_loop_runs_the_retry(sdb, sent, monkeypatch):
    import asyncio

    from oncofiles import inbound_loop

    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 1)
    await sharing.invite(sdb, patient=await _patient(sdb, B), owner_email=STRANGER,
                         invitee_email=VIEWER)  # fmt: skip
    await sharing.invite(sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER)
    await _age_out_mails(sdb, B)
    counts = await inbound_loop.inbound_iteration(sdb, asyncio.Semaphore(1))
    assert counts["sharing_retry_sent"] == 1
    assert inbound_loop.summarize(counts)["invitation_mails_retried"] == 1
    assert len(sent) == 2


async def test_busy_and_quiet_address_get_identical_responses(sdb, sent, monkeypatch):
    """Whatever other tenants did with an address, the inviter's answer and
    panel are byte-identical to those for an untouched address."""
    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 1)
    pb = await _patient(sdb, B)
    await sharing.invite(sdb, patient=pb, owner_email=STRANGER, invitee_email="busy@example.test")
    with _caller(OWNER):
        busy = await server.api_members_invite(
            _request(sdb, body={"patient_id": "share-a", "email": "busy@example.test"})
        )
        quiet = await server.api_members_invite(
            _request(sdb, body={"patient_id": "share-a", "email": "quiet@example.test"})
        )
        panel = _body(await server.api_members(_request(sdb, "share-a")))
    assert busy.status_code == quiet.status_code == 200

    def scrub(body: bytes) -> bytes:
        data = json.loads(body)
        data.pop("member_id")
        data.pop("expires_at")
        return json.dumps(data, sort_keys=True).encode()

    assert scrub(busy.body) == scrub(quiet.body) == b'{"mail": "queued", "ok": true}'
    assert busy.headers == quiet.headers
    rows = {m["email"]: m for m in panel["members"]}
    keys = ("status", "role", "accepted_at", "last_used_at", "resent_at", "revoked_at")
    assert [rows["busy@example.test"][k] for k in keys] == [
        rows["quiet@example.test"][k] for k in keys
    ]
    assert set(rows["busy@example.test"]) == set(rows["quiet@example.test"])
    assert "mail_deferred_at" not in rows["busy@example.test"]
    # but on the server the busy one is owed, the quiet one went out
    assert len(sent) == 2
    assert set(sharing.STATUS_BY_CODE) & {"address_daily_limit", "inviter_daily_limit"} == set()


async def test_one_actor_uses_one_unit_of_the_global_budget(sdb, sent, monkeypatch):
    """The global per-address budget counts distinct inviters: one actor's
    many invitations to an address (over several patients) are one unit."""
    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 2)
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_INVITER_ADDRESS_DAY", 10)
    pids = [B]
    for i in range(3):
        pid = f"00000000-0000-4000-8000-00000000d{i:03d}"
        await sdb.db.execute(
            "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
            "VALUES (?,?,?,?)",
            (pid, f"busy-{i}", f"Busy Invented {i}", STRANGER),
        )
        pids.append(pid)
    await sdb.db.commit()
    for pid in pids:
        await sharing.invite(
            sdb, patient=await sdb.get_patient(pid), owner_email=STRANGER, invitee_email=VIEWER
        )
    assert len(sent) == 4  # the actor itself is never held back
    # a second inviter still gets the remaining unit
    await sharing.invite(sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER)
    assert len(sent) == 5
    # a third one does not: the budget is two distinct inviters
    third = await _second_patient_of_owner(sdb, pid="00000000-0000-4000-8000-0000000011c9")
    await sdb.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?",
        ("third-1173@example.test", third.patient_id),
    )
    await sdb.db.commit()
    res = await sharing.invite(
        sdb,
        patient=await sdb.get_patient(third.patient_id),
        owner_email="third-1173@example.test",
        invitee_email=VIEWER,
    )
    assert res["mail"] == "queued" and len(sent) == 5
    assert await _audit_mail(sdb, third.patient_id) == "deferred"


async def test_slot_reservation_is_atomic_under_a_race(sdb, sent, monkeypatch):
    """Two invitations at once with one slot left: exactly one passes."""
    import asyncio

    monkeypatch.setattr(sharing, "MAX_INVITES_PER_DAY", 2)
    p = await _patient(sdb)
    assert (
        await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email="r0@example.test")
    )["ok"]
    results = await asyncio.gather(
        sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email="r1@example.test"),
        sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email="r2@example.test"),
    )
    assert sorted(r.get("code", "ok") for r in results) == ["daily_limit", "ok"]
    assert len(await sdb.list_patient_members(patient_id=A)) == 2
    assert len(sent) == 2


async def test_reservation_statement_alone_never_exceeds_a_cap(sdb):
    """Without the in-process lock (two containers): the one conditional
    INSERT still refuses the slot past the cap."""
    import asyncio

    # only the patient cap binds: one slot; the others are far away
    far = sharing.MAX_INVITES_PER_DAY
    caps = dict.fromkeys(
        (
            "max_per_inviter",
            "max_per_inviter_address",
            "max_per_patient_address",
            "max_global_address_mails",
        ),
        far,
    )
    caps["max_per_patient"] = len(["one slot"])
    args = {
        "patient_id": A,
        "kind": "invite",
        "invited_by_hash": "h-owner",
        "email_hash": "h-addr",
        "now": "2033-04-17T09:41:13Z",
        "since": "2033-04-16T09:41:13Z",
        **caps,
    }
    got = await asyncio.gather(*(sdb.reserve_member_mail(**args) for _ in range(5)))
    assert [g for g in got if g is not None] == [True]


async def test_sharing_off_means_no_invitation_and_no_grant(sdb, sent, monkeypatch):
    member_id = await _invite_and_accept(sdb)
    assert member_id
    monkeypatch.setenv("SHARING_ENABLED", "false")
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email="x@example.test"
    )
    assert res == {"ok": False, "code": "sharing_unavailable"}


async def test_no_holding_secret_fails_closed(sdb, sent, monkeypatch):
    await _invite_and_accept(sdb)
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    assert not sharing.available()
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}


# ── accept / grants / revoke ─────────────────────────────────────────────


async def test_accept_needs_the_invited_mailbox(sdb, sent):
    p = await _patient(sdb)
    await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER)
    assert await _accept(sdb, STRANGER) == 0
    assert await _accept(sdb, "viewerone@example.test") == 0
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}
    assert await _accept(sdb, VIEWER_SIGNIN) == 1
    grants = await sharing.viewer_grants(sdb, VIEWER_SIGNIN, sub_hash=_subh())
    assert list(grants) == [A]


async def test_expired_invitation_is_not_accepted_and_resend_renews(sdb, sent):
    p = await _patient(sdb)
    res = await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER)
    past = "1999-12-31T23:59:59Z"  # long gone
    await sdb.db.execute(
        "UPDATE patient_members SET expires_at = ?, invited_at = ? WHERE id = ?",
        (past, past, res["member_id"]),
    )
    await sdb.db.commit()
    assert (await sharing.list_members(sdb, A))[0]["status"] == "expired"
    assert await _accept(sdb, VIEWER) == 0
    again = await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id=res["member_id"])
    assert again["ok"] and len(sent) == 2
    assert (await sharing.list_members(sdb, A))[0]["status"] == "sent"
    assert await _accept(sdb, VIEWER) == 1


async def test_resend_rules(sdb, sent):
    p = await _patient(sdb)
    res = await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER)
    mid = res["member_id"]
    assert await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id=mid) == {
        "ok": False,
        "code": "resend_too_soon",
    }
    assert (await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id=999))["code"] == (
        "not_found"
    )
    assert (await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id="1"))["code"] == (
        "not_found"
    )
    await _accept(sdb, VIEWER)
    assert (await sharing.resend(sdb, patient=p, owner_email=OWNER, member_id=mid))["code"] == (
        "not_pending"
    )


async def test_member_ids_of_another_patient_are_not_found(sdb, sent):
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER
    )
    other = await _patient(sdb, B)
    assert (
        await sharing.revoke(sdb, patient=other, owner_email=STRANGER, member_id=res["member_id"])
    )["code"] == "not_found"
    assert (await sdb.list_patient_members(patient_id=A))[0]["status"] == "pending"


async def test_revoke_takes_effect_at_once(sdb, sent):
    mid = await _invite_and_accept(sdb)
    assert await sharing.viewer_member(sdb, VIEWER, A, sub_hash=_subh()) == mid
    res = await sharing.revoke(sdb, patient=await _patient(sdb), owner_email=OWNER, member_id=mid)
    assert res == {"ok": True, "member_id": mid}
    assert await sharing.viewer_member(sdb, VIEWER, A, sub_hash=_subh()) is None
    again = await sharing.revoke(sdb, patient=await _patient(sdb), owner_email=OWNER, member_id=mid)
    assert again["already"] is True
    rows = await sdb.list_patient_members(patient_id=A)
    assert rows[0]["status"] == "revoked" and rows[0]["revoked_at"]
    # nothing deleted, a new invitation is possible afterwards
    res2 = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER
    )
    assert res2["ok"]


async def test_archived_patient_grants_nothing(sdb, sent):
    await _invite_and_accept(sdb)
    await sdb.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (A,))
    await sdb.db.commit()
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}


async def test_caregiver_of_the_patient_is_never_a_viewer_grant(sdb, sent):
    await _invite_and_accept(sdb)
    await sdb.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (f"{OWNER},{VIEWER}", A)
    )
    await sdb.db.commit()
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}


async def test_last_used_at_most_once_an_hour(sdb, sent):
    mid = await _invite_and_accept(sdb)
    await sharing.note_used(sdb, mid)
    first = (await sdb.get_patient_member(mid, patient_id=A))["last_used_at"]
    assert first
    await sdb.db.execute("UPDATE patient_members SET last_used_at = 'x' WHERE id = ?", (mid,))
    await sdb.db.commit()
    await sharing.note_used(sdb, mid)  # throttled in memory: no write
    assert (await sdb.get_patient_member(mid, patient_id=A))["last_used_at"] == "x"
    sharing._touched.clear()
    recent = (datetime.now(UTC) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await sdb.db.execute("UPDATE patient_members SET last_used_at = ? WHERE id = ?", (recent, mid))
    await sdb.db.commit()
    await sharing.note_used(sdb, mid)  # throttled in SQL (another container)
    assert (await sdb.get_patient_member(mid, patient_id=A))["last_used_at"] == recent


async def test_list_members_decrypts_and_shows_status(sdb, sent):
    await _invite_and_accept(sdb)
    await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email="dr@example.test"
    )
    members = await sharing.list_members(sdb, A)
    assert [(m["email"], m["status"]) for m in members] == [
        ("dr@example.test", "sent"),
        (VIEWER, "accepted"),
    ]


async def test_copied_address_blob_never_opens_under_another_row(sdb, sent):
    await sharing.invite(sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER)
    row = (await sdb.list_patient_members(patient_id=A))[0]
    assert sharing.open_email(row["email_enc"], A, row["row_uuid"]) == VIEWER
    assert sharing.open_email(row["email_enc"], B, row["row_uuid"]) is None
    assert sharing.open_email(row["email_enc"], A, "another-uuid") is None


# ── dashboard ────────────────────────────────────────────────────────────


def _request(db, patient_id=None, *, body=None, path_params=None):
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = path_params or {}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body or {})
    return request


@contextmanager
def _caller(email):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_get_dashboard_sub_hash", return_value=_subh()),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=False),
    ):
        yield


def _body(resp):
    return json.loads(resp.body)


async def test_viewer_reads_the_allowed_routes(sdb, sent):
    await _invite_and_accept(sdb)
    with _caller(VIEWER):
        docs = await server.api_documents(_request(sdb, "share-a"))
        assert docs.status_code == 200
        assert [d["filename"] for d in _body(docs)["documents"]] == [
            "20310311_A_SynthClinic_Labs_ShareA.pdf"
        ]
        ctx = await server.api_patient_context(_request(sdb, "share-a"))
        assert ctx.status_code == 200
        doc_id = _body(docs)["documents"][0]["id"]
        detail = await server.api_doc_detail(
            _request(sdb, "share-a", path_params={"doc_id": str(doc_id)})
        )
        assert detail.status_code == 200


async def test_viewer_never_sees_a_quarantine_origin(sdb, sent):
    """#1618: the origin mark is caregiver-only, like the quarantine card."""
    from oncofiles import inbound_quarantine

    await _invite_and_accept(sdb)
    called = []

    async def _origin(*a, **k):
        called.append(1)
        return {"kind": "quarantine_approved", "reason": "unknown_sender", "approved_at": "x"}

    with _caller(VIEWER), patch.object(inbound_quarantine, "document_origin", _origin):
        docs = await server.api_documents(_request(sdb, "share-a"))
        doc_id = _body(docs)["documents"][0]["id"]
        detail = await server.api_doc_detail(
            _request(sdb, "share-a", path_params={"doc_id": str(doc_id)})
        )
    assert detail.status_code == 200
    assert _body(detail)["origin"] is None and called == []
    # the owner (caregiver) does get it
    with _caller(OWNER), patch.object(inbound_quarantine, "document_origin", _origin):
        detail = await server.api_doc_detail(
            _request(sdb, "share-a", path_params={"doc_id": str(doc_id)})
        )
    assert _body(detail)["origin"]["kind"] == "quarantine_approved"


async def test_stranger_and_revoked_viewer_read_nothing(sdb, sent):
    mid = await _invite_and_accept(sdb)
    with _caller(STRANGER):
        assert (await server.api_patient_context(_request(sdb, "share-a"))).status_code == 404
    await sharing.revoke(sdb, patient=await _patient(sdb), owner_email=OWNER, member_id=mid)
    with _caller(VIEWER):
        assert (await server.api_patient_context(_request(sdb, "share-a"))).status_code == 404
        docs = await server.api_documents(_request(sdb, "share-a"))
        assert _body(docs)["documents"] == []


@pytest.mark.parametrize(
    "route",
    [
        "api_patient_export",
        "api_inbound_address",
        "api_inbound_quarantine",
        "api_members",
        "api_gdrive_folders",
        "api_patient_budget",
        "api_chat_conversations",
        "api_trial_status",
        "status",
    ],
)
async def test_viewer_is_refused_on_every_other_read_route(sdb, sent, route):
    await _invite_and_accept(sdb)
    from starlette.exceptions import HTTPException

    fn = getattr(server, route)
    with _caller(VIEWER):
        try:
            resp = await fn(_request(sdb, "share-a"))
        except HTTPException as exc:  # a hidden route (chat off): the unknown-path 404
            assert exc.status_code == 404
            return
    if resp.status_code == 200:
        # a list route falls back to the caller's own patient: none → nothing of A's
        text = resp.body.decode()
        assert "Synthia" not in text and "ShareA" not in text and A not in text, (route, text)
    else:
        assert resp.status_code in (400, 403, 404), (route, resp.status_code)


async def test_patient_list_shows_shared_group_without_owner_address(sdb, sent):
    await _invite_and_accept(sdb)
    with _caller(VIEWER):
        resp = await server.api_list_patients(_request(sdb))
    data = _body(resp)
    assert data["own"] == [] and data["admin"] == []
    assert [p["patient_id"] for p in data["shared"]] == [A]
    assert data["shared"][0]["role"] == "viewer"
    assert data["shared"][0]["ai_connector"] is False  # off until the owner allows it (#1217)
    assert "caregiver_email" not in data["shared"][0]
    assert OWNER not in resp.body.decode()


async def test_owner_routes_list_invite_resend_revoke(sdb, sent):
    with _caller(OWNER):
        resp = await server.api_members_invite(
            _request(sdb, body={"patient_id": "share-a", "email": VIEWER, "lang": "en"})
        )
        assert resp.status_code == 200, resp.body
        mid = _body(resp)["member_id"]
        listing = _body(await server.api_members(_request(sdb, "share-a")))
        assert listing["enabled"] is True
        assert [m["email"] for m in listing["members"]] == [VIEWER]
        too_soon = await server.api_members_resend(
            _request(sdb, body={"patient_id": "share-a", "member_id": mid})
        )
        assert too_soon.status_code == 429
        rev = await server.api_members_revoke(
            _request(sdb, body={"patient_id": "share-a", "member_id": mid})
        )
        assert rev.status_code == 200


async def test_members_routes_refuse_viewer_and_stranger(sdb, sent):
    await _invite_and_accept(sdb)
    for who in (VIEWER, STRANGER):
        with _caller(who):
            assert (await server.api_members(_request(sdb, "share-a"))).status_code == 404
            for fn in (
                server.api_members_invite,
                server.api_members_resend,
                server.api_members_revoke,
            ):
                resp = await fn(
                    _request(
                        sdb,
                        body={"patient_id": "share-a", "email": "x@example.test", "member_id": 1},
                    )
                )
                assert resp.status_code == 404, (who, fn.__name__)
    assert len(await sdb.list_patient_members(patient_id=A)) == 1


async def test_members_route_says_disabled_while_off(sdb, sent, monkeypatch):
    monkeypatch.setenv("SHARING_ENABLED", "false")
    with _caller(OWNER):
        resp = await server.api_members(_request(sdb, "share-a"))
    assert _body(resp) == {"enabled": False}


async def test_sign_in_never_accepts_by_itself(sdb, sent):
    await sharing.invite(sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER)
    request = MagicMock()
    request.json = AsyncMock(return_value={"credential": "synthetic"})
    request.app.state.fastmcp_server._lifespan_result = {"db": sdb}
    request.headers = {}
    verified = MagicMock(code=None, claims={"email": VIEWER_SIGNIN, "email_verified": True})
    with (
        patch.object(server, "MCP_BEARER_TOKEN", "synthetic-bearer"),
        patch.object(server, "GOOGLE_OAUTH_CLIENT_ID", "synthetic-client"),
        patch("oncofiles.google_id_token.verify", return_value=verified),
        patch.object(server, "_check_rate_limit", return_value=None),
    ):
        resp = await server.dashboard_verify(request)
    assert resp.status_code == 200
    # a sign-in only marks the invitation seen: nothing is granted yet
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}
    row = (await sdb.list_patient_members(patient_id=A))[0]
    assert row["status"] == "pending" and row["seen_at"]


# ── MCP ──────────────────────────────────────────────────────────────────


class _Ctx:
    def __init__(self, db):
        self.request_context = MagicMock()
        self.request_context.lifespan_context = {"db": db}


@contextmanager
def _mcp_viewer(member_id: int, *, tool: str, bound: str = A):
    from oncofiles.patient_middleware import _current_patient_id, _current_tool_name
    from oncofiles.persistent_oauth import _verified_caller_email, _verified_viewer_grants

    tokens = [
        (_verified_caller_email, _verified_caller_email.set(VIEWER)),
        (_verified_viewer_grants, _verified_viewer_grants.set(((A, member_id),))),
        (_current_patient_id, _current_patient_id.set(bound)),
        (_current_tool_name, _current_tool_name.set(tool)),
    ]
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


async def test_mcp_resolver_grants_viewer_only_for_viewer_tools(sdb, sent):
    from oncofiles.tools._helpers import _get_patient_id, _resolve_patient_id

    mid = await _invite_and_accept(sdb)
    with _mcp_viewer(mid, tool="list_documents"):
        assert await _resolve_patient_id("share-a", _Ctx(sdb)) == A
        assert _get_patient_id() == A
    with _mcp_viewer(mid, tool="update_document_category"):
        with pytest.raises(ValueError, match="not found or access denied"):
            await _resolve_patient_id("share-a", _Ctx(sdb))
        with pytest.raises(ValueError):
            _get_patient_id()
    with _mcp_viewer(mid, tool="list_documents"), pytest.raises(ValueError):
        await _resolve_patient_id("share-b", _Ctx(sdb))


async def test_mcp_accessible_patients_lists_viewed_patient(sdb, sent):
    from oncofiles.tools import patient as patient_tools

    mid = await _invite_and_accept(sdb)
    with _mcp_viewer(mid, tool="list_patients"):
        out = json.loads(await patient_tools.list_patients(_Ctx(sdb)))
    assert [(p["slug"], p.get("access")) for p in out] == [("share-a", "viewer")]


async def test_middleware_hides_viewed_patient_from_non_viewer_tools(sdb, sent):
    from oncofiles.patient_middleware import (
        PatientResolutionMiddleware,
        get_current_patient_id,
        get_current_tool_name,
    )
    from oncofiles.persistent_oauth import _verified_patient_id, _verified_viewer_grants

    mid = await _invite_and_accept(sdb)
    seen = {}

    async def call_next(context):
        seen["pid"] = get_current_patient_id()
        seen["tool"] = get_current_tool_name()
        return "ok"

    mw = PatientResolutionMiddleware()
    for tool, expected in (
        ("list_documents", A),
        ("upload_document", NO_PATIENT_ACCESS_SENTINEL),
        ("delete_document", NO_PATIENT_ACCESS_SENTINEL),
        ("export_manifest", NO_PATIENT_ACCESS_SENTINEL),
    ):
        context = MagicMock()
        context.message.name = tool
        context.fastmcp_context.request_context.lifespan_context = {"db": sdb, "transport": "http"}
        t1 = _verified_patient_id.set(A)
        t2 = _verified_viewer_grants.set(((A, mid),))
        try:
            await mw.on_call_tool(context, call_next)
        finally:
            _verified_viewer_grants.reset(t2)
            _verified_patient_id.reset(t1)
        assert seen == {"pid": expected, "tool": tool}, tool


# ── security review follow-ups (#1183) ───────────────────────────────────


async def _owed_invitation(sdb, monkeypatch):
    """An invitation whose mail is owed (the global budget is full), with the
    other tenant's mail already out of the window: the next retry may send."""
    monkeypatch.setattr(sharing, "MAX_GLOBAL_MAILS_PER_ADDRESS_DAY", 1)
    await sharing.invite(
        sdb, patient=await _patient(sdb, B), owner_email=STRANGER, invitee_email=VIEWER
    )
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER
    )
    await _age_out_mails(sdb, B)
    return res["member_id"]


async def _live_slots(db, pid):
    async with db.db.execute(
        "SELECT COUNT(*) FROM patient_member_mails WHERE patient_id = ? AND released_at IS NULL",
        (pid,),
    ) as cur:
        return (await cur.fetchone())[0]


async def test_retry_never_sends_after_a_revoke(sdb, sent, monkeypatch):
    mid = await _owed_invitation(sdb, monkeypatch)
    await sharing.revoke(sdb, patient=await _patient(sdb), owner_email=OWNER, member_id=mid)
    out = await sharing.retry_deferred_mails(sdb)
    assert out["retry_sent"] == 0 and len(sent) == 1


async def test_retry_claim_hits_exactly_one_row_only_while_pending(sdb, sent, monkeypatch):
    mid = await _owed_invitation(sdb, monkeypatch)
    now = sharing._iso(sharing._now())
    assert await sdb.claim_deferred_member(mid, patient_id=A, now=now)
    assert not await sdb.claim_deferred_member(mid, patient_id=B, now=now)
    await sdb.revoke_patient_member(mid, patient_id=A, revoked_at=now)
    assert not await sdb.claim_deferred_member(mid, patient_id=A, now=now)


async def test_revoke_waits_for_a_running_send(sdb, monkeypatch):
    """A revoke issued while the retry is sending is serialised behind it."""
    import asyncio

    gate = asyncio.Event()
    state = {"retry": False, "events": []}

    async def send(to, subject, text, **kw):
        if state["retry"]:
            state["events"].append("send-start")
            await gate.wait()
            state["events"].append("send-end")
        return True

    monkeypatch.setattr("oncofiles.mailer.send_mail", send)
    mid = await _owed_invitation(sdb, monkeypatch)
    state["retry"] = True
    retry = asyncio.create_task(sharing.retry_deferred_mails(sdb))
    await asyncio.sleep(0.05)
    patient = await _patient(sdb)
    revoke = asyncio.create_task(
        sharing.revoke(sdb, patient=patient, owner_email=OWNER, member_id=mid)
    )
    await asyncio.sleep(0.05)
    assert not revoke.done()  # held by the lock while the send runs
    gate.set()
    await asyncio.gather(retry, revoke)
    assert state["events"] == ["send-start", "send-end"]
    assert (await sdb.get_patient_member(mid, patient_id=A))["status"] == "revoked"


async def test_ambiguous_failure_consumes_the_slot_and_an_attempt(sdb, monkeypatch):
    calls = []

    async def refuse(to, subject, text, **kw):
        calls.append(to)
        return len(calls) == 1  # the stranger's first mail goes, every later one fails

    monkeypatch.setattr("oncofiles.mailer.send_mail", refuse)
    mid = await _owed_invitation(sdb, monkeypatch)
    before = await _live_slots(sdb, A)
    out = await sharing.retry_deferred_mails(sdb)
    assert out["retry_failed"] == 1
    assert await _live_slots(sdb, A) == before + 1  # the attempted send keeps its slot
    row = await sdb.get_patient_member(mid, patient_id=A)
    assert row["mail_attempts"] == 1 and row["mail_deferred_at"] and not row["mail_failed_at"]


async def test_no_more_retries_after_the_attempt_limit(sdb, monkeypatch):
    calls = []

    async def refuse(to, subject, text, **kw):
        calls.append(to)
        return len(calls) == 1

    monkeypatch.setattr("oncofiles.mailer.send_mail", refuse)
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_PATIENT_ADDRESS_DAY", 50)
    monkeypatch.setattr(sharing, "MAX_MAILS_PER_INVITER_ADDRESS_DAY", 50)
    mid = await _owed_invitation(sdb, monkeypatch)
    for _ in range(sharing.MAX_MAIL_ATTEMPTS):
        assert (await sharing.retry_deferred_mails(sdb))["retry_failed"] == 1
    sent_before = len(calls)
    assert await sharing.retry_deferred_mails(sdb) == {
        "retry_sent": 0,
        "retry_waiting": 0,
        "retry_failed": 0,
    }
    assert len(calls) == sent_before  # no further attempt
    row = await sdb.get_patient_member(mid, patient_id=A)
    assert row["mail_attempts"] == sharing.MAX_MAIL_ATTEMPTS and row["mail_failed_at"]
    # the inviter sees no change; Resend resets the attempts (through the caps)
    assert (await sharing.list_members(sdb, A))[0]["status"] == "sent"
    await sdb.db.execute(
        "UPDATE patient_members SET invited_at = '1999-12-31T23:59:59Z', resent_at = NULL "
        "WHERE id = ?",
        (mid,),
    )
    await sdb.db.commit()
    res = await sharing.resend(sdb, patient=await _patient(sdb), owner_email=OWNER, member_id=mid)
    assert res["mail"] == "queued"
    row = await sdb.get_patient_member(mid, patient_id=A)
    assert row["mail_failed_at"] is None


async def test_missing_relay_or_unreadable_address_consumes_nothing(sdb, sent, monkeypatch):
    mid = await _owed_invitation(sdb, monkeypatch)
    before = await _live_slots(sdb, A)
    monkeypatch.setattr("oncofiles.mailer.is_configured", lambda: False)
    assert (await sharing.retry_deferred_mails(sdb))["retry_waiting"] == 1
    row = await sdb.get_patient_member(mid, patient_id=A)
    assert row["mail_attempts"] == 0  # not configured: no attempt counted
    monkeypatch.setattr("oncofiles.mailer.is_configured", lambda: True)
    await sdb.db.execute("UPDATE patient_members SET email_enc = x'00' WHERE id = ?", (mid,))
    await sdb.db.commit()
    assert (await sharing.retry_deferred_mails(sdb))["retry_failed"] == 1
    assert await _live_slots(sdb, A) == before and len(sent) == 1


async def test_released_slot_does_not_count(sdb):
    far = sharing.MAX_INVITES_PER_DAY
    args = {
        "patient_id": A,
        "kind": "retry",
        "invited_by_hash": "h-owner",
        "email_hash": "h-addr",
        "now": "2033-04-17T09:41:13Z",
        "since": "2033-04-16T09:41:13Z",
        "max_per_inviter": far,
        "max_per_inviter_address": far,
        "max_per_patient_address": far,
        "max_global_address_mails": far,
        "max_per_patient": len(["one"]),
    }
    slot = await sdb.reserve_member_mail(**args, with_id=True)
    assert slot is not None
    assert await sdb.reserve_member_mail(**args) is None
    assert await sdb.release_member_mail(slot[0], now="2033-04-17T09:42:13Z")
    assert await sdb.reserve_member_mail(**args) is True


async def test_viewer_reads_are_audited_once_per_session_and_hour(sdb, sent):
    from oncofiles import dashboard_audit

    dashboard_audit._read_seen.clear()  # process-wide dedupe from other tests
    await _invite_and_accept(sdb)
    with _caller(VIEWER):
        for _ in range(3):
            await server.api_documents(_request(sdb, "share-a"))
            await server.api_patient_context(_request(sdb, "share-a"))
    async with sdb.db.execute(
        "SELECT event, is_admin, target_patient_id FROM dashboard_access_log "
        "WHERE event = 'patient_read'"
    ) as cur:
        rows = [tuple(r) for r in await cur.fetchall()]
    assert rows == [("patient_read", 0, A)]


def test_tool_rate_bucket_is_per_oauth_caller(monkeypatch):
    from oncofiles import patient_middleware
    from oncofiles.persistent_oauth import _verified_caller_email

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1173")
    assert patient_middleware._caller_bucket() is None  # bearer / stdio: patient key
    keys = []
    for email in (OWNER, VIEWER):
        tok = _verified_caller_email.set(email)
        try:
            keys.append(patient_middleware._caller_bucket())
        finally:
            _verified_caller_email.reset(tok)
    assert all(keys) and keys[0] != keys[1]
    assert OWNER not in keys[0] and VIEWER not in keys[1]


async def test_viewer_cannot_starve_the_owner_tool_bucket(sdb, monkeypatch):
    from oncofiles import patient_middleware
    from oncofiles.persistent_oauth import _verified_caller_email, _verified_patient_id

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1173")
    monkeypatch.setattr(patient_middleware, "_TOOL_RATE_LIMIT", 2)
    patient_middleware._tool_call_times.clear()

    async def call_next(context):
        return "ok"

    async def call(email):
        context = MagicMock()
        context.message.name = "list_documents"
        context.fastmcp_context.request_context.lifespan_context = {
            "db": sdb,
            "transport": "http",
        }
        t1, t2 = _verified_patient_id.set(A), _verified_caller_email.set(email)
        try:
            return await patient_middleware.PatientResolutionMiddleware().on_call_tool(
                context, call_next
            )
        finally:
            _verified_caller_email.reset(t2)
            _verified_patient_id.reset(t1)

    for _ in range(5):
        await call(VIEWER)  # the viewer exhausts ITS bucket
    assert await call(OWNER) == "ok"
    assert await call(OWNER) == "ok"
    patient_middleware._tool_call_times.clear()


# ── explicit acceptance (review of #1183) ────────────────────────────────


async def test_invitee_card_and_explicit_accept_decline_routes(sdb, sent):
    other = await _second_patient_of_owner(sdb)
    p = await _patient(sdb)
    await sharing.invite(sdb, patient=p, owner_email=OWNER, invitee_email=VIEWER)
    await sharing.invite(sdb, patient=other, owner_email=OWNER, invitee_email=VIEWER)
    with _caller(VIEWER_SIGNIN):
        card = _body(await server.api_invitations(_request(sdb)))["invitations"]
        assert [c["patient_name"] for c in card] == ["Synthia Invented", "Cora Invented"]
        assert all(set(c) == {"id", "patient_name", "invited_at", "expires_at"} for c in card)
        assert OWNER not in json.dumps(card)
        acc = await server.api_invitations_accept(_request(sdb, body={"member_id": card[0]["id"]}))
        assert acc.status_code == 200
        again = await server.api_invitations_accept(
            _request(sdb, body={"member_id": card[0]["id"]})
        )
        assert again.status_code == 200 and _body(again)["already"] is True
        dec = await server.api_invitations_decline(_request(sdb, body={"member_id": card[1]["id"]}))
        assert dec.status_code == 200
        assert _body(
            await server.api_invitations_decline(_request(sdb, body={"member_id": card[1]["id"]}))
        )["already"]
        # the other decision on a decided invitation: the one not_found
        cross = await server.api_invitations_accept(
            _request(sdb, body={"member_id": card[1]["id"]})
        )
        assert cross.status_code == 404
        assert _body(await server.api_invitations(_request(sdb)))["invitations"] == []
    assert list(await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh())) == [A]
    # the owner sees the decline
    members = await sharing.list_members(sdb, other.patient_id)
    assert members[0]["status"] == "declined"


async def test_only_the_invited_account_can_decide(sdb, sent):
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER
    )
    for who in (STRANGER, OWNER, "viewerone@example.test"):
        with _caller(who):
            r = await server.api_invitations_accept(
                _request(sdb, body={"member_id": res["member_id"]})
            )
            assert r.status_code == 404, who
            assert _body(await server.api_invitations(_request(sdb)))["invitations"] == []
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}


async def test_invitation_routes_refuse_the_operator_bearer_and_cross_origin(sdb, sent):
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=VIEWER
    )
    with (
        patch.object(server, "_get_dashboard_email", return_value=None),
        patch.object(server, "_check_bearer", return_value=None),
    ):
        r = await server.api_invitations_accept(_request(sdb, body={"member_id": res["member_id"]}))
        assert r.status_code == 403
    with _caller(VIEWER):
        req = _request(sdb, body={"member_id": res["member_id"]})
        req.headers = {
            "authorization": "Bearer session:synthetic",
            "origin": "https://evil.example.test",
            "host": "oncofiles.test",
        }
        assert (await server.api_invitations_accept(req)).status_code == 403
    assert await sharing.viewer_grants(sdb, VIEWER, sub_hash=_subh()) == {}


async def test_caregiver_of_one_patient_who_views_another_keeps_own_default(sdb, sent):
    from oncofiles.persistent_oauth import PersistentOAuthProvider, _verified_viewer_grants

    # STRANGER is the caregiver of B and views A
    res = await sharing.invite(
        sdb, patient=await _patient(sdb), owner_email=OWNER, invitee_email=STRANGER
    )
    await sharing.decide(sdb, STRANGER, res["member_id"], accept=True, sub_hash=_subh())
    provider = PersistentOAuthProvider(db=sdb, base_url="https://oncofiles.example.test")
    tok = _verified_viewer_grants.set(((A, res["member_id"]),))
    try:
        assert await provider._resolve_oauth_patient(user_email=STRANGER) == B
        await sdb.set_patient_selection(STRANGER, A)  # even a stored selection
        assert await provider._resolve_oauth_patient(user_email=STRANGER) == B
    finally:
        _verified_viewer_grants.reset(tok)


async def test_viewer_only_account_has_no_default_patient(sdb, sent):
    from oncofiles.persistent_oauth import PersistentOAuthProvider, _verified_viewer_grants

    mid = await _invite_and_accept(sdb)
    provider = PersistentOAuthProvider(db=sdb, base_url="https://oncofiles.example.test")
    tok = _verified_viewer_grants.set(((A, mid),))
    try:
        assert await provider._resolve_oauth_patient(user_email=VIEWER) == (
            NO_PATIENT_ACCESS_SENTINEL
        )
        await sdb.set_patient_selection(VIEWER, A)  # explicit select_patient
        assert await provider._resolve_oauth_patient(user_email=VIEWER) == A
    finally:
        _verified_viewer_grants.reset(tok)


async def test_dashboard_never_defaults_to_a_viewed_patient(sdb, sent):
    await _invite_and_accept(sdb)
    with _caller(VIEWER):
        # no patient named: no implicit default (nothing of A's)
        docs = await server.api_documents(_request(sdb))
        assert _body(docs)["documents"] == []
        # named explicitly: readable
        named = await server.api_documents(_request(sdb, "share-a"))
        assert len(_body(named)["documents"]) == 1
        # and listed for the selector
        assert [
            p["patient_id"] for p in _body(await server.api_list_patients(_request(sdb)))["shared"]
        ] == [A]
