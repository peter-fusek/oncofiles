"""#1136 security follow-ups: the verified recipient set at sign-in, the
operator one-off send, and strict addresses (no parser differential between
the hash check and the relay).

Synthetic only: invented addresses at example.com, a clock fixed in 2031.
No network: SMTP is ``tests/fake_smtp.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from oncofiles import lifecycle_mail, server
from oncofiles.database import Database
from tests import fake_smtp
from tests.test_1136_lifecycle_mail import (  # noqa: F401 - fixtures re-used
    CARER,
    PID,
    _create,
    _messages,
    _setup,
    api,
    env,
)


@pytest.fixture
def smtp(monkeypatch):
    return fake_smtp.install(monkeypatch)


CRAFTED = (
    "victim@example.com <attacker1136@example.net>",
    "a%b@example.com",
    "a@b@example.com",
    "a!b@example.com",
    "victim@example.com;attacker@example.net",
    "victim@example.com, ",
    "victim @example.com",
    '"victim"@example.com',
    "victim@example",
    "victim@-example.com",
    "victim@exa mple.com",
    "victim@example.com\n",
    "<victim@example.com>",
    "victim@[127.0.0.1]",
)


# ── strict addresses ─────────────────────────────────────────────────────


@pytest.mark.parametrize("crafted", CRAFTED)
def test_crafted_addresses_are_not_strict(crafted):
    assert lifecycle_mail.strict_address(crafted) is None
    assert lifecycle_mail.recipient_hash(crafted) is None


@pytest.mark.parametrize(
    "good", ("jana.lifecycle1136@example.com", "a+tag@mail.example.co.uk", "x_y-z@ex-ample.org")
)
def test_plain_addresses_are_strict(good):
    assert lifecycle_mail.strict_address(good) == good
    assert lifecycle_mail.recipient_hash(good)


def test_caregiver_lists_are_checked_per_entry():
    assert lifecycle_mail.caregiver_email_error("a1136@example.com, b1136@example.com") is None
    assert lifecycle_mail.caregiver_email_error("a1136@example.com, a%b@example.com")
    assert lifecycle_mail.caregiver_email_error("a1136@example.com,,b1136@example.com")
    assert lifecycle_mail.caregiver_email_error("   ")


@pytest.mark.parametrize("crafted", CRAFTED[:5])
async def test_crafted_caregiver_gets_no_mail_even_with_a_matching_hash(db, smtp, crafted):
    """Even if the stored hash equals the hash the crafted string would have
    produced under a lax parser, nothing is sent (``recipient_invalid``)."""
    await _setup(db)  # a verified hash of CARER exists
    await db.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (crafted, PID)
    )
    await db.db.commit()
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "not_eligible"
    assert lifecycle_mail.counters().get("recipient_invalid") == 2
    assert _messages(smtp) == []
    assert not await lifecycle_mail.record_verified_recipient(db, PID, crafted)


async def test_mail_goes_to_the_exact_verified_address(db, smtp):
    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    ((msg, to),) = [(m, t) for inst in smtp for m, t in inst.sent]
    assert to == [CARER] and msg["To"] == CARER


@pytest.mark.usefixtures("api")
@pytest.mark.parametrize("crafted", CRAFTED[:6])
async def test_create_patient_rejects_malformed_caregiver(db, crafted):
    status, body = await _create(db, "synth1136-bad-cg", caregiver_email=crafted)
    assert status == 400 and "caregiver_email" in body["error"]
    assert await db.get_patient_by_slug("synth1136-bad-cg") is None


@pytest.mark.usefixtures("api")
async def test_create_patient_multi_caregiver_lists_only_for_an_admin(db, monkeypatch):
    # security review 2026-12-15: a non-admin may name only themself; an
    # admin (or the operator) may still create a multi-caregiver patient
    status, body = await _create(
        db, "synth1136-multi", caregiver_email=f"{CARER}, second1136@example.com"
    )
    assert status == 400 and body["error"] == "caregiver_email_must_be_you"
    monkeypatch.setattr(server, "_dashboard_caller", lambda req: (CARER, True))
    status, _ = await _create(
        db, "synth1136-multi", caregiver_email=f"{CARER}, second1136@example.com"
    )
    assert status == 201


# ── verified recipient at sign-in ────────────────────────────────────────


async def _consent(db: Database, pid: str, email: str) -> None:
    from oncofiles.secrets_keys import caller_email_hash

    await db.db.execute(
        "INSERT INTO patient_consents (patient_id, consent_version, caller_email_hash, "
        "is_admin, kind) VALUES (?, 'synthetic-1136', ?, 0, 'wizard')",
        (pid, caller_email_hash(email)),
    )
    await db.db.commit()


async def test_sign_in_verifies_your_own_patient(db, smtp):
    await _setup(db, verified=False)
    await _consent(db, PID, CARER)  # this caregiver created the patient
    other = "00000000-0000-4000-8000-00000000d136"
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (other, "synth-1136-d", "Invented Second", "first1136@example.com, " + CARER),
    )
    await db.db.commit()
    await _consent(db, other, CARER)
    assert await lifecycle_mail.note_sign_in(db, CARER) == 1
    assert await db.get_lifecycle_recipient_hash(patient_id=PID) == (
        lifecycle_mail.recipient_hash(CARER)
    )
    # only where the signed-in address is the FIRST caregiver
    assert await db.get_lifecycle_recipient_hash(patient_id=other) is None
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"


async def test_sign_in_never_verifies_an_attacker_created_patient(db, smtp):
    """An attacker creates a patient listing the victim as caregiver: the
    victim signing in does not make the victim's address a mail target."""
    await _setup(db, verified=False)
    await _consent(db, PID, "attacker1136@example.net")
    assert await lifecycle_mail.note_sign_in(db, CARER) == 0
    assert await db.get_lifecycle_recipient_hash(patient_id=PID) is None
    assert lifecycle_mail.counters().get("sign_in_not_creator") == 1


async def test_sign_in_needs_a_consent_row_after_the_cutoff(db):
    await _setup(db, verified=False)  # created in 2031, no consent row
    assert await lifecycle_mail.note_sign_in(db, CARER) == 0
    assert await db.get_lifecycle_recipient_hash(patient_id=PID) is None


async def test_sign_in_verifies_a_legacy_patient_before_the_cutoff(db):
    await _setup(db, verified=False, created="2026-11-01 08:15:00")  # no consent row
    assert await lifecycle_mail.note_sign_in(db, CARER) == 1
    assert await db.get_lifecycle_recipient_hash(patient_id=PID) == (
        lifecycle_mail.recipient_hash(CARER)
    )


async def test_sign_in_never_overwrites_a_verified_recipient(db):
    await _setup(db)
    before = await db.get_lifecycle_recipient_hash(patient_id=PID)
    await db.update_patient(PID, caregiver_email="new1136@example.com, " + CARER)
    assert await lifecycle_mail.note_sign_in(db, "new1136@example.com") == 0
    assert await db.get_lifecycle_recipient_hash(patient_id=PID) == before


def test_dashboard_verify_notes_the_sign_in():
    src = Path(server.__file__).read_text(encoding="utf-8")
    body = src.partition("async def dashboard_verify")[2].partition("\nasync def ")[0]
    assert "lifecycle_mail.note_sign_in(audit_db, email)" in body


# ── operator one-off send ────────────────────────────────────────────────


def _ctx(db: Database) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db, "files": MagicMock()}
    return ctx


@pytest.mark.usefixtures("admin_scope")
async def test_operator_send_ignores_since_and_logs(db, smtp):
    from oncofiles.tools import patient as patient_tools

    await _setup(db, created="2030-06-01 08:15:00")  # before LIFECYCLE_MAILS_SINCE
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"  # automatic path
    dry = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136"))
    assert dry["result"] == "would_send" and dry["dry_run"] is True
    assert _messages(smtp) == []
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert out["result"] == "sent"
    (msg,) = _messages(smtp)
    assert msg["X-Mailin-Tag"] == "lifecycle_welcome" and msg["To"] == CARER
    again = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert again["result"] == "refused" and again["code"] == "already_sent"
    async with db.db.execute(
        "SELECT input_summary, output_summary FROM activity_log "
        "WHERE tool_name = 'lifecycle_send' ORDER BY id"
    ) as cur:
        rows = await cur.fetchall()
    assert len(rows) == 2
    assert all(CARER not in "".join(r) for r in rows)
    assert json.loads(rows[0][1])["result"] == "sent"


@pytest.mark.usefixtures("admin_scope")
async def test_operator_send_refusals(db, smtp, monkeypatch):
    from oncofiles.tools import patient as patient_tools

    await _setup(db, verified=False)
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert out["code"] == "recipient_unverified"
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", kind="digest"))
    assert out["code"] == "unsupported_kind"
    await db.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (CRAFTED[0], PID)
    )
    await db.db.commit()
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert out["code"] == "recipient_invalid"
    monkeypatch.setenv(lifecycle_mail.ENABLED_ENV, "false")
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert out["code"] == "disabled"
    assert _messages(smtp) == []


async def test_operator_send_is_admin_only(db, smtp):
    from oncofiles.tools import patient as patient_tools

    await _setup(db)
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert "error" in out and _messages(smtp) == []


def test_lifecycle_send_is_an_operator_tool():
    from oncofiles import tool_surface

    assert "lifecycle_send" in tool_surface.OPERATOR_TOOLS
    assert "lifecycle_send" not in tool_surface.USER_TOOLS


def test_fake_smtp_is_the_transport():
    assert fake_smtp.SMTP_ENV["SMTP_HOST"].endswith(".invalid")


@pytest.mark.parametrize("crafted", CRAFTED[:6])
async def test_update_patient_never_stores_a_crafted_caregiver(db, crafted):
    await _setup(db)
    with pytest.raises(ValueError):
        await db.update_patient(PID, caregiver_email=crafted)
    assert (await db.get_patient(PID)).caregiver_email == CARER
    await db.update_patient(PID, caregiver_email=f"{CARER}, second1136@example.com")
    assert (await db.get_patient(PID)).caregiver_email.startswith(CARER)


# ── operator re-send (maintainer decision 2026-12-05) ────────────────────


async def _welcome_row(db: Database) -> dict:
    return await db.lifecycle_mail_state(patient_id=PID, kind="welcome")


@pytest.mark.usefixtures("admin_scope")
async def test_operator_resend_sends_once_per_call_and_counts(db, smtp):
    from oncofiles.tools import patient as patient_tools

    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    first = (await _welcome_row(db))["sent_at"]
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False))
    assert out["code"] == "already_sent"
    dry = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", resend=True))
    assert dry["result"] == "would_resend" and len(_messages(smtp)) == 1
    for n in (1, 2):
        out = json.loads(
            await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False, resend=True)
        )
        assert out["result"] == "resent" and out["resend"] is True
        row = await _welcome_row(db)
        assert row["resend_count"] == n and row["resent_at"] and row["sent_at"] == first
        assert row["sent_count"] == 1
    assert len(_messages(smtp)) == 3
    assert "resend" in _messages(smtp)[-1]["X-Mailin-Tag"]
    async with db.db.execute(
        "SELECT input_summary FROM activity_log WHERE tool_name = 'lifecycle_send' ORDER BY id"
    ) as cur:
        rows = [json.loads(r[0]) for r in await cur.fetchall()]
    assert [r["resend"] for r in rows] == [False, True, True]


@pytest.mark.usefixtures("admin_scope")
async def test_operator_resend_keeps_every_other_gate(db, smtp):
    from oncofiles.tools import patient as patient_tools

    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    await db.db.execute(
        "UPDATE patients SET lifecycle_recipient_hash = NULL WHERE patient_id = ?", (PID,)
    )
    await db.db.commit()
    out = json.loads(
        await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False, resend=True)
    )
    assert out["code"] == "recipient_unverified"
    out = json.loads(await patient_tools.lifecycle_send(_ctx(db), "synth-1136", resend=True))
    assert out["code"] == "recipient_unverified"
    assert await lifecycle_mail.record_verified_recipient(db, PID, CARER)
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-hash-resend', 'welcome_email', '2031-09-01')",
        (PID,),
    )
    await db.db.commit()
    out = json.loads(
        await patient_tools.lifecycle_send(_ctx(db), "synth-1136", dry_run=False, resend=True)
    )
    assert out["code"] == "trial"
    assert len(_messages(smtp)) == 1
    assert (await _welcome_row(db))["resend_count"] is None
