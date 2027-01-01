"""A daily budget over every outgoing mail and an hourly limit on the admin's
sign-up notes (#1618)."""

from __future__ import annotations

from pathlib import Path

import pytest

from oncofiles import mailer
from oncofiles import server as srv
from tests import fake_smtp

TO = ["person@example.invalid"]


@pytest.fixture
def smtp(monkeypatch):
    yield fake_smtp.install(monkeypatch)
    mailer.reset_budget()


def _sent(instances) -> list:
    return [m for i in instances for m in i.sent]


async def _send(kind: str = "welcome", to: list[str] = TO) -> bool:
    return await mailer.send_mail(to, "Synthetic", "Synthetic", tags=[kind])


async def test_over_the_budget_only_operator_mails_go_out(smtp, monkeypatch, caplog):
    monkeypatch.setenv(mailer.BUDGET_ENV, "2")
    assert await _send() and await _send()
    assert not await _send()
    assert mailer.BUDGET_CODE in caplog.text and "example.invalid" not in caplog.text
    for kind in sorted(mailer.OPERATOR_KINDS):
        assert await _send(kind)
    assert len(_sent(smtp)) == 2 + len(mailer.OPERATOR_KINDS)
    status = mailer.budget_status()
    assert status["refused"] == 1 and status["sent_24h"] == len(_sent(smtp))
    assert status["code"] == mailer.BUDGET_CODE


async def test_account_notices_have_a_pool_of_their_own(smtp, monkeypatch):
    monkeypatch.setenv(mailer.BUDGET_ENV, "1")
    monkeypatch.setattr(mailer, "ACCOUNT_BUDGET", 1)
    assert mailer.budget_status()["code"] is None
    assert await _send("trial_ended")  # does not use up the general budget
    assert await _send()
    assert not await _send() and not await _send("inbound_quarantine")


async def test_nobody_can_use_up_the_notice_of_a_new_connection(smtp, monkeypatch):
    """Every shared pool full, and one address flooded: another person still
    learns that an assistant was connected to their account."""
    monkeypatch.setenv(mailer.BUDGET_ENV, "1")
    monkeypatch.setattr(mailer, "ACCOUNT_BUDGET", 1)
    (security,) = mailer.SECURITY_KINDS
    assert await _send() and await _send("inbound_quarantine")
    flooded = ["Flood <Attacker@example.invalid>"]
    for _ in range(mailer.SECURITY_PER_RECIPIENT):
        assert await _send(security, flooded)
    assert not await _send(security, ["attacker@example.invalid"])
    assert await _send(security, ["victim@example.invalid"])
    assert "example.invalid" not in repr(mailer._sent_at)


def test_the_reserved_kinds_are_tags_the_app_sends():
    """A renamed tag would silently lose its reserve."""
    from oncofiles import connected_assistants, inbound_quarantine, lifecycle_mail, trial_funnel

    assert {connected_assistants.NOTICE_TAG} == mailer.SECURITY_KINDS
    assert inbound_quarantine.QUARANTINE_MAIL_TAG in mailer.ACCOUNT_KINDS
    assert "reauth" in lifecycle_mail.KINDS
    assert '"trial_ended"' in Path(trial_funnel.__file__).read_text(encoding="utf-8")
    assert len(mailer.ACCOUNT_KINDS) == 3


async def test_every_recipient_counts_and_the_window_rolls(smtp, monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(mailer.time, "monotonic", lambda: now["t"])
    monkeypatch.setenv(mailer.BUDGET_ENV, "3")
    assert await _send(to=["a@example.invalid", "b@example.invalid"])
    assert not await _send(to=["c@example.invalid", "d@example.invalid"])
    now["t"] += mailer.BUDGET_WINDOW_S
    assert await _send(to=["c@example.invalid", "d@example.invalid"])


async def test_retries_during_an_outage_use_nothing_up(monkeypatch):
    fake_smtp.install(monkeypatch, fail_with=OSError("synthetic"))
    for _ in range(mailer.SECURITY_PER_RECIPIENT + 1):
        assert not await _send("oauth_grant_notice")
    assert mailer.budget_status()["sent_24h"] == 0
    assert not mailer.security_notice_capped(TO[0])
    mailer.reset_budget()


@pytest.mark.parametrize(
    ("value", "budget"),
    [("", mailer.DEFAULT_DAILY_BUDGET), ("x", mailer.DEFAULT_DAILY_BUDGET), ("-1", 100), ("7", 7)],
)
def test_the_budget_is_read_from_the_environment(monkeypatch, value, budget):
    monkeypatch.setenv(mailer.BUDGET_ENV, value)
    assert mailer.daily_budget() == budget


async def test_zero_means_no_limit(smtp, monkeypatch):
    monkeypatch.setenv(mailer.BUDGET_ENV, "0")
    for _ in range(4):
        assert await _send()


async def test_sign_up_notes_are_limited_and_the_next_one_says_how_many_waited(smtp, monkeypatch):
    now = {"t": 1_900_000_000.0}
    monkeypatch.setattr(srv.time, "time", lambda: now["t"])
    monkeypatch.setattr(srv, "_onboarding_notes", [])
    monkeypatch.setattr(srv, "_onboarding_notes_held", 0)
    monkeypatch.setenv("NOTIFY_TO_EMAIL", "admin@example.invalid")

    async def note():
        await srv._notify_admin_onboarding_event(
            patient_slug="patient-synthetic",
            display_name="Synthetic",
            caregiver_email="",
            event_type="created",
        )

    for _ in range(srv.ONBOARDING_NOTES_PER_HOUR + 3):
        await note()
    assert len(_sent(smtp)) == srv.ONBOARDING_NOTES_PER_HOUR
    now["t"] += 3601
    await note()

    def text_of(message) -> str:  # the note has a text and an HTML part
        return message.get_body(preferencelist=("plain",)).get_content()

    last = text_of(_sent(smtp)[-1][0])
    assert "held_back:       3" in last
    await note()
    assert "held_back" not in text_of(_sent(smtp)[-1][0])
