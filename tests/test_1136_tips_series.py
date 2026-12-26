"""#1136 phase 2 part 2: the opt-in tips series (copy approved 2026-12-20).

Locks: migration 143 (opt-in, default off), the route and ``/api/patients``,
``choose_tip`` (a week after the welcome, a week's gap after ANY lifecycle
mail, each kind once = five in all, the chat / e-mail tips skipped when
already used), ``send_tip`` (never without the opt-in, never with the #1546
opt-out, never to an unverified recipient), the welcome line, both languages
of every tip and the footer checkbox. Synthetic data only (2031)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from oncofiles import account_prefs, lifecycle_mail, lifecycle_nudges, server
from oncofiles.lifecycle_nudges import TIP_ORDER, choose_tip
from tests.test_1136_lifecycle_mail import (  # noqa: F401 (fixtures)
    CARER,
    NOW,
    PID,
    _messages,
    _setup,
    env,
    smtp,
)
from tests.test_sk_sender_lang_pref import _route_request

SRC = Path(server.__file__).parent
WEEK = timedelta(days=lifecycle_nudges.TIP_GAP_DAYS)


@pytest.fixture
def session(monkeypatch):
    who = {"email": CARER}
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: who["email"])
    return who


async def _post(db, payload: dict):
    return await server.api_preferences_mail(_route_request(db, json.dumps(payload).encode()))


async def test_migration_143_is_opt_in(db):
    async with db.db.execute("PRAGMA table_info(account_preferences)") as cur:
        cols = {r["name"]: r for r in await cur.fetchall()}
    assert cols["is_tips_opted_in"]["notnull"] == 1
    assert cols["is_tips_opted_in"]["dflt_value"] == "0"
    assert "tips_opt_in_at" in cols


async def test_route_opts_in_and_out(db, session):
    assert await account_prefs.tips_state(db, CARER) is None
    resp = await _post(db, {"tips": True})
    assert resp.status_code == 200 and json.loads(resp.body) == {"ok": True, "tips": True}
    assert await account_prefs.tips_on(db, CARER) is True
    assert (await _post(db, {"tips": False})).status_code == 200
    assert await account_prefs.tips_on(db, CARER) is False
    assert (await _post(db, {"tips": "yes"})).status_code == 400


async def test_tips_are_off_while_lifecycle_mails_are_off(db, session):
    assert (await _post(db, {"tips": True, "lifecycle_mails": False})).status_code == 200
    assert await account_prefs.tips_state(db, CARER) is True
    assert await account_prefs.tips_on(db, CARER) is False


# ── which tip, when ──


def _choose(**over):
    args = dict(welcome_at=NOW - 2 * WEEK, last_mail_at=NOW - 2 * WEEK, sent=frozenset(),
                asked=False, chat=True, mailed_documents=False, now=NOW)  # fmt: skip
    args.update(over)
    return choose_tip(**args)


def test_first_tip_a_week_after_the_welcome_in_order():
    assert _choose() == "tip_chat"
    assert _choose(welcome_at=None) is None
    assert _choose(welcome_at=NOW - WEEK + timedelta(hours=1)) is None


def test_never_within_a_week_of_any_lifecycle_mail():
    assert _choose(last_mail_at=NOW - WEEK + timedelta(hours=1)) is None
    assert _choose(last_mail_at=NOW - WEEK) == "tip_chat"


def test_each_kind_once_so_five_in_all():
    assert len(TIP_ORDER) == len(set(TIP_ORDER)) == len(lifecycle_mail.TIP_KINDS)
    assert _choose(sent=frozenset(TIP_ORDER)) is None
    assert _choose(sent=frozenset(TIP_ORDER[:-1])) == TIP_ORDER[-1]


def test_tips_about_what_is_already_used_are_skipped():
    assert _choose(asked=True) == "tip_brief"
    assert _choose(chat=False) == "tip_brief"
    assert _choose(sent=frozenset({"tip_chat", "tip_brief"}), mailed_documents=True) == (
        "tip_verified"
    )


# ── sending ──


async def _opt_in(db, session):
    assert (await _post(db, {"tips": True})).status_code == 200


async def test_send_tip_needs_the_opt_in(db, smtp, session):  # noqa: F811
    await _setup(db)
    assert await lifecycle_mail.send_tip(db, PID, "tip_brief") == "not_opted_in"
    await _opt_in(db, session)
    assert await lifecycle_mail.send_tip(db, PID, "tip_brief") == "sent"
    assert await lifecycle_mail.send_tip(db, PID, "tip_brief") != "sent"  # once per kind
    assert len(_messages(smtp)) == 1


async def test_never_to_an_opted_out_account(db, smtp, session):  # noqa: F811
    await _setup(db)
    await _opt_in(db, session)
    assert (await _post(db, {"lifecycle_mails": False})).status_code == 200
    assert await lifecycle_mail.send_tip(db, PID, "tip_brief") == "not_eligible"
    assert _messages(smtp) == []


async def test_never_to_an_unverified_recipient(db, smtp, session):  # noqa: F811
    await _setup(db, verified=False)
    await _opt_in(db, session)
    assert await lifecycle_mail.send_tip(db, PID, "tip_brief") == "not_eligible"
    assert _messages(smtp) == []


def test_unknown_kind_is_refused():
    import asyncio

    assert asyncio.run(lifecycle_mail.send_tip(None, PID, "tip_x")) == "unknown_kind"


# ── copy ──


@pytest.mark.parametrize("kind", lifecycle_mail.TIP_KINDS)
@pytest.mark.parametrize("lang", ["sk", "en"])
def test_every_tip_renders_in_both_languages_with_the_stop_line(kind, lang):
    mail = lifecycle_mail.render(kind, lang, lifecycle_mail.MailContext(recipient=CARER))
    # U-063: no brand prefix, the sender name carries the brand
    assert mail.subject.startswith("Tip: ")
    stop = "Tipy si vypnete" if lang == "sk" else "turn tips off"
    assert stop in mail.text and stop in mail.html
    # the footer links the dashboard's e-mail switches (U-083)
    assert lifecycle_mail.links(lang).mail_pref in mail.text


@pytest.mark.parametrize("lang", ["sk", "en"])
def test_welcome_links_the_mail_switches_instead_of_a_tips_paragraph(lang):
    """U-010: the tips paragraph left the welcome; the footer links the
    switches (tips included) and keeps the reply as a fallback (U-083)."""
    mail = lifecycle_mail.render("welcome", lang, lifecycle_mail.MailContext(recipient=CARER))
    assert "Zapnite si tipy" not in mail.text and "Turn tips on" not in mail.text
    assert lifecycle_mail.links(lang).mail_pref in mail.text
    assert mail.text.rstrip().endswith(
        "Odpovedzte na tento e-mail." if lang == "sk" else "Reply to this e-mail."
    )


def test_footer_checkbox_is_bilingual_and_uses_the_dispatcher():
    html = (SRC / "dashboard.html").read_text()
    assert 'data-change="setTipsPref|@this"' in html
    assert 'data-sk="Posielať mi tipy, ako Zdravomat využiť' in html
    assert 'data-en="Send me tips on using Oncofiles' in html
    js = (SRC / "dashboard.js").read_text()
    assert "function setTipsPref" in js and "applyMailPref(data.lifecycle_mails, data.tips)" in js
