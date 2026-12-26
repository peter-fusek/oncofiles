"""Slovak mails from the Zdravomat sender + language preference per account
(maintainer request 2026-12-05).

Synthetic only: example.test addresses, invented names, dates 2031+. No
network: SMTP is ``tests/fake_smtp.py``.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from oncofiles import account_prefs, mailer, server
from oncofiles.models import Patient
from tests import fake_smtp

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
CARER = "jana.langpref@example.test"
OTHER = "fero.langpref@example.test"
SK_FROM = "Zdravomat <ahoj@zdravomat.example.test>"


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-langpref")
    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "")
    for name in ("MAIL_FROM_SK", "MAIL_REPLY_TO_SK"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def smtp(monkeypatch):
    return fake_smtp.install(monkeypatch)


def _msgs(instances):
    return [m for inst in instances for m, _ in inst.sent]


# ── the sender ────────────────────────────────────────────────────────────


def test_sender_for_falls_back_until_the_sk_env_exists(monkeypatch):
    for k, v in fake_smtp.SMTP_ENV.items():
        monkeypatch.setenv(k, v)
    sk = mailer.sender_for("sk")
    assert (sk.mail_from, sk.reply_to) == (
        fake_smtp.SMTP_ENV["MAIL_FROM"],
        fake_smtp.SMTP_ENV["MAIL_REPLY_TO"],
    )
    monkeypatch.setenv("MAIL_FROM_SK", SK_FROM)
    sk = mailer.sender_for("sk")
    assert sk.mail_from == SK_FROM
    assert sk.reply_to == fake_smtp.SMTP_ENV["MAIL_REPLY_TO"]  # the read inbox
    monkeypatch.setenv("MAIL_REPLY_TO_SK", "reply.langpref@example.test")
    assert mailer.sender_for("SK").reply_to == "reply.langpref@example.test"
    for lang in ("en", None, "", "de"):
        assert mailer.sender_for(lang).mail_from == fake_smtp.SMTP_ENV["MAIL_FROM"]


async def test_send_mail_uses_the_sender(smtp, monkeypatch):
    monkeypatch.setenv("MAIL_FROM_SK", SK_FROM)
    assert await mailer.send_mail(
        [CARER], "Predmet", "Text", tags=["t"], sender=mailer.sender_for("sk")
    )
    assert await mailer.send_mail([CARER], "Subject", "Text", tags=["t"])
    sk_msg, en_msg = _msgs(smtp)
    assert sk_msg["From"] == SK_FROM and "@zdravomat.example.test" in sk_msg["Message-ID"]
    assert sk_msg["Reply-To"] == fake_smtp.SMTP_ENV["MAIL_REPLY_TO"]
    assert en_msg["From"] == fake_smtp.SMTP_ENV["MAIL_FROM"]


async def test_an_invalid_sk_sender_refuses_the_send(smtp, monkeypatch):
    monkeypatch.setenv("MAIL_FROM_SK", "not an address")
    assert not await mailer.send_mail([CARER], "x", "y", sender=mailer.sender_for("sk"))
    assert _msgs(smtp) == []


# Admin / operator mails: the default sender on purpose (file, function).
OPERATOR_MAIL_SITES = {
    ("server.py", "_notify_admin_pipeline_alert"),
    ("server.py", "_notify_admin_onboarding_event"),
    ("adoption_digest.py", "adoption_digest_iteration"),  # #709 weekly admin digest
    ("adoption_digest.py", "send_test"),  # #709 operator test send of that digest
}


def _send_mail_calls():
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        stack: list[str] = []

        def visit(node, stack=stack, path=path):
            is_fn = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            if is_fn:
                stack.append(node.name)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute | ast.Name)
                and getattr(node.func, "attr", getattr(node.func, "id", "")) == "send_mail"
            ):
                yield path.name, (stack[-1] if stack else ""), node
            for child in ast.iter_child_nodes(node):
                yield from visit(child)
            if is_fn:
                stack.pop()

        yield from visit(tree)


def test_every_send_mail_call_passes_a_language_sender_or_is_an_operator_mail():
    seen_operator = set()
    calls = 0
    for fname, func, call in _send_mail_calls():
        if fname == "mailer.py":
            continue
        calls += 1
        if (fname, func) in OPERATOR_MAIL_SITES:
            seen_operator.add((fname, func))
            assert not any(k.arg == "sender" for k in call.keywords)
            continue
        sender = [k for k in call.keywords if k.arg == "sender"]
        assert sender, f"{fname}:{func} sends a user mail without sender=mailer.sender_for(lang)"
        assert "sender_for" in ast.unparse(sender[0].value) or ast.unparse(
            sender[0].value
        ).startswith(("sender", "await _sender_of")), f"{fname}:{func}"
    assert calls >= 8
    assert seen_operator == OPERATOR_MAIL_SITES  # stale entries go


PUBLIC_ALIASES = {"support@oncofiles.com", "podpora@zdravomat.sk"}


def test_no_template_hardcodes_a_mailbox_on_our_domains():
    """Neither domain has a mailbox: a reply-to comes only from the env."""
    import re

    pat = re.compile(r"[a-z0-9._-]+@(zdravomat\.sk|oncofiles\.com)\b")
    for path in SRC.rglob("*.py"):
        if path.name == "mailer.py":  # docstring examples of the From value
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            m = pat.search(line)
            # the support aliases are named in public copy by the maintainer's
            # decision (#1645, B2); they are never a sender (mailer.sender_for)
            assert m is None or m.group(0) in PUBLIC_ALIASES or m.group(0).startswith("welcome@"), (
                path.name,
                m.group(0),
            )


# ── language detection ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("header", "want"),
    [
        ("sk-SK,sk;q=0.9,en;q=0.8", "sk"),
        ("cs,en;q=0.5", "sk"),
        ("en-US,sk;q=0.9", "en"),
        ("de;q=0.3,sk;q=0.8", "sk"),
        ("", "en"),
        (None, "en"),
        ("*", "en"),
        ("sk;q=0", "en"),
        ("garbage;;q=x", "en"),
    ],
)
def test_accept_language(header, want):
    assert account_prefs.accept_language_lang(header) == want


def test_initial_lang_order(monkeypatch):
    f = account_prefs.initial_lang
    assert f(cookie_choice="en", host="zdravomat.sk") == ("en", "explicit")
    assert f(accept_language="sk") == ("sk", "accept_language")
    assert f(host="oncofiles.com", accept_language="sk") == ("sk", "accept_language")
    assert f(host="oncofiles.com", entry_lang="sk") == ("sk", "domain")
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")
    assert f(host="zdravomat.sk", accept_language="en") == ("sk", "domain")
    assert f(host="oncofiles.com", accept_language="sk") == ("en", "domain")
    assert f(host="oncofiles.com", entry_lang="sk") == ("sk", "domain")


# ── storage ─────────────────────────────────────────────────────────────


def _req(host="", accept="", cookie=None):
    headers = {"host": host} if host else {}
    if accept:
        headers["accept-language"] = accept
    return SimpleNamespace(
        headers=headers, cookies={account_prefs.CHOICE_COOKIE: cookie} if cookie else {}
    )


async def test_initial_guess_is_kept_and_an_explicit_choice_overrides(db):
    pref = await account_prefs.ensure_initial(db, CARER, _req(accept="sk"))
    assert pref == {"lang": "sk", "lang_source": "accept_language"}
    # a later guess never touches it
    pref = await account_prefs.ensure_initial(db, CARER, _req(accept="en"))
    assert pref["lang"] == "sk"
    await account_prefs.set_explicit(db, CARER, "en")
    assert await account_prefs.get_pref(db, CARER) == {"lang": "en", "lang_source": "explicit"}
    # Gmail variants are one account; the address is never stored
    async with db.db.execute("SELECT * FROM account_preferences") as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    assert len(rows) == 1 and CARER not in json.dumps(rows)
    await account_prefs.set_explicit(db, "Jana.Pref+x@gmail.com", "sk")
    assert (await account_prefs.get_pref(db, "janapref@googlemail.com"))["lang"] == "sk"


async def test_explicit_choice_moves_the_patients_of_the_first_caregiver(db):
    mine = await db.insert_patient(
        Patient(
            patient_id="langpref-a", display_name="A", caregiver_email=CARER, preferred_lang="sk"
        )
    )
    second = await db.insert_patient(
        Patient(
            patient_id="langpref-b",
            display_name="B",
            caregiver_email=f"{OTHER},{CARER}",
            preferred_lang="sk",
        )
    )
    await account_prefs.set_explicit(db, CARER, "en")
    assert (await db.get_patient(mine.patient_id)).preferred_lang == "en"
    assert (await db.get_patient(second.patient_id)).preferred_lang == "sk"  # not first


async def test_mail_lang_priority(db):
    patient = SimpleNamespace(preferred_lang="sk")
    assert await account_prefs.mail_lang(db, CARER, patient=patient) == "sk"
    assert await account_prefs.mail_lang(db, CARER) == "en"
    assert await account_prefs.mail_lang(db, CARER, default="sk") == "sk"
    await account_prefs.ensure_initial(db, CARER, _req(accept="en"))
    assert await account_prefs.mail_lang(db, CARER, patient=patient) == "sk"  # guess < patient
    assert await account_prefs.mail_lang(db, CARER, default="sk") == "en"  # guess > default
    await account_prefs.set_explicit(db, CARER, "en")
    assert await account_prefs.mail_lang(db, CARER, patient=patient) == "en"


async def test_trial_and_welcome_replies_follow_the_account(db, monkeypatch):
    from oncofiles import inbound_welcome, trial_funnel

    monkeypatch.setenv("MAIL_FROM", fake_smtp.SMTP_ENV["MAIL_FROM"])
    monkeypatch.setenv("MAIL_FROM_SK", SK_FROM)
    trial = SimpleNamespace(preferred_lang="sk")
    assert (await trial_funnel._sender_of(db, CARER, trial)).mail_from == SK_FROM
    assert (await inbound_welcome.reply_sender(db, CARER)).mail_from == SK_FROM
    await account_prefs.set_explicit(db, CARER, "en")
    assert (await trial_funnel._sender_of(db, CARER, trial)).lang == "en"
    assert (await inbound_welcome.reply_sender(db, CARER)).lang == "en"


async def test_lifecycle_target_uses_the_account_language(db):
    from oncofiles import lifecycle_mail

    patient = SimpleNamespace(preferred_lang="sk")
    assert await lifecycle_mail._recipient_lang(db, CARER, patient) == "sk"
    await account_prefs.set_explicit(db, CARER, "en")
    assert await lifecycle_mail._recipient_lang(db, CARER, patient) == "en"


# ── the route ───────────────────────────────────────────────────────────


def _route_request(db, body: bytes, *, origin: str = ""):
    headers = [(b"host", b"oncofiles.com"), (b"content-type", b"application/json")]
    if origin:
        headers.append((b"origin", origin.encode()))
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/preferences/lang",
        "headers": headers,
        "query_string": b"",
        "scheme": "https",
        "server": ("oncofiles.com", 443),
        "client": ("127.0.0.1", 1),
        "app": SimpleNamespace(
            state=SimpleNamespace(fastmcp_server=SimpleNamespace(_lifespan_result={"db": db}))
        ),
    }
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


@pytest.fixture
def session(monkeypatch):
    who = {"email": CARER}
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: who["email"])
    return who


async def test_route_stores_an_explicit_choice_and_sets_the_cookie(db, session):
    resp = await server.api_preferences_lang(_route_request(db, b'{"lang": "en"}'))
    assert resp.status_code == 200 and json.loads(resp.body)["lang_source"] == "explicit"
    cookie = resp.headers["set-cookie"]
    assert "oncofiles_lang_choice=en" in cookie and "HttpOnly" not in cookie
    assert await account_prefs.get_pref(db, CARER) == {"lang": "en", "lang_source": "explicit"}


@pytest.mark.parametrize(
    ("body", "status"),
    [(b'{"lang": "de"}', 400), (b"not json", 400), (b'{"lang": "sk"}' + b" " * 2000, 413)],
)
async def test_route_refuses_bad_bodies(db, session, body, status):
    resp = await server.api_preferences_lang(_route_request(db, body))
    assert resp.status_code == status
    assert await account_prefs.get_pref(db, CARER) is None


async def test_route_refuses_cross_origin_and_the_operator(db, session):
    resp = await server.api_preferences_lang(
        _route_request(db, b'{"lang": "sk"}', origin="https://evil.example.test")
    )
    assert resp.status_code == 403
    session["email"] = None  # the operator bearer: no account
    resp = await server.api_preferences_lang(_route_request(db, b'{"lang": "sk"}'))
    assert resp.status_code == 403
    assert await account_prefs.get_pref(db, CARER) is None


def test_dashboard_and_site_script_store_explicit_choices():
    js = (SRC / "dashboard.js").read_text(encoding="utf-8")
    assert "/api/preferences/lang" in js and "entry_lang" in js
    assert "setDashLang(lang, true)" in js  # the stored language is not a new choice
    site = (SRC / "site_lang.js").read_text(encoding="utf-8")
    assert "oncofiles_lang_choice" in site and "readChoice() !== 'en'" in site
