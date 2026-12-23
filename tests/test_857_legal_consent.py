"""#857: consent recorded at patient creation, wizard explainer, legal text drift.

* ``POST /api/patients`` refuses a body without ``consent: true`` and the
  current ``CONSENT_VERSION`` (every caller, the operator included) and writes
  nothing;
* the stored consent row holds the version, the time and a keyed hash of the
  caller's e-mail, never the e-mail; patient + consent are one transaction;
* the wizard has a required, bilingual consent checkbox linking /privacy and
  /terms, sends the same version as the server, and explains Google's
  "unverified app" screen before the OAuth button;
* /privacy and /terms keep the claims the pipeline backs (string checks, so a
  later edit that drifts from the code is caught).

All values are synthetic.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from oncofiles import patient_consent, server
from oncofiles.database import Database
from oncofiles.models import Patient
from oncofiles.patient_consent import CONSENT_VERSION
from oncofiles.secrets_keys import caller_email_hash

SRC = Path(server.__file__).parent
ROOT = SRC.parent.parent
HTML = (SRC / "dashboard.html").read_text()
JS = (SRC / "dashboard.js").read_text()
CALLER = "synthetic.carer.857@example.test"
SLUG = "synthetic-857"


@pytest.fixture(autouse=True)
def _fresh_legal():
    server._PRIVACY_HTML = None
    server._TERMS_HTML = None
    yield
    server._PRIVACY_HTML = None
    server._TERMS_HTML = None


@pytest.fixture
def api(monkeypatch):
    """Dashboard session caller (non-admin, onboarding open), no side effects."""

    async def _no_notify(**_kwargs):
        return None

    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-857")
    monkeypatch.setattr("oncofiles.config.ONBOARDING_MODE", "open")
    monkeypatch.setattr(server, "_notify_admin_onboarding_event", _no_notify)
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    # an HTTP session caller: no static bearer (tests run with MCP_TRANSPORT=stdio,
    # which _check_bearer would trust as the operator)
    monkeypatch.setattr(
        server, "_check_bearer", lambda req: server.JSONResponse({}, status_code=401)
    )
    monkeypatch.setattr(server, "_check_rate_limit", lambda label, **_kw: None)
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: CALLER)


def _request(db: Database, body) -> MagicMock:
    request = MagicMock()
    request.headers = {}
    request.cookies = {}

    async def _json():
        return body

    request.json = _json
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    return request


def _body(**extra) -> dict:
    return {
        "patient_id": SLUG,
        "display_name": "Synthetic Person",
        "date_of_birth": "1901-02-03",
        "consent": True,
        "consent_version": CONSENT_VERSION,
        **extra,
    }


async def _post(db: Database, body) -> tuple[int, dict]:
    resp = await server.api_create_patient(_request(db, body))
    return resp.status_code, json.loads(resp.body)


async def _consent_rows(db: Database) -> list[dict]:
    async with db.db.execute("SELECT * FROM patient_consents") as cur:
        return [dict(r) for r in await cur.fetchall()]


# ── server refusal ───────────────────────────────────────────────────────


def test_consent_version_is_the_approved_one():
    assert CONSENT_VERSION == "2026-12-23"  # #1618: dashboard bug reports are stored on GitHub


@pytest.mark.usefixtures("api")
@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"consent": None}, patient_consent.CONSENT_REQUIRED),
        ({"consent": False}, patient_consent.CONSENT_REQUIRED),
        ({"consent": "true"}, patient_consent.CONSENT_REQUIRED),
        ({"consent": 1}, patient_consent.CONSENT_REQUIRED),
        ({"consent_version": None}, patient_consent.CONSENT_VERSION_MISMATCH),
        ({"consent_version": "2026-01-01"}, patient_consent.CONSENT_VERSION_MISMATCH),
        ({"consent_version": CONSENT_VERSION + " "}, patient_consent.CONSENT_VERSION_MISMATCH),
    ],
)
async def test_create_patient_refused_without_valid_consent(db: Database, change, code):
    body = _body()
    for key, value in change.items():
        if value is None:
            body.pop(key)
        else:
            body[key] = value
    status, data = await _post(db, body)
    assert status == 400
    assert data["code"] == code and data["consent_version"] == CONSENT_VERSION
    assert data["error_sk"] and data["error_en"]
    # Nothing was written.
    assert await db.get_patient_by_slug(SLUG) is None
    assert await _consent_rows(db) == []


async def test_operator_must_pass_consent_too(db: Database, monkeypatch):
    """The static bearer (operator/admin) gets no exemption."""
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-857")
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(server, "_check_bearer", lambda req: None)  # operator
    monkeypatch.setattr(server, "_check_rate_limit", lambda label, **_kw: None)

    async def _no_notify(**_kwargs):
        return None

    monkeypatch.setattr(server, "_notify_admin_onboarding_event", _no_notify)
    body = _body()
    del body["consent"]
    status, data = await _post(db, body)
    assert status == 400 and data["code"] == patient_consent.CONSENT_REQUIRED
    assert await db.get_patient_by_slug(SLUG) is None

    status, data = await _post(db, _body())
    assert status == 201
    pid = data["patient"]["patient_id"]
    [row] = await db.get_patient_consents(patient_id=pid)
    assert row["is_admin"] == 1
    assert row["caller_email_hash"] is None  # the operator has no e-mail
    assert row["consent_version"] == CONSENT_VERSION


# ── stored record ────────────────────────────────────────────────────────


@pytest.mark.usefixtures("api")
async def test_consent_row_holds_version_time_and_keyed_hash_never_the_email(db: Database):
    # security review 2026-12-15: a non-admin can only name themself, so the
    # caregiver defaults to the caller; the row still holds the CALLER's hash
    status, data = await _post(db, _body())
    assert status == 201
    pid = data["patient"]["patient_id"]

    rows = await _consent_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row["patient_id"] == pid
    assert row["consent_version"] == CONSENT_VERSION
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["consented_at"])
    assert row["is_admin"] == 0
    # The hash of the signed-in CALLER (who gave consent), keyed, not a bare digest.
    assert row["caller_email_hash"] == caller_email_hash(CALLER)
    assert re.fullmatch(r"[0-9a-f]{64}", row["caller_email_hash"])
    import hashlib

    assert row["caller_email_hash"] != hashlib.sha256(CALLER.encode()).hexdigest()
    # No e-mail anywhere in the row.
    flat = json.dumps(row)
    assert "@" not in flat and "example.test" not in flat
    assert await db.get_patient_consents(patient_id=pid) == rows


async def test_patient_and_consent_are_one_transaction(db: Database):
    """A failing consent write leaves no patient behind."""
    await db.db.execute("DROP TABLE patient_consents")
    await db.db.commit()
    with pytest.raises(Exception):  # noqa: B017 - any DB error
        await db.insert_patient(
            Patient(patient_id=SLUG, display_name="Synthetic Person"),
            consent_version=CONSENT_VERSION,
            consent_caller_hash="0" * 64,
        )
    assert await db.get_patient_by_slug(SLUG) is None


async def test_consent_rows_are_patient_scoped(db: Database):
    a = await db.insert_patient(
        Patient(patient_id="synthetic-a", display_name="A"), consent_version=CONSENT_VERSION
    )
    b = await db.insert_patient(Patient(patient_id="synthetic-b", display_name="B"))
    assert len(await db.get_patient_consents(patient_id=a.patient_id)) == 1
    assert await db.get_patient_consents(patient_id=b.patient_id) == []  # no row without consent


def test_migration_is_additive_without_backfill():
    sql = (ROOT / "migrations" / "093_patient_consents.sql").read_text()
    code = "\n".join(line for line in sql.splitlines() if not line.strip().startswith("--"))
    assert "CREATE TABLE IF NOT EXISTS patient_consents" in code
    assert "patient_id TEXT NOT NULL REFERENCES patients(patient_id)" in code
    for verb in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER"):
        assert verb not in code.upper(), verb
    assert "email TEXT" not in code.replace("caller_email_hash TEXT", "")


# ── wizard ───────────────────────────────────────────────────────────────


def _step(n: int) -> str:
    start = HTML.index(f'<div id="wiz-step-{n}"')
    return HTML[start : HTML.index(f'<div id="wiz-step-{n + 1}"', start)]


def test_wizard_has_a_required_bilingual_consent_checkbox():
    step1 = _step(1)
    tag = re.search(r'<input type="checkbox" id="wiz-consent"[^>]*>', step1)
    assert tag and "required" in tag.group(0)
    label = step1[step1.index('<label class="wizard-consent" for="wiz-consent">') :]
    label = label[: label.index("</label>")]
    sk = re.search(r'data-sk="([^"]+)"', label).group(1)
    en = re.search(r'data-en="([^"]+)"', label).group(1)
    assert "súhlas" in sk and "zdravotné údaje" in sk and "zákonný zástupca" in sk
    assert "consent" in en and "health data" in en and "legal guardian" in en
    assert 'href="/privacy"' in step1 and 'href="/terms"' in step1
    # The checkbox comes before the create button.
    assert step1.index('id="wiz-consent"') < step1.index('id="wiz-create-btn"')


def test_wizard_sends_the_server_consent_version():
    m = re.search(r"var CONSENT_VERSION = '([^']+)';", JS)
    assert m and m.group(1) == CONSENT_VERSION
    submit = JS[JS.index("async function wizardStep1Submit()") :]
    submit = submit[: submit.index("\n    }\n")]
    assert "getElementById('wiz-consent').checked" in submit
    assert "consent: true" in submit and "consent_version: CONSENT_VERSION" in submit
    assert "innerHTML" not in submit


def test_wizard_explains_the_google_screen_before_the_oauth_button():
    step2 = _step(2)
    explainer = step2.index('id="wiz-google-explainer"')
    assert explainer < step2.index('data-action="wizardStep2Auth"')
    box = step2[explainer : step2.index("</div>", explainer)]
    assert "hasn’t verified this app" in box  # both languages quote Google's wording
    assert box.count("hasn’t verified this app") >= 3  # data-sk, data-en, text
    assert "100" in box and "myaccount.google.com/permissions" in box
    assert "celému vášmu Google Drive" in box and "whole Google Drive" in box
    assert "read-only" not in step2  # the scope is full drive (read and write)


def test_new_wizard_markup_has_no_inline_handlers_or_html_injection():
    for block in (_step(1), _step(2)):
        assert not re.search(r"\son[a-z]+\s*=", block)
        assert "data-html" not in block


# ── legal pages ──────────────────────────────────────────────────────────


async def _text(route) -> str:
    return (await route(None)).body.decode()


async def test_privacy_matches_the_pipeline():
    html = await _text(server.privacy_policy)
    # local processing, Drive as the store, no cloud in the background
    assert "local AI model on our own server in Slovakia (EU)" in html
    assert "does not send your documents to any cloud AI service" in html
    assert "<strong>Google Drive</strong>" in html and "your original files" in html
    assert "whole Google" in html and "only the folder you choose" in html
    assert "hasn't verified this app" in html and "at most 100" in html
    # consent record, access log, rights
    assert "Consent version 2026-12-23" in html
    assert "keyed hash of your\ne-mail address" in html or "keyed hash of your e-mail" in html
    assert "GDPR Art. 9(2)(a)" in html
    assert "within 30 days" in html
    # #1110 (maintainer decision 2026-12-03): onboarding is open
    assert "Anyone with a Google account can sign in, create a patient and connect" in _flat(html)
    assert "cannot connect their own Google Drive" not in html
    assert "invitation" not in html.lower()
    assert "general health records" in html
    assert "verification state" in html
    # backups without retention numbers the repo does not document
    assert "kept for a limited time" in html
    assert "7 daily" not in html and "6 monthly" not in html and "14 days" not in html
    assert "only the 5 newest" in html  # pre_store.KEEP


async def test_privacy_numbers_match_the_code():
    from oncofiles import app_log, dashboard_audit, pre_store

    html = await _text(server.privacy_policy)
    assert pre_store.KEEP == 5 and "only the 5 newest" in html
    assert "kept for 7 days" in html
    assert app_log.DEFAULT_RETENTION_DAYS == 7
    # #706: other server logs (container logs) are cut by a host timer, RUNBOOK lifecycle
    assert "Server logs rotate automatically and are kept for at most 30 days." in html
    # #868 (merged after this text was drafted): the dashboard access log expires
    assert dashboard_audit.DEFAULT_RETENTION_DAYS == 90
    assert "deleted automatically after 90 days" in html
    assert "dashboard access log after 90 days" in html
    assert "does not delete data\nautomatically" not in html


async def test_terms_record_consent_and_manual_rights():
    html = await _text(server.terms_of_service)
    assert "Consent version 2026-12-23" in html
    assert "legal guardian" in html
    assert "within 30 days" in html
    # #1110 (maintainer decision 2026-12-03): onboarding is open
    assert "Anyone with a Google account can sign in, create a patient and connect" in _flat(html)
    assert "cannot connect their own Google Drive" not in html
    assert "invitation" not in html.lower()
    assert "500 documents per patient" in html


async def test_terms_and_privacy_state_consent_by_sending():
    """#950 (maintainer decision 2026-11-21): sending documents to a patient
    document address means agreeing to the terms; SK and EN, version bumped."""
    terms = await _text(server.terms_of_service)
    privacy = await _text(server.privacy_policy)
    terms_sk = _flat(await _text(server.terms_of_service_sk))
    privacy_sk = _flat(await _text(server.privacy_policy_sk))
    assert 'id="by-email"' in terms and 'id="by-email"' in privacy
    assert 'id="by-email"' in terms_sk and 'id="by-email"' in privacy_sk
    assert (
        "Whoever sends documents to a patient's document e-mail address agrees to these terms"
        in (terms.replace("\n", " "))
    )
    # #1008: the Slovak text lives on the Slovak pages
    assert "Kto pošle dokumenty na e-mailovú adresu pacienta pre dokumenty, súhlasí s týmito" in (
        terms_sk
    )
    flat = privacy.replace("\n", " ")
    assert "Whoever sends documents to that address agrees to the" in flat
    assert "Kto pošle dokumenty na túto adresu, súhlasí s" in privacy_sk
    assert "The text of the caregiver's e-mail is not stored, and no e-mail text is read by" in flat
    assert "Text e-mailu opatrovateľa sa neukladá a žiadny text e-mailu nečíta AI model" in (
        privacy_sk
    )
    # #976 (consent version 2026-11-22.2): the quarantined mail's text and previews
    assert "the plain text of such an e-mail is kept with them, encrypted, for the same" in flat
    assert "period and deleted together with the files" in flat
    assert "čistý text takého e-mailu sa uchováva spolu s nimi, zašifrovaný, rovnako dlho" in (
        privacy_sk
    )
    assert "vymaže sa spolu so súbormi" in privacy_sk
    # #950 quarantine (maintainer decision 2026-11-22, consent version 2026-11-22)
    assert "anyone other than the caregiver are held encrypted in quarantine" in flat
    assert "30-day trash and are then deleted (approved ones are filed normally)" in flat
    assert "the sender gets no reply" in flat
    assert "ktokoľvek iný než opatrovateľ, čakajú zašifrované v karanténe" in privacy_sk
    assert "30 dní v koši a potom sa vymažú" in privacy_sk
    assert "odosielateľ nedostane žiadnu odpoveď" in privacy_sk
    # #950 (maintainer decision 2026-11-27): seven days to decide
    assert "for at most 7 days" in flat and "najviac 7 dní" in privacy_sk
    assert "Consent version 2026-12-23" in terms and "Consent version 2026-12-23" in privacy
    assert "Verzia súhlasu 2026-12-23" in terms_sk and "Verzia súhlasu 2026-12-23" in privacy_sk
    # #1618: dashboard bug reports are stored in a private GitHub repository
    assert "only when you send a bug report from the dashboard" in flat
    assert "issue in our private GitHub repository" in flat
    assert "pošlete hlásenie chyby" in privacy_sk
    assert "súkromnom repozitári na GitHube" in privacy_sk


async def test_privacy_states_backup_restore_after_an_unclaimed_trial():
    """#950 phase 2 (maintainer decision): one sentence, SK and EN, version bumped."""
    flat = (await _text(server.privacy_policy)).replace("\n", " ")
    assert (
        "Documents removed after an unclaimed trial can still be restored from encrypted "
        "backups for up to 6 months." in flat
    )
    assert (
        "Dokumenty odstránené po nevyužitej skúšobnej dobe sa ešte najviac 6 mesiacov dajú "
        "obnoviť zo šifrovaných záloh." in _flat(await _text(server.privacy_policy_sk))
    )


def _flat(html: str) -> str:
    return " ".join(html.split())


async def test_slovak_privacy_matches_the_pipeline():
    """#1008: every claim test_privacy_matches_the_pipeline / _numbers_match_the_code
    locks on /privacy is also stated on /sk/privacy."""
    from oncofiles import app_log, dashboard_audit, pre_store

    html = _flat(await _text(server.privacy_policy_sk))
    assert "na lokálnom AI modeli na našom vlastnom serveri na Slovensku (EÚ)" in html
    assert "neposiela vaše dokumenty žiadnej cloudovej AI službe" in html
    assert "<strong>Google Drive</strong>" in html and "vaše pôvodné súbory" in html
    assert "k celému vášmu Google Drive" in html
    assert "len priečinok, ktorý pre pacienta vyberiete" in html
    assert "Google túto aplikáciu neoveril" in html and "najviac 100" in html
    assert "kľúčovaný odtlačok (hash) vašej e-mailovej adresy" in html
    assert "čl. 9 ods. 2 písm. a) GDPR" in html
    assert "do 30 dní" in html
    assert "Ktokoľvek s účtom Google sa môže prihlásiť, vytvoriť pacienta" in html  # #1110
    assert "nemôžu pripojiť" not in html and "pozván" not in html and "pozvan" not in html
    assert "bežné zdravotné záznamy" in html and "stav overenia" in html
    assert "uchovávané obmedzený čas" in html
    assert pre_store.KEEP == 5 and "len 5 najnovších" in html
    assert app_log.DEFAULT_RETENTION_DAYS == 7 and "uchováva sa 7 dní" in html
    assert "Serverové logy sa automaticky rotujú a uchovávajú najviac 30 dní." in html
    assert dashboard_audit.DEFAULT_RETENTION_DAYS == 90
    assert "automaticky vymažú po 90 dňoch" in html
    assert "záznam prístupov do dashboardu po 90 dňoch" in html
    assert "Zdravomat nikdy nič natrvalo nemaže" in html
    assert "nikdy nie s menom pacienta" in html and "sledovací pixel" in html


async def test_slovak_terms_record_consent_and_manual_rights():
    html = _flat(await _text(server.terms_of_service_sk))
    assert "Verzia súhlasu 2026-12-23" in html
    assert "zákonný zástupca" in html
    assert "do 30 dní" in html
    assert "Ktokoľvek s účtom Google sa môže prihlásiť, vytvoriť pacienta" in html  # #1110
    assert "nemôžu pripojiť" not in html and "pozván" not in html and "pozvan" not in html
    assert "500 dokumentov na pacienta" in html
    assert "nikdy natrvalo nemaže súbory" in html


async def test_privacy_states_the_chat_history_rules():
    """#1022: chat history encrypted per patient, 90 days -> trash, text deleted
    30 days later, local model only, in the export, erased with the patient."""
    from oncofiles import chat_retention_sql

    assert chat_retention_sql.TRASH_AFTER_DAYS == 90
    assert chat_retention_sql.PURGE_AFTER_TRASH_DAYS == 30
    en = _flat(await _text(server.privacy_policy))
    assert "encrypted separately for each patient" in en
    assert "only by the local AI model on our own server, never by a cloud AI model" in en
    assert "After 90 days a conversation moves to the trash" in en
    assert "30 days later its text is permanently deleted" in en
    assert "included in the patient's data export and is deleted together with the patient" in en
    assert "its text is deleted 30 days later (section 3)" in en
    sk = _flat(await _text(server.privacy_policy_sk))
    assert "zašifrované zvlášť pre každého pacienta" in sk
    assert "len lokálny AI model na našom vlastnom serveri, nikdy cloudový AI model" in sk
    assert "Po 90 dňoch sa konverzácia presunie do koša" in sk
    assert "o 30 dní neskôr sa jej text natrvalo vymaže" in sk
    assert "súčasťou exportu údajov pacienta a vymaže sa spolu s pacientom" in sk


async def test_privacy_states_the_chat_trace_rule():
    """#1049 (maintainer approval 2026-11-29): the encrypted per-turn trace,
    7 days, owner only; the code keeps the same 7 days."""
    from oncofiles import chat_retention_sql

    assert chat_retention_sql.TRACE_KEEP_DAYS == 7
    en = _flat(await _text(server.privacy_policy))
    assert (
        "To fix errors, we keep an encrypted record of the steps of each chat answer for 7 days; "
        "only the account owner can see it."
    ) in en
    sk = _flat(await _text(server.privacy_policy_sk))
    assert (
        "Pre opravu chýb ukladáme 7 dní šifrovaný záznam krokov každej odpovede chatu; "
        "vidí ho len vlastník účtu."
    ) in sk


async def test_privacy_states_the_health_facts_rules():
    """#1563: what an AI assistant saves on request (chat_statements, #1558/#1560).
    Each sentence is pinned to the code that makes it true."""
    import inspect

    from oncofiles import chat_store, data_rights, health_facts, store_map
    from oncofiles.tools import health_facts as hf_tools

    en = _flat(await _text(server.privacy_policy))
    sk = _flat(await _text(server.privacy_policy_sk))
    assert 'id="health-facts"' in en and 'id="health-facts"' in sk
    assert "Health facts saved by your AI assistant" in en
    assert "Zdravotné údaje, ktoré uloží váš AI asistent" in sk
    # only on request, into the named record
    assert "Nothing is saved unless you ask for it." in en
    assert "Bez vašej žiadosti sa neuloží nič." in sk
    assert "the assistant has to name the record and say whom it is about" in en
    assert "asistent musí určiť záznam a povedať, koho sa týka" in sk
    assert "record_ref" in inspect.getsource(health_facts.resolve_record)
    # sealed words, fixed rules, no model
    assert "Your words are stored encrypted." in en and "Vaše slová sú uložené zašifrované." in sk
    assert "said_span" in chat_store.TEXT_FIELDS and "AES-GCM" in chat_store.__doc__
    # #1582: true with HEALTH_FACTS_LLM_ASSIST off and on: fixed rules, and at most
    # the local model's help with a split or a missing unit, checked by the rules
    assert "Tidying follows fixed rules." in en and "Úprava sa riadi pevnými pravidlami." in sk
    assert "no AI model" not in en and "žiadny AI model" not in sk
    assert "a model that runs on our own server may help split it or decide the unit" in en
    assert "môže ju pomôcť rozdeliť alebo určiť jednotku model, ktorý beží na našom vlastnom" in sk
    assert "it gets only the name, the value and the unit as you said them" in en
    assert "dostane len názov, hodnotu a jednotku tak, ako ste ich povedali" in sk
    assert "the server checks its answer against the same rules" in en
    assert "server jeho odpoveď skontroluje podľa tých istých pravidiel" in sk
    assert "your assistant asks you when it is not clear" in en
    assert "ak to nie je jasné, asistent sa vás opýta" in sk
    assert "never sends these items to a cloud AI model" in en
    assert "tieto položky nikdy neposiela cloudovému AI modelu" in sk
    assert "nothing here calls a model" in chat_store.__doc__
    from oncofiles import chat_split

    assert set(json.loads(chat_split.user_message("n", "1/2", None, []))) == {
        "name_as_said", "value_as_said", "unit_as_said", "candidates"
    }  # fmt: skip
    assert chat_split.CALLER == "health_facts_split"
    assert "said_span" not in inspect.getsource(chat_split)
    # not verified, printed values win
    assert "marked as said in a conversation and not verified" in en
    assert "označená ako povedaná v rozhovore a neoverená" in sk
    assert chat_store.SAID_IN_CHAT == "said_in_chat"
    assert "the printed value stands" in en and "platí vytlačená hodnota" in sk
    assert "differs_from_document" in chat_store.DOCUMENT_RELATIONS
    # retention, soft withdrawal, export + erasure
    assert "kept as long as the record exists" in en
    assert "uchovávame, kým záznam existuje" in sk
    assert "a withdrawn item is marked as withdrawn, not deleted" in en
    assert "stiahnutá položka sa označí ako stiahnutá, nevymaže sa" in sk
    assert "retracted" in chat_store.STATUSES
    rule = next(r for r in data_rights.REGISTRY if r.table == "chat_statements")
    assert rule.export and rule.decoder == "chat_statement"
    assert "chat_statements" in store_map.TABLES
    assert "health_facts_retract" in inspect.getsource(hf_tools)
    # the provider's own terms; revoking an assistant
    assert "under that provider's own terms" in en and "podľa vlastných podmienok" in sk
    assert "does not erase copies the provider keeps" in en
    assert "nevymaže kópie, ktoré si uchováva poskytovateľ" in sk
    assert '"Connected assistants"' in en and "„Pripojení asistenti“" in sk
    html = (Path(server.__file__).parent / "dashboard.html").read_text()
    assert 'data-sk="Pripojení asistenti" data-en="Connected assistants"' in html
