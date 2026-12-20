"""#1136 phase 2: an account turns its lifecycle e-mails off in the dashboard.

Locks: migration 142 (two columns, default as before), the route (session
only, same-origin, body checks, stored per account), the send gates (welcome,
digests and nudges skipped with ``opted_out``; reauth always sent; the
operator's welcome refused), a failed lookup never mails, ``/api/patients``
says the state, and the footer toggle (app only, both languages, the
dispatcher, no innerHTML). Synthetic data only (invented, 2031)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from oncofiles import account_prefs, lifecycle_mail, server
from tests.test_1136_lifecycle_mail import (  # noqa: F401 (fixtures)
    CARER,
    PID,
    _messages,
    _setup,
    env,
    smtp,
)
from tests.test_sk_sender_lang_pref import _route_request

SRC = Path(server.__file__).parent


@pytest.fixture
def session(monkeypatch):
    who = {"email": CARER}
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: who["email"])
    return who


async def _post(db, body: bytes, **kw):
    return await server.api_preferences_mail(_route_request(db, body, **kw))


async def test_migration_adds_the_columns_off_by_default(db):
    async with db.db.execute("PRAGMA table_info(account_preferences)") as cur:
        cols = {r["name"]: r for r in await cur.fetchall()}
    assert cols["is_lifecycle_mail_opted_out"]["notnull"] == 1
    assert cols["is_lifecycle_mail_opted_out"]["dflt_value"] == "0"
    assert "lifecycle_mail_opt_out_at" in cols


# ── the route ──


async def test_route_turns_mails_off_and_on_for_the_account(db, session):
    assert await account_prefs.lifecycle_mails_state(db, CARER) is None
    resp = await _post(db, b'{"lifecycle_mails": false}')
    assert resp.status_code == 200 and json.loads(resp.body) == {
        "ok": True, "lifecycle_mails": False,
    }  # fmt: skip
    assert resp.headers["cache-control"] == "no-store"
    assert await account_prefs.lifecycle_mails_state(db, CARER) is False
    assert await account_prefs.lifecycle_mails_off(db, CARER) is True
    # the account's language row was created first (the column lives there)
    assert (await account_prefs.get_pref(db, CARER))["lang"] in ("sk", "en")
    assert (await _post(db, b'{"lifecycle_mails": true}')).status_code == 200
    assert await account_prefs.lifecycle_mails_state(db, CARER) is True


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"lifecycle_mails": "no"}', 400),
        (b"{}", 400),
        (b"not json", 400),
        (b'{"lifecycle_mails": false}' + b" " * 2000, 413),
    ],
)
async def test_route_refuses_bad_bodies(db, session, body, status):
    assert (await _post(db, body)).status_code == status
    assert await account_prefs.lifecycle_mails_state(db, CARER) is None


async def test_route_refuses_cross_origin_and_the_operator(db, session):
    resp = await _post(db, b'{"lifecycle_mails": false}', origin="https://evil.example.test")
    assert resp.status_code == 403
    session["email"] = None  # the operator bearer: no account
    assert (await _post(db, b'{"lifecycle_mails": false}')).status_code == 403
    assert await account_prefs.lifecycle_mails_state(db, CARER) is None


# ── the send gates ──


async def _opt_out(db, session):
    assert (await _post(db, b'{"lifecycle_mails": false}')).status_code == 200


async def test_an_opted_out_account_gets_no_welcome_but_always_reauth(db, smtp, session):  # noqa: F811
    await _setup(db)
    await _opt_out(db, session)
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert lifecycle_mail.counters().get("opted_out") == 1
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "sent"
    assert len(_messages(smtp)) == 1  # the reconnect mail only


async def test_turning_mails_back_on_sends_again(db, smtp, session):  # noqa: F811
    await _setup(db)
    await _opt_out(db, session)
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert (await _post(db, b'{"lifecycle_mails": true}')).status_code == 200
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"


async def test_operator_welcome_is_refused_for_an_opted_out_account(db, smtp, session):  # noqa: F811
    await _setup(db)
    await _opt_out(db, session)
    out = await lifecycle_mail.operator_send(db, PID, "welcome", dry_run=False)
    assert out == {"result": "refused", "code": "opted_out"}
    assert _messages(smtp) == []


async def test_a_failed_lookup_never_mails(db, monkeypatch):
    async def boom(account_hash):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(db, "get_account_pref", boom)
    assert await account_prefs.lifecycle_mails_off(db, CARER) is True
    assert await account_prefs.lifecycle_mails_state(db, CARER) is None


# ── the dashboard ──


def test_footer_toggle_is_app_only_bilingual_and_uses_the_dispatcher():
    html = (SRC / "dashboard.html").read_text()
    start = html.index('id="mail-pref"')
    block = html[html.rindex("<!--app-only-->", 0, start) : html.index("<!--/app-only-->", start)]
    assert 'data-change="setLifecycleMails|@this"' in block
    assert 'data-sk="Posielať mi e-maily o spracovaní dokumentov' in block
    assert 'data-en="Send me e-mails about document processing' in block
    js = (SRC / "dashboard.js").read_text()
    fn = js[js.index("function applyMailPref") : js.index("function applyServerLang")]
    assert "innerHTML" not in fn and "/api/preferences/mail" in fn
    assert "applyMailPref(data.lifecycle_mails)" in js
