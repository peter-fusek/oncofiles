"""Next-step reminder e-mails (maintainer request 2026-12-15)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from oncofiles import lifecycle_mail, lifecycle_nudges
from oncofiles.lifecycle_nudges import choose

NOW = datetime(2027, 3, 10, 12, 0, tzinfo=UTC)
CARER = "carer-nudge@example.test"


def _choose(**over):
    args = {
        "next_step": "documents_in",
        "drive_connected": False,
        "created_at": NOW - timedelta(hours=30),
        "welcome_at": None,
        "first_ready_at": None,
        "last_mail_at": None,
        "sent": frozenset(),
        "now": NOW,
    }
    args.update(over)
    return choose(**args)


def test_no_drive_after_a_day_asks_to_connect_it():
    assert _choose() == "nudge_drive"
    assert _choose(created_at=NOW - timedelta(hours=10)) is None  # too early


def test_a_folder_without_documents_asks_for_them_after_two_days():
    assert _choose(drive_connected=True) is None  # 30 h < 48 h
    assert _choose(drive_connected=True, created_at=NOW - timedelta(hours=50)) == (
        "nudge_documents"
    )
    # the welcome is the anchor when it went later than creation
    assert (
        _choose(
            drive_connected=True,
            created_at=NOW - timedelta(days=5),
            welcome_at=NOW - timedelta(hours=20),
            last_mail_at=NOW - timedelta(hours=100),
        )
        is None
    )


def test_ready_documents_without_a_question_suggest_asking():
    ready = NOW - timedelta(hours=80)
    assert _choose(next_step="ai_connected", first_ready_at=ready) == "nudge_ask"
    assert _choose(next_step="first_question", first_ready_at=ready) == "nudge_ask"
    assert _choose(next_step="ai_connected", first_ready_at=NOW - timedelta(hours=5)) is None


@pytest.mark.parametrize("step", ["signed_in", "first_ready", None])
def test_no_nudge_while_reading_signed_out_or_all_done(step):
    assert _choose(next_step=step, created_at=NOW - timedelta(days=3)) is None


def test_each_nudge_once_a_gap_after_any_mail_and_only_for_young_patients():
    assert _choose(sent=frozenset({"nudge_drive"})) is None
    assert _choose(last_mail_at=NOW - timedelta(hours=10)) is None
    assert _choose(created_at=NOW - timedelta(days=31)) is None


@pytest.mark.parametrize("kind", lifecycle_mail.NUDGE_KINDS)
@pytest.mark.parametrize("lang", ["sk", "en"])
def test_nudges_render_in_one_language_with_a_button(kind, lang):
    ctx = lifecycle_mail.MailContext(
        recipient=CARER, document_address="x-abc123@docs.example.test", chat=True
    )
    mail = lifecycle_mail.render(kind, lang, ctx)
    # U-063: no brand prefix in the subject, the From name carries the brand
    assert not mail.subject.startswith(("Zdravomat", "Oncofiles"))
    assert "<a " in mail.html and mail.text.strip()
    other = "Oncofiles:" if lang == "sk" else "Zdravomat:"
    assert other not in mail.text


async def test_iteration_reads_nothing_while_off(monkeypatch):
    monkeypatch.delenv(lifecycle_nudges.ENABLED_ENV, raising=False)

    class NoDb:
        def __getattr__(self, name):  # any DB call would fail the test
            raise AssertionError(name)

    assert await lifecycle_nudges.nudges_iteration(NoDb(), asyncio.Semaphore(1)) == {"disabled": 1}


async def test_send_nudge_refuses_an_unknown_kind(db):
    assert await lifecycle_mail.send_nudge(db, "x", "welcome") == "unknown_kind"
