"""#1136 phase 1: lifecycle e-mails (welcome, first documents ready, digest,
needs your attention, reconnect Google Drive).

Locks: no patient or document name ever reaches a mail (counts and the
recipient's own addresses only); the gates (switch, LIFECYCLE_MAILS_SINCE,
archived / erased patients); the throttles live in the DB (survive a restart);
a refused send releases its claim; the language choice; the welcome carries
the sign-in and the document address; chat only where it is available; Slovak
links on SK_SITE_URL; every mail has a plain-text and an HTML part, and the
HTML loads nothing remotely.

Synthetic only: invented names and addresses at example.com, a clock fixed in
2031. No network: SMTP is ``tests/fake_smtp.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime, timedelta
from email import message_from_bytes, policy
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from oncofiles import inbound_email, lifecycle_mail, server, trial_funnel
from oncofiles.database import Database
from oncofiles.patient_consent import CONSENT_VERSION
from tests import fake_smtp
from tests.helpers import PRIMARY_TEST_UUID, make_doc

PID = PRIMARY_TEST_UUID
CARER = "jana.lifecycle1136@example.com"
SECRET_NAME = "Invented Secretname Patientova"
SECRET_FILE = "20310405_SecretnameP_SyntheticLab_Labs_SecretPanel.pdf"
SECRET_INBOX = "00-inbox — nové skeny/SecretnameScan2031.jpg"
NOW = datetime(2031, 6, 10, 9, 0, tzinfo=UTC)
SINCE = "2031-01-01"
CREATED = "2031-02-01 08:15:00"
_clock = {"now": NOW}


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv(lifecycle_mail.ENABLED_ENV, "true")
    monkeypatch.setenv(lifecycle_mail.SINCE_ENV, SINCE)
    monkeypatch.delenv(lifecycle_mail.DIGEST_HOURS_ENV, raising=False)
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "")
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1136")
    monkeypatch.delenv("INBOUND_ADDRESS_SECRET", raising=False)
    monkeypatch.delenv(inbound_email.MIME_SECRET_ENV, raising=False)
    monkeypatch.delenv(inbound_email.BREVO_TOKEN_ENV, raising=False)
    monkeypatch.setattr("oncofiles.chat_dashboard.available_to", lambda email: False)
    _clock["now"] = NOW
    monkeypatch.setattr(lifecycle_mail, "_now", lambda: _clock["now"])
    lifecycle_mail.reset_state()
    trial_funnel.reset_state()
    yield
    lifecycle_mail.reset_state()
    trial_funnel.reset_state()


@pytest.fixture
def smtp(monkeypatch):
    return fake_smtp.install(monkeypatch)


async def _setup(
    db: Database,
    *,
    lang: str = "en",
    created: str = CREATED,
    active: int = 1,
    verified: bool = True,
):
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ?, display_name = ?, "
        "preferred_lang = ?, created_at = ?, is_active = ? WHERE patient_id = ?",
        ("synth-1136", CARER, SECRET_NAME, lang, created, active, PID),
    )
    await db.db.commit()
    if verified:  # the caregiver signed in with Google (dashboard session)
        assert await lifecycle_mail.record_verified_recipient(db, PID, CARER)


def _messages(instances) -> list:
    return [m for inst in instances for m, _to in inst.sent]


def _parts(msg) -> dict[str, str]:
    """{content type: decoded text} of a sent message."""
    parsed = message_from_bytes(msg.as_bytes(), policy=policy.default)
    out = {}
    for part in parsed.walk():
        if part.get_content_maintype() == "text":
            out[part.get_content_type()] = part.get_content()
    return out


def _all_text(msg) -> str:
    parts = _parts(msg)
    return str(msg["Subject"]) + "\n" + "\n".join(parts.values())


async def _rows(db: Database) -> list[dict]:
    async with db.db.execute("SELECT * FROM lifecycle_mail_log ORDER BY id") as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _run(db: Database, *, filed: int = 0, started: str | None = None) -> None:
    """One real curated run row with ``filed`` filed documents (names inside)."""
    report = {
        "documents": [{"source": SECRET_FILE, "result": "filed", "to": f"labs/{SECRET_FILE}"}]
        * filed
    }
    await db.db.execute(
        "INSERT INTO curated_runs (patient_id, trigger, dry_run, status, started_at, "
        "report_json) VALUES (?, 'auto', 0, 'ok', ?, ?)",
        (PID, started or _iso(_clock["now"] - timedelta(minutes=5)), json.dumps(report)),
    )
    await db.db.commit()


def _reports(*, filed: int = 0, review_labels=(), drained: bool = True) -> list[dict]:
    docs = [{"source": SECRET_FILE, "result": "filed", "to": f"labs/{SECRET_FILE}"}] * filed
    return [
        {"dry_run": True, "status": "ok", "documents": docs},
        {
            "dry_run": False,
            "status": "ok",
            "inbox_drained": drained,
            "documents": docs,
            "awaiting_review": list(review_labels),
        },
    ]


# ── rendering ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", lifecycle_mail.KINDS)
@pytest.mark.parametrize("lang", lifecycle_mail.LANGS)
def test_every_kind_renders_text_and_html_with_its_brand(kind, lang):
    mail = lifecycle_mail.render(kind, lang, lifecycle_mail.PREVIEW_CONTEXT)
    assert mail.subject and mail.text.strip() and mail.html.startswith("<!DOCTYPE html>")
    brand = "Zdravomat" if lang == "sk" else "Oncofiles"
    other = "Oncofiles" if lang == "sk" else "Zdravomat"
    # U-063: the sender name carries the brand, the subject has no brand prefix
    assert brand in mail.text and not mail.subject.startswith(brand + ":")
    assert other not in mail.subject
    # B5: a Slovak mail names the English brand only inside the one note
    assert mail.text.count(lifecycle_mail.SK_BRAND_NOTE) <= 1
    assert other not in mail.text.replace(lifecycle_mail.SK_BRAND_NOTE, "")
    logo = "zdravomat" if lang == "sk" else "oncofiles"
    # the wordmark picture (#1262), its alt the name with the dot
    assert f'alt="{logo}." width=' in mail.html and f"/logo-{lang}.png" in mail.html
    assert f'<html lang="{lang}">' in mail.html
    assert "#ff4646" in mail.html and "#000059" in mail.html  # coral + navy


@pytest.mark.parametrize("kind", lifecycle_mail.KINDS)
@pytest.mark.parametrize("lang", lifecycle_mail.LANGS)
def test_html_loads_nothing_remotely(kind, lang):
    page = lifecycle_mail.render(kind, lang, lifecycle_mail.PREVIEW_CONTEXT).html.lower()
    # the only remote resources: the header wordmark and the welcome's step
    # pictures from our own allowlist (tests/test_lifecycle_mail_visual.py
    # checks every URL)
    page = re.sub(r'<img src="https://oncofiles\.com/mail-assets/[a-z-]+\.(jpg|png)"', "<pic", page)
    for needle in ("<img", " src=", "<link", "url(", "@import", "<script", "<style", "http://"):
        assert needle not in page, needle
    hrefs = re.findall(r'href="([^"]+)"', page)
    # https links, plus the tappable document address of the welcome (U-103)
    assert hrefs and all(h.startswith(("https://", "mailto:")) for h in hrefs)
    assert all(h.count("@") == 1 for h in hrefs if h.startswith("mailto:"))
    # no tracking parameters of ours: only the language switch is a query
    for href in hrefs:
        query = href.partition("?")[2].partition("#")[0]
        assert query in ("", "lang=sk"), href


def test_dynamic_values_are_escaped_in_html():
    ctx = lifecycle_mail.MailContext(recipient='a<b>"@example.com', document_address="x&y@d.e")
    page = lifecycle_mail.render("welcome", "en", ctx).html
    joined = re.sub(r"<wbr>|</?span[^>]*>|</?a[^>]*>", "", page)  # address spans (U-103)
    assert "a<b>" not in page and "a&lt;b&gt;&quot;@example.com" in joined
    assert "x&amp;y@d.e" in joined and 'href="mailto:x&amp;y@d.e"' in page


def test_preview_writes_every_kind_in_both_languages(tmp_path):
    written = lifecycle_mail.write_preview(tmp_path)
    names = sorted(p.name for p in written)
    assert len(names) == 2 * len(lifecycle_mail.KINDS) * len(lifecycle_mail.LANGS) == 20
    assert "welcome_sk.html" in names and "reauth_en.txt" in names
    assert all(p.read_text(encoding="utf-8").strip() for p in written)


def test_sk_links_use_the_slovak_site_when_set(monkeypatch):
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")
    text = lifecycle_mail.render("welcome", "sk", lifecycle_mail.PREVIEW_CONTEXT).text
    for url in (
        "https://zdravomat.sk/ochrana-sukromia",
        "https://zdravomat.sk/podmienky",
        "https://zdravomat.sk/pytajte-sa#connect",  # U-100: the subpage
        # U-012: the Slovak site forwards /dashboard to oncofiles.com?lang=sk
        "https://zdravomat.sk/dashboard",
        "https://zdravomat.sk/dashboard#mail-pref",
    ):
        assert url in text, url
    assert "oncofiles.com/sk/privacy" not in text and "oncofiles.com/dashboard" not in text
    ln = lifecycle_mail.links("sk")
    assert ln.mcp == "https://zdravomat.sk/mcp"  # U-046: the connector of the brand
    assert ln.demo == "https://zdravomat.sk/demo"
    en = lifecycle_mail.render("welcome", "en", lifecycle_mail.PREVIEW_CONTEXT).text
    assert "zdravomat.sk" not in en and "https://oncofiles.com/privacy" in en


def test_sk_links_fall_back_to_oncofiles_while_the_sk_site_is_off():
    text = lifecycle_mail.render("welcome", "sk", lifecycle_mail.PREVIEW_CONTEXT).text
    assert "https://oncofiles.com/sk/privacy" in text
    assert "https://oncofiles.com/sk/terms" in text
    assert "https://oncofiles.com/pytajte-sa#connect" in text
    assert "https://oncofiles.com/dashboard?lang=sk" in text
    assert "zdravomat.sk" not in text


def test_chat_is_mentioned_only_when_available():
    base = lifecycle_mail.PREVIEW_CONTEXT
    for kind, needle in (("welcome", "ask in the chat"), ("first_ready", "the chat")):
        with_chat = lifecycle_mail.render(kind, "en", base).text
        without = lifecycle_mail.render(
            kind, "en", lifecycle_mail.MailContext(**{**base.__dict__, "chat": False})
        ).text
        assert needle in with_chat and needle not in without
    sk = lifecycle_mail.render(
        "welcome", "sk", lifecycle_mail.MailContext(**{**base.__dict__, "chat": False})
    )
    assert "v chate" not in sk.text


def test_reauth_names_the_reason():
    ctx = lifecycle_mail.PREVIEW_CONTEXT
    grant = lifecycle_mail.render("reauth", "en", ctx).text
    folder = lifecycle_mail.render(
        "reauth", "en", lifecycle_mail.MailContext(**{**ctx.__dict__, "reason": "folder_not_found"})
    ).text
    assert "no longer accepts our access" in grant and "folder was not found" in folder


# ── language ─────────────────────────────────────────────────────────────


def test_creation_lang_order_and_validation(monkeypatch):
    cl = lifecycle_mail.creation_lang
    assert cl({"preferred_lang": "sk", "lang": "en"}) == ("sk", None)
    assert cl({"lang": "SK "}) == ("sk", None)
    assert cl({"lang": "en"}, host="zdravomat.sk") == ("en", None)
    assert cl({}) == ("en", None)
    assert cl({}, host="zdravomat.sk") == ("en", None)  # SK site off: no Slovak host
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")
    assert cl({}, host="zdravomat.sk") == ("sk", None)
    assert cl({}, host="www.zdravomat.sk:443") == ("sk", None)
    assert cl({}, host="oncofiles.com") == ("en", None)
    lang, err = cl({"preferred_lang": "de"})
    assert err and "preferred_lang" in err
    lang, err = cl({"lang": 3})
    assert err and "lang" in err


def test_patient_lang_defaults_to_english():
    assert lifecycle_mail.patient_lang(MagicMock(preferred_lang="sk")) == "sk"
    assert lifecycle_mail.patient_lang(MagicMock(preferred_lang="de")) == "en"
    assert lifecycle_mail.patient_lang(MagicMock(preferred_lang=None)) == "en"


@pytest.fixture
def api(monkeypatch):
    async def _no_notify(**_kwargs):
        return None

    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.setattr("oncofiles.config.ONBOARDING_MODE", "open")
    monkeypatch.setattr(server, "_notify_admin_onboarding_event", _no_notify)
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(
        server, "_check_bearer", lambda req: server.JSONResponse({}, status_code=401)
    )
    monkeypatch.setattr(server, "_check_rate_limit", lambda label, **_kw: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: CARER)


async def _create(db: Database, slug: str, host: str = "", **extra) -> tuple[int, dict]:
    request = MagicMock()
    request.headers = {"host": host} if host else {}
    request.cookies = {}
    body = {
        "patient_id": slug,
        "display_name": "Synthetic Person",
        "date_of_birth": "1901-02-03",
        "consent": True,
        "consent_version": CONSENT_VERSION,
        **extra,
    }

    async def _json():
        return body

    request.json = _json
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    resp = await server.api_create_patient(request)
    return resp.status_code, json.loads(resp.body)


@pytest.mark.usefixtures("api")
async def test_create_patient_sets_the_mail_language(db, monkeypatch):
    status, body = await _create(db, "synth1136-ui", lang="sk")
    assert status == 201 and body["patient"]["preferred_lang"] == "sk"
    status, body = await _create(db, "synth1136-none")
    assert status == 201 and body["patient"]["preferred_lang"] == "en"
    monkeypatch.setattr("oncofiles.config.SK_SITE_URL", "https://zdravomat.sk")
    status, body = await _create(db, "synth1136-host", host="zdravomat.sk")
    assert status == 201 and body["patient"]["preferred_lang"] == "sk"
    status, body = await _create(db, "synth1136-bad", lang="fr")
    assert status == 400 and "lang" in body["error"]
    assert await db.get_patient_by_slug("synth1136-bad") is None


async def test_trial_creation_sends_no_welcome_and_keeps_slovak(db, smtp, monkeypatch):
    """Maintainer decision: a welcome@ trial got the welcome reply, so no
    lifecycle welcome (also not after it connects Drive); its language is sk."""
    from oncofiles import inbound_welcome

    kicked: list[str] = []
    monkeypatch.setattr(lifecycle_mail, "kick_welcome", lambda db_, pid: kicked.append(pid))
    monkeypatch.setenv(lifecycle_mail.SINCE_ENV, "2020-01-01")  # the trial is created now
    pid = await inbound_welcome._create_trial(db, "trial.lifecycle1136@gmail.com", "synth-k-1136")
    assert kicked == []
    patient = await db.get_patient(pid)
    assert patient.preferred_lang == "sk"
    assert await lifecycle_mail.send_welcome(db, pid) == "trial_skipped"
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_trial_still_gets_first_ready_digest_attention_and_reauth(db, smtp):
    await _setup(db)
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-hash-1136c', 'welcome_email', '2031-09-01')",
        (PID,),
    )
    await db.db.commit()
    assert await lifecycle_mail.send_welcome(db, PID) == "trial_skipped"
    await _run(db, filed=1)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1))
    assert out == "first_ready_sent"  # the trial ready mail did not fire
    out = await lifecycle_mail.after_sequence(db, PID, _reports(review_labels=["a"]))
    assert out == "attention_sent"
    _clock["now"] += timedelta(hours=13)
    await _run(db, filed=1)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=1)) == "digest_sent"
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "sent"
    tags = [m["X-Mailin-Tag"] for m in _messages(smtp)]
    assert tags == [
        "lifecycle_first_ready",
        "lifecycle_attention",
        "lifecycle_digest",
        "lifecycle_reauth",
    ]


def test_connect_folder_asks_for_the_welcome_only_for_a_curated_root():
    src = (
        Path(lifecycle_mail.__file__).with_name("drive_folder_link.py").read_text(encoding="utf-8")
    )
    block = src.partition('if payload["curated_root"]:')[2]
    block = block.partition("return FolderLinkOutcome")[0]
    assert "lifecycle_mail.kick_welcome(db, patient_id)" in block
    assert src.count("kick_welcome") == 1


def test_welcome_trial_language_stays_slovak():
    src = Path(lifecycle_mail.__file__).with_name("inbound_welcome.py").read_text(encoding="utf-8")
    assert 'preferred_lang="sk"' in src and "kick_welcome" not in src


# ── gates ────────────────────────────────────────────────────────────────


async def test_switch_off_sends_and_claims_nothing(db, smtp, monkeypatch):
    await _setup(db)
    await _run(db, filed=3)
    monkeypatch.setenv(lifecycle_mail.ENABLED_ENV, "false")
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "not_eligible"
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=3)) == "disabled"
    lifecycle_mail.kick_welcome(db, PID)
    lifecycle_mail.kick_reauth(db, PID, "needs_reauth")
    assert not lifecycle_mail._BACKGROUND
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_since_unset_or_unreadable_sends_nothing(db, smtp, monkeypatch):
    await _setup(db)
    for value in (None, "", "yesterday"):
        if value is None:
            monkeypatch.delenv(lifecycle_mail.SINCE_ENV, raising=False)
        else:
            monkeypatch.setenv(lifecycle_mail.SINCE_ENV, value)
        assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_patients_created_before_since_are_never_mailed(db, smtp):
    await _setup(db, created="2030-12-31T23:59:59Z")
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_archived_and_erased_patients_are_skipped(db, smtp):
    await _setup(db, active=0)
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    unknown = "00000000-0000-4000-8000-00000000a136"
    assert await lifecycle_mail.send_reauth(db, unknown, "needs_reauth") == "not_eligible"
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_unconfigured_mail_claims_nothing(db, monkeypatch):
    fake_smtp.install(monkeypatch, env=False)
    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert await _rows(db) == []


# ── verified recipient (security review) ─────────────────────────────


async def test_unverified_caregiver_address_gets_no_mail(db, smtp):
    """A caregiver address typed at creation but never signed in with Google
    (e.g. a stranger's address) gets nothing, not even the reconnect mail."""
    await _setup(db, verified=False)
    await _run(db, filed=2)
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "not_eligible"
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=2)) == "not_eligible"
    assert lifecycle_mail.counters().get("recipient_unverified") == 3
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_a_signed_in_non_caregiver_never_verifies(db, smtp):
    await _setup(db, verified=False)
    assert not await lifecycle_mail.record_verified_recipient(db, PID, "someone1136@example.com")
    assert await db.get_lifecycle_recipient_hash(patient_id=PID) is None
    assert await lifecycle_mail.send_welcome(db, PID) == "not_eligible"


async def test_verified_recipient_gets_mail_and_a_changed_caregiver_does_not(db, smtp):
    await _setup(db)
    stored = await db.get_lifecycle_recipient_hash(patient_id=PID)
    assert stored and CARER not in stored  # a keyed hash, never the address
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    await db.update_patient(PID, caregiver_email="stranger1136@example.com")
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "not_eligible"
    assert len(_messages(smtp)) == 1


async def test_gmail_variants_match_canonically(db, smtp):
    await _setup(db, verified=False)
    await db.update_patient(PID, caregiver_email="jana.lifecycle1136@gmail.com")
    assert await lifecycle_mail.record_verified_recipient(db, PID, "JanaLifecycle1136+x@gmail.com")
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"


async def test_trial_dkim_verified_sender_is_a_verified_recipient(db, smtp, monkeypatch):
    from oncofiles import inbound_welcome

    monkeypatch.setenv(lifecycle_mail.SINCE_ENV, "2020-01-01")
    sender = "trial.verified1136@gmail.com"
    pid = await inbound_welcome._create_trial(db, sender, "synth-k-1136-v")
    assert await db.get_lifecycle_recipient_hash(patient_id=pid) == (
        lifecycle_mail.recipient_hash(sender)
    )
    assert await lifecycle_mail.send_reauth(db, pid, "needs_reauth") == "sent"
    (msg,) = _messages(smtp)
    assert msg["To"] == sender


@pytest.mark.usefixtures("api")
async def test_create_patient_verifies_only_the_signed_in_caregiver(db):
    status, body = await _create(db, "synth1136-self")
    assert status == 201  # caregiver defaults to the signed-in session address
    pid = body["patient"]["patient_id"]
    assert await db.get_lifecycle_recipient_hash(patient_id=pid) == (
        lifecycle_mail.recipient_hash(CARER)
    )
    # security review 2026-12-15: a non-admin may not name someone else at all
    status, body = await _create(db, "synth1136-other", caregiver_email="victim1136@example.com")
    assert status == 400 and body["error"] == "caregiver_email_must_be_you"
    assert await db.get_patient_by_slug("synth1136-other") is None


# ── welcome ──────────────────────────────────────────────────────────────


async def test_welcome_once_with_sign_in_and_document_address(db, smtp, monkeypatch):
    monkeypatch.setenv(inbound_email.BREVO_TOKEN_ENV, "synthetic-brevo-token-1136")
    await _setup(db, lang="sk")
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    assert await lifecycle_mail.send_welcome(db, PID) == "throttled"
    (msg,) = _messages(smtp)
    assert msg["To"] == CARER and msg["X-Mailin-Tag"] == "lifecycle_welcome"
    address = (await inbound_email.ensure_address(db, PID))["address"]
    assert address.endswith("@" + inbound_email.INBOUND_DOMAIN)
    parts = _parts(msg)
    for body in parts.values():
        body = re.sub(r"<wbr>|</?span[^>]*>", "", body)  # address spans (U-103)
        assert CARER in body and address in body
        assert "Komu alebo Kópia" in body  # To / Cc, not Bcc
    assert str(msg["Subject"]) == "Váš účet v Zdravomate je pripravený"
    (row,) = await _rows(db)
    assert row["kind"] == "welcome" and row["sent_count"] == 1 and row["sent_at"]


async def test_welcome_and_address_card_at_once_never_rotate_the_address(db, smtp, monkeypatch):
    """The welcome task and the dashboard card (or a trial's admission) may
    both find no address row: creation is serialised, so version 1 stays."""
    monkeypatch.setenv(inbound_email.BREVO_TOKEN_ENV, "synthetic-brevo-token-1136")
    inbound_email.reset_state()
    await _setup(db)
    card, welcome = await asyncio.gather(
        inbound_email.ensure_address(db, PID), lifecycle_mail.send_welcome(db, PID)
    )
    assert welcome == "sent" and card["version"] == 1
    assert await db.max_inbound_address_version(patient_id=PID) == 1
    assert card["address"] in _parts(_messages(smtp)[0])["text/plain"]
    other = "00000000-0000-4000-8000-00000000b136"
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (other, "synth-1136-b", "Invented Other", "other1136@example.com"),
    )
    await db.db.commit()
    first, second = await asyncio.gather(
        inbound_email.ensure_address(db, other), inbound_email.ensure_address(db, other)
    )
    assert first["version"] == second["version"] == 1  # never rotated by the race


async def test_welcome_without_inbound_mail_leaves_the_address_out(db, smtp):
    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    (msg,) = _messages(smtp)
    text = _parts(msg)["text/plain"]
    assert CARER in text and inbound_email.INBOUND_DOMAIN not in text
    assert "00-inbox" in text
    async with db.db.execute("SELECT COUNT(*) FROM inbound_addresses") as cur:
        assert (await cur.fetchone())[0] == 0  # nothing created while inbound is off


async def test_welcome_mentions_chat_only_when_available(db, smtp, monkeypatch):
    await _setup(db)
    monkeypatch.setattr("oncofiles.chat_dashboard.available_to", lambda e: e == CARER)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    assert "Then ask in the chat" in _parts(_messages(smtp)[0])["text/plain"]


async def test_sent_mail_is_multipart_text_and_html(db, smtp):
    await _setup(db)
    await lifecycle_mail.send_welcome(db, PID)
    (msg,) = _messages(smtp)
    assert msg.get_content_type() == "multipart/alternative"
    parts = _parts(msg)
    assert set(parts) == {"text/plain", "text/html"}
    assert "<!DOCTYPE html>" in parts["text/html"] and "<" not in parts["text/plain"][:50]
    assert "Auto-Submitted" not in msg  # the welcome asks for replies


# ── no patient data ──────────────────────────────────────────────────────


async def test_no_patient_or_document_name_in_any_mail(db, smtp, monkeypatch):
    monkeypatch.setenv(inbound_email.BREVO_TOKEN_ENV, "synthetic-brevo-token-1136")
    await _setup(db)
    from oncofiles import patient_context

    await patient_context.ensure_loaded(db.db, PID)
    ctx = patient_context.update_context({"name": SECRET_NAME}, patient_id=PID)
    await patient_context.save_to_db(db.db, ctx, patient_id=PID)
    doc = await db.insert_document(
        make_doc(
            file_id="gdrive:synth1136a",
            filename=SECRET_FILE,
            original_filename=SECRET_FILE,
            document_date=date(2031, 4, 5),
            description="SecretPanel",
        ),
        patient_id=PID,
    )
    await db.update_structured_metadata(
        doc.id, json.dumps({"curated": {"review_reasons": ["no_date"]}, "review_needed": True})
    )
    await _run(db, filed=2)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    out = await lifecycle_mail.after_sequence(
        db, PID, _reports(filed=2, review_labels=[SECRET_INBOX])
    )
    assert out == "first_ready_sent"
    _clock["now"] += timedelta(days=2)
    await _run(db, filed=1)
    out = await lifecycle_mail.after_sequence(
        db, PID, _reports(filed=1, review_labels=[SECRET_INBOX, SECRET_INBOX + "2"])
    )
    assert out == "attention_sent"
    _clock["now"] += timedelta(days=2)
    out = await lifecycle_mail.after_sequence(
        db, PID, _reports(filed=1, review_labels=[SECRET_INBOX, SECRET_INBOX + "2"])
    )
    assert out == "digest_sent"
    assert await lifecycle_mail.send_reauth(db, PID, "folder_not_found") == "sent"
    messages = _messages(smtp)
    assert [m["X-Mailin-Tag"] for m in messages] == [
        "lifecycle_welcome",
        "lifecycle_first_ready",
        "lifecycle_attention",
        "lifecycle_digest",
        "lifecycle_reauth",
    ]
    for msg in messages:
        everything = _all_text(msg)
        for secret in (SECRET_NAME, "Secretname", "SecretPanel", SECRET_FILE, "nové skeny"):
            assert secret not in everything, (msg["X-Mailin-Tag"], secret)
    first = _parts(messages[1])["text/plain"]
    assert "Documents ready: 2" in first and "Need attention: 2" in first


# ── claim / release and throttles ────────────────────────────────────────


async def test_refused_send_releases_the_claim_and_waits(db, monkeypatch):
    instances = fake_smtp.install(monkeypatch, fail_with=OSError("synthetic relay down"))
    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "failed"
    (row,) = await _rows(db)
    assert row["sent_at"] is None and row["failed_at"] == _iso(NOW) and row["sent_count"] == 0
    for inst in instances:
        type(inst).fail_with = None
    assert await lifecycle_mail.send_welcome(db, PID) == "throttled"  # retry window
    _clock["now"] += timedelta(seconds=lifecycle_mail.RETRY_S + 1)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    (row,) = await _rows(db)
    assert row["sent_count"] == 1 and row["failed_at"] is None


async def test_refused_periodic_send_keeps_the_last_real_window(db, smtp, monkeypatch):
    await _setup(db)
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "sent"
    first_at = (await db.lifecycle_mail_state(patient_id=PID, kind="reauth"))["sent_at"]
    _clock["now"] += timedelta(hours=73)
    type(smtp[0]).fail_with = OSError("synthetic relay down")  # every later fake fails
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "failed"
    state = await db.lifecycle_mail_state(patient_id=PID, kind="reauth")
    assert state["sent_at"] == first_at and state["failed_at"] == _iso(_clock["now"])


async def test_reauth_at_most_once_per_72_hours(db, smtp):
    await _setup(db)
    assert await lifecycle_mail.send_reauth(db, PID, "needs_reauth") == "sent"
    _clock["now"] += timedelta(hours=71)
    assert await lifecycle_mail.send_reauth(db, PID, "folder_not_found") == "throttled"
    _clock["now"] += timedelta(hours=2)
    assert await lifecycle_mail.send_reauth(db, PID, "folder_not_found") == "sent"
    tags = [m["X-Mailin-Tag"] for m in _messages(smtp)]
    assert tags == ["lifecycle_reauth", "lifecycle_reauth"]
    assert all(m["Auto-Submitted"] == "auto-generated" for m in _messages(smtp))


async def test_throttles_survive_a_restart(tmp_path, smtp):
    path = tmp_path / "lifecycle1136.db"
    db = Database(str(path))
    await db.connect()
    await db.migrate()
    await _setup(db)
    await _run(db, filed=2)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=2)) == "first_ready_sent"
    _clock["now"] += timedelta(hours=1)
    await _run(db, filed=1)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1))
    assert out == "nothing_due"  # no digest within its window after first_ready
    _clock["now"] += timedelta(hours=lifecycle_mail.DEFAULT_DIGEST_HOURS)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=1)) == "digest_sent"
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    await db.close()

    lifecycle_mail.reset_state()  # a new process: nothing in memory
    db = Database(str(path))
    await db.connect()
    await db.migrate()
    try:
        assert await lifecycle_mail.send_welcome(db, PID) == "throttled"
        _clock["now"] += timedelta(hours=2)
        await _run(db, filed=1)
        out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1))
        assert out == "nothing_due"  # digest window (12 h) still closed, first_ready once
        _clock["now"] += timedelta(hours=lifecycle_mail.DEFAULT_DIGEST_HOURS)
        out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1))
        assert out == "digest_sent"
    finally:
        await db.close()
    tags = [m["X-Mailin-Tag"] for m in _messages(smtp)]
    assert tags.count("lifecycle_first_ready") == 1 and tags.count("lifecycle_welcome") == 1
    assert tags.count("lifecycle_digest") == 2


async def test_digest_window_follows_the_env(db, smtp, monkeypatch):
    monkeypatch.setenv(lifecycle_mail.DIGEST_HOURS_ENV, "2")
    await _setup(db)
    await _run(db, filed=1)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1))
    assert out == "first_ready_sent"
    _clock["now"] += timedelta(minutes=30)
    await _run(db, filed=1)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1))
    assert out == "nothing_due"  # within 2 h of first_ready
    _clock["now"] += timedelta(hours=1, minutes=31)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=1)) == "digest_sent"
    _clock["now"] += timedelta(hours=1)
    await _run(db, filed=1)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=1)) == "nothing_due"
    _clock["now"] += timedelta(hours=1, minutes=1)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=1)) == "digest_sent"
    digests = [_parts(m)["text/plain"] for m in _messages(smtp)[1:]]
    assert len(digests) == 2
    assert all("New documents read and filed: 1" in d for d in digests)  # only what is new


async def test_attention_only_when_the_review_count_rises(db, smtp):
    await _setup(db)
    await _run(db, filed=1)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=1, review_labels=["a"]))
    assert out == "first_ready_sent"  # reports the review count, sets the baseline
    _clock["now"] += timedelta(hours=1)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(review_labels=["a"]))
    assert out == "nothing_due"  # same count, nothing new filed
    out = await lifecycle_mail.after_sequence(db, PID, _reports(review_labels=["a", "b", "c"]))
    assert out == "attention_sent"
    _clock["now"] += timedelta(hours=2)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(review_labels=list("abcde")))
    assert out == "nothing_due"  # rose again, but within 24 h
    _clock["now"] += timedelta(hours=23)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(review_labels=list("abcde")))
    assert out == "attention_sent"  # the throttled rise was kept
    out = await lifecycle_mail.after_sequence(db, PID, _reports(review_labels=["a"]))
    assert out == "nothing_due"
    state = await db.lifecycle_mail_state(patient_id=PID, kind="attention")
    assert state["review_count"] == 1  # a fall lowers the bar
    text = _parts(_messages(smtp)[-1])["text/plain"]
    assert "5 documents need your attention" in text and "Confirm as is" in text


async def test_nothing_before_the_inbox_is_drained(db, smtp):
    await _setup(db)
    await _run(db, filed=4)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=4, drained=False))
    assert out == "not_settled"
    dry_only = [{"dry_run": True, "status": "ok", "inbox_drained": True}]
    assert await lifecycle_mail.after_sequence(db, PID, dry_only) == "not_settled"
    assert _messages(smtp) == [] and await _rows(db) == []


async def test_first_ready_never_after_the_trial_ready_mail_and_back(db, smtp):
    await _setup(db)
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at, "
        "ready_mail_sent_at) VALUES (?, 'synthetic-hash-1136', 'welcome_email', "
        "'2031-09-01', '2031-03-01')",
        (PID,),
    )
    await db.db.commit()
    await _run(db, filed=3)
    out = await lifecycle_mail.after_sequence(db, PID, _reports(filed=3))
    assert out == "digest_sent"  # the trial's ready mail stands for first_ready
    assert [m["X-Mailin-Tag"] for m in _messages(smtp)] == ["lifecycle_digest"]


async def test_trial_ready_mail_skipped_after_the_lifecycle_first_ready(db, smtp):
    await _setup(db)
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-hash-1136b', 'welcome_email', '2031-09-01')",
        (PID,),
    )
    await db.insert_document(
        make_doc(file_id="holding:synth1136", filename="held.pdf", document_date=date(2031, 4, 5)),
        patient_id=PID,
    )
    async with db.db.execute("SELECT id FROM documents WHERE file_id = 'holding:synth1136'") as c:
        doc_id = (await c.fetchone())[0]
    await db.update_structured_metadata(doc_id, json.dumps({"holding": {"extract": "done"}}))
    await db.db.commit()
    assert await db.trials_awaiting_ready_mail()  # due for the trial mail
    await _run(db, filed=1)
    assert await lifecycle_mail.after_sequence(db, PID, _reports(filed=1)) == "first_ready_sent"
    assert await trial_funnel.send_due_ready_mails(db) == 0
    assert (await db.get_trial(patient_id=PID))["ready_mail_sent_at"] is None


# ── counts and kicks ─────────────────────────────────────────────────────


def test_sequence_counts_from_reports():
    reports = [
        {"dry_run": True, "documents": [{"result": "filed"}] * 9},
        {"blocked": "patient_busy"},
        {"error": "synthetic"},
        {
            "dry_run": False,
            "status": "ok",
            "inbox_drained": True,
            "documents": [
                {"source": "x", "result": "filed"},
                {"source": "y", "result": "review_needed"},
                {"source": "inbox/z", "result": "review"},
                {"source": "w", "result": "skipped"},
            ],
            "awaiting_review": ["inbox/z", "inbox/v"],
        },
    ]
    assert lifecycle_mail.sequence_counts(reports) == {
        "real": True,
        "filed": 1,
        "drained": True,
        "inbox_review": 3,  # y, inbox/z (once), inbox/v
    }
    assert lifecycle_mail.sequence_counts([]) == {
        "real": False,
        "filed": 0,
        "drained": False,
        "inbox_review": 0,
    }


async def test_new_values_count_skips_re_extracted_versions(db):
    await _setup(db)
    for code, version, created in (
        ("HGB", 1, "2031-06-01 08:15:00"),
        ("PLT", 2, "2031-06-01 08:15:00"),  # a re-extraction of an older fact
        ("WBC", 1, "2031-05-01 08:15:00"),  # before the window
    ):
        await db.db.execute(
            "INSERT INTO clinical_records (patient_id, record_type, param, value_num, "
            "source, created_at, version_id) VALUES (?, 'lab', ?, 1.0, 'manual', ?, ?)",
            (PID, code, created, version),
        )
    await db.db.commit()
    assert await db.count_new_values_since(patient_id=PID, since="2031-05-15") == 1


async def test_kicks_spawn_in_the_background_and_dedupe(db, monkeypatch):
    seen: list[tuple] = []

    async def _reauth(db_, pid, reason):
        seen.append(("reauth", pid, reason))
        return "sent"

    async def _welcome(db_, pid):
        seen.append(("welcome", pid))
        return "sent"

    monkeypatch.setattr(lifecycle_mail, "send_reauth", _reauth)
    monkeypatch.setattr(lifecycle_mail, "send_welcome", _welcome)
    lifecycle_mail.kick_reauth(db, PID, "needs_reauth")
    lifecycle_mail.kick_reauth(db, PID, "needs_reauth")  # within the hour: no second try
    lifecycle_mail.kick_reauth(db, PID, "folder_not_found")
    lifecycle_mail.kick_welcome(db, PID)
    await asyncio.gather(*list(lifecycle_mail._BACKGROUND))
    assert sorted(seen) == [
        ("reauth", PID, "folder_not_found"),
        ("reauth", PID, "needs_reauth"),
        ("welcome", PID),
    ]


async def test_server_hooks_ask_for_the_reconnect_mail(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        lifecycle_mail, "kick_reauth", lambda db, pid, reason: calls.append((pid, reason))
    )
    for count in (1, 2, server._FOLDER_404_THRESHOLD, server._FOLDER_404_THRESHOLD + 1):
        server._note_folder_suspended(object(), "p-folder", count)
    assert calls == [("p-folder", "folder_not_found")]  # only when the suspension starts

    class RefreshError(Exception):
        pass

    calls.clear()
    pid = "p-grant-1136"
    try:
        exc = RefreshError("invalid_grant: Token has been expired or revoked.")
        server._handle_sync_exception(pid, "gdrive", exc)  # no db: nothing asked
        server._invalid_grant_tokens.discard((pid, "gdrive"))
        server._handle_sync_exception(pid, "gdrive", exc, db=object())
        server._handle_sync_exception(pid, "gdrive", exc, db=object())  # already known
    finally:
        server._invalid_grant_tokens.discard((pid, "gdrive"))
    assert calls == [(pid, "needs_reauth")]


def test_refresh_invalid_grant_detection():
    class _Resp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body

        def json(self):
            if isinstance(self._body, Exception):
                raise self._body
            return self._body

    class _HTTPError(Exception):
        def __init__(self, response):
            super().__init__("Client error '400 Bad Request'")
            self.response = response

    detect = server._is_refresh_invalid_grant
    assert detect(_HTTPError(_Resp(400, {"error": "invalid_grant"})))
    assert not detect(_HTTPError(_Resp(400, {"error": "invalid_client"})))
    assert not detect(_HTTPError(_Resp(500, {"error": "invalid_grant"})))
    assert not detect(_HTTPError(_Resp(400, ValueError("not json"))))
    assert not detect(TimeoutError("synthetic"))


# ── welcome right after creation (maintainer request 2026-12-15) ──────────


async def test_welcome_without_a_drive_folder_asks_to_connect_one_first(db, smtp):
    await _setup(db)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    text = _parts(_messages(smtp)[0])["text/plain"]
    assert "first connect a Google Drive folder in the dashboard" in text
    assert "a folder without subfolders" in text  # U-082: what the wizard accepts


async def test_welcome_with_a_drive_folder_keeps_the_old_wording(db, smtp, monkeypatch):
    await _setup(db)

    async def linked(_db, _pid):
        return True

    monkeypatch.setattr(lifecycle_mail, "_drive_connected", linked)
    assert await lifecycle_mail.send_welcome(db, PID) == "sent"
    text = _parts(_messages(smtp)[0])["text/plain"]
    assert "first connect" not in text
    assert "into the 00-inbox folder of your Google Drive folder" in text


async def test_drive_connected_reads_the_patient_s_folder(db):
    assert await lifecycle_mail._drive_connected(db, PID) is False


def test_slovak_welcome_without_drive_says_connect_first():
    mail = lifecycle_mail.render(
        "welcome",
        "sk",
        lifecycle_mail.MailContext(recipient=CARER, drive_connected=False),
    )
    assert "najprv si v Zdravomate pripojte priečinok na Google Drive" in mail.text
    assert "prehľad" not in mail.text  # U-040: the dashboard is named by the brand


@pytest.mark.usefixtures("api")
async def test_creating_a_patient_asks_for_the_welcome(db, monkeypatch):
    kicked = []
    monkeypatch.setattr(lifecycle_mail, "kick_welcome", lambda _db, pid: kicked.append(pid))
    status, body = await _create(db, "synth1136-welcome")
    assert status == 201
    assert kicked == [body["patient"]["patient_id"]]
