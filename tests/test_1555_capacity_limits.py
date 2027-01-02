"""#1555: DCR dedupe + daily cap, the daily sign-up budget, the token-less
client dry-run count. Synthetic data only."""

from __future__ import annotations

import inspect
import json
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Route
from starlette.testclient import TestClient

from oncofiles import capacity_limits, inbound_welcome, job_dryrun, mcp_errors, server
from oncofiles.database import Database
from oncofiles.models import Patient
from oncofiles.patient_consent import CONSENT_VERSION
from oncofiles.persistent_oauth import PersistentOAuthProvider, RegistrationCapacityError
from oncofiles.register_guard import RegisterJSONGuardMiddleware

CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
CARER = "carer-cap@example.test"
INVITEE = "invitee-cap@example.test"
DCR_CAP = 3
SIGNUP_CAP = 4
RESERVE = 2


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (
        capacity_limits.DCR_ENV,
        capacity_limits.DCR_DEDUPE_ENV,
        capacity_limits.SIGNUP_ENV,
        capacity_limits.RESERVE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    capacity_limits.reset_for_tests()
    yield
    capacity_limits.reset_for_tests()


@pytest.fixture
async def odb():
    database = Database(":memory:")
    await database.connect()
    await database.migrate()
    yield database
    await database.close()


def _client(name: str = "Synthetic Connector", uris=(CLAUDE_CALLBACK,), *, public=True):
    return OAuthClientInformationFull(
        client_id=str(uuid.uuid4()),
        client_secret=None if public else uuid.uuid4().hex,
        client_id_issued_at=1,
        redirect_uris=list(uris),
        client_name=name,
        grant_types=["authorization_code", "refresh_token"],
        token_endpoint_auth_method="none" if public else "client_secret_post",
    )


async def _rows(db) -> int:
    async with db.db.execute("SELECT COUNT(*) FROM mcp_oauth_clients") as cur:
        return (await cur.fetchone())[0]


# ── DCR dedupe ───────────────────────────────────────────────────────────


async def test_dedupe_off_by_default_every_registration_is_a_row(odb):
    p = PersistentOAuthProvider(db=odb)
    await p.register_client(_client())
    await p.register_client(_client())
    assert await _rows(odb) == 2


async def test_identical_registration_reuses_the_client(odb, monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    p = PersistentOAuthProvider(db=odb)
    first = _client()
    await p.register_client(first)
    second = _client()
    await p.register_client(second)
    assert second.client_id == first.client_id
    assert second.client_secret is None
    assert await _rows(odb) == 1
    assert capacity_limits.status()["dcr"]["deduped"] == 1


async def test_confidential_registration_never_gets_an_existing_secret(odb, monkeypatch):
    """Security: DCR is open and vendor callbacks are public, so identical
    metadata must never hand out another client's id or secret."""
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    p = PersistentOAuthProvider(db=odb)
    first = _client(public=False)
    await p.register_client(first)
    second = _client(public=False)
    minted_id, minted_secret = second.client_id, second.client_secret
    await p.register_client(second)
    assert second.client_id == minted_id != first.client_id
    assert second.client_secret == minted_secret != first.client_secret
    assert await _rows(odb) == 2
    # a public request never reuses a confidential row either
    public = _client()
    await p.register_client(public)
    assert public.client_id not in (first.client_id, second.client_id)
    assert public.client_secret is None


async def test_dedupe_works_across_containers(odb, monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    first = _client()
    await PersistentOAuthProvider(db=odb).register_client(first)
    other = PersistentOAuthProvider(db=odb)  # the other container, empty memory
    second = _client()
    await other.register_client(second)
    assert second.client_id == first.client_id
    assert await other.get_client(first.client_id) is not None


@pytest.mark.parametrize(
    "variant",
    [
        {"name": "Another Synthetic Connector"},
        {"uris": (CLAUDE_CALLBACK, "https://claude.com/api/mcp/auth_callback")},
        {"uris": ("http://127.0.0.1:7777/callback",)},
    ],
)
async def test_different_registration_is_a_new_client(odb, monkeypatch, variant):
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    p = PersistentOAuthProvider(db=odb)
    first = _client()
    await p.register_client(first)
    second = _client(**variant)
    await p.register_client(second)
    assert second.client_id != first.client_id
    assert await _rows(odb) == 2


async def test_redirect_uri_order_does_not_matter(odb, monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    both = (CLAUDE_CALLBACK, "https://claude.com/api/mcp/auth_callback")
    p = PersistentOAuthProvider(db=odb)
    first = _client(uris=both)
    await p.register_client(first)
    second = _client(uris=tuple(reversed(both)))
    await p.register_client(second)
    assert second.client_id == first.client_id


LOOPBACK_CALLBACK = "http://127.0.0.1:7777/callback"


@pytest.mark.parametrize(("uri", "reused"), [(CLAUDE_CALLBACK, True), (LOOPBACK_CALLBACK, False)])
async def test_only_a_vendor_registration_is_reused_after_the_window(odb, monkeypatch, uri, reused):
    """Everybody of one vendor sends the same registration: the client of two
    days ago answers it, also with the day's cap used up by other names."""
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    p = PersistentOAuthProvider(db=odb)
    first = _client(uris=(uri,))
    await p.register_client(first)
    two_days_ago = capacity_limits.window_start(time.time() - 24 * 3600)
    await odb.db.execute(
        "UPDATE mcp_oauth_clients SET created_at = ? WHERE client_id = ?",
        (two_days_ago, first.client_id),
    )
    await odb.db.commit()
    monkeypatch.setenv(capacity_limits.DCR_ENV, "1")
    await p.register_client(_client(name="Different Synthetic Connector"))
    second = _client(uris=(uri,))
    if reused:
        await p.register_client(second)
        assert second.client_id == first.client_id
    else:
        with pytest.raises(RegistrationCapacityError):
            await p.register_client(second)


# ── DCR daily cap ────────────────────────────────────────────────────────


async def test_dcr_cap_refuses_over_the_cap_and_writes_nothing(odb, monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_ENV, str(DCR_CAP))
    p = PersistentOAuthProvider(db=odb)
    for _ in range(DCR_CAP):
        await p.register_client(_client())
    extra = _client()
    with pytest.raises(RegistrationCapacityError):
        await p.register_client(extra)
    assert await _rows(odb) == DCR_CAP
    assert await p.get_client(extra.client_id) is None
    st = capacity_limits.status()["dcr"]
    assert st["cap"] == DCR_CAP and st["refused"] == 1 and st["alerting"] is True


async def test_dcr_cap_holds_across_two_containers(odb, monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_ENV, str(DCR_CAP))
    a, b = PersistentOAuthProvider(db=odb), PersistentOAuthProvider(db=odb)
    for n in range(DCR_CAP):
        await (a if n % 2 else b).register_client(_client())
    with pytest.raises(RegistrationCapacityError):
        await a.register_client(_client())
    with pytest.raises(RegistrationCapacityError):
        await b.register_client(_client())


async def test_dedupe_hit_is_never_refused_at_the_cap(odb, monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_ENV, "1")
    monkeypatch.setenv(capacity_limits.DCR_DEDUPE_ENV, "true")
    p = PersistentOAuthProvider(db=odb)
    first = _client()
    await p.register_client(first)
    again = _client()
    await p.register_client(again)  # identical: reused, no row, no refusal
    assert again.client_id == first.client_id
    with pytest.raises(RegistrationCapacityError):
        await p.register_client(_client(name="Different Synthetic Connector"))


@pytest.mark.parametrize("raw", ["", "0", "-5", "many"])
def test_unset_or_bad_cap_is_off(monkeypatch, raw):
    monkeypatch.setenv(capacity_limits.DCR_ENV, raw)
    monkeypatch.setenv(capacity_limits.SIGNUP_ENV, raw)
    assert capacity_limits.dcr_daily_max() is None
    assert capacity_limits.signup_limit(reserved=False) is None


def _register_app(provider) -> Starlette:
    handler = RegistrationHandler(
        provider=provider, options=ClientRegistrationOptions(enabled=True)
    )
    return Starlette(
        routes=[Route("/register", handler.handle, methods=["POST"])],
        middleware=[Middleware(RegisterJSONGuardMiddleware)],
    )


def test_register_route_answers_429_registration_capacity():
    provider = MagicMock()

    async def refuse(_info):
        raise RegistrationCapacityError()

    provider.register_client = refuse
    client = TestClient(_register_app(provider), raise_server_exceptions=False)
    resp = client.post(
        "/register",
        json={
            "redirect_uris": [CLAUDE_CALLBACK],
            "client_name": "Synthetic Connector",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
    )
    assert resp.status_code == 429
    assert resp.json()["error"] == "registration_capacity"
    assert resp.headers["retry-after"]


def test_register_guard_passes_other_400s_unchanged():
    provider = MagicMock()

    async def refuse(_info):
        from mcp.server.auth.provider import RegistrationError

        raise RegistrationError("invalid_redirect_uri", "redirect_uri is not allowed")

    provider.register_client = refuse
    client = TestClient(_register_app(provider), raise_server_exceptions=False)
    resp = client.post(
        "/register",
        json={
            "redirect_uris": [CLAUDE_CALLBACK],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


# ── sign-up budget ───────────────────────────────────────────────────────


async def _created(db) -> int:
    return await db.count_patients_created_since(capacity_limits.window_start())


def _set_signup(monkeypatch, base: int) -> None:
    monkeypatch.setenv(capacity_limits.SIGNUP_ENV, str(base + SIGNUP_CAP))
    monkeypatch.setenv(capacity_limits.RESERVE_ENV, str(RESERVE))


def test_reserve_is_only_for_reserved_callers(monkeypatch):
    monkeypatch.setenv(capacity_limits.SIGNUP_ENV, str(SIGNUP_CAP))
    monkeypatch.setenv(capacity_limits.RESERVE_ENV, str(RESERVE))
    assert capacity_limits.signup_limit(reserved=False) == SIGNUP_CAP - RESERVE
    assert capacity_limits.signup_limit(reserved=True) == SIGNUP_CAP
    monkeypatch.setenv(capacity_limits.RESERVE_ENV, "999")
    assert capacity_limits.signup_limit(reserved=False) == 0


async def test_insert_patient_refuses_over_the_limit(odb, monkeypatch):
    base = await _created(odb)
    limit = base + 1
    await odb.insert_patient(
        Patient(patient_id="synth-cap-a", display_name="Synthetic A"), signup_limit=limit
    )
    with pytest.raises(capacity_limits.SignupCapacityError):
        await odb.insert_patient(
            Patient(patient_id="synth-cap-b", display_name="Synthetic B"), signup_limit=limit
        )
    assert await odb.get_patient_by_slug("synth-cap-b") is None
    assert capacity_limits.status()["signup"]["refused"] == 1


@pytest.fixture
def api(monkeypatch):
    async def _no_notify(**_kwargs):
        return None

    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.setattr("oncofiles.config.ONBOARDING_MODE", "open")
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-cap")
    monkeypatch.setattr(server, "_notify_admin_onboarding_event", _no_notify)
    monkeypatch.setattr(server, "_check_dashboard_auth", lambda req: None)
    monkeypatch.setattr(
        server, "_check_bearer", lambda req: server.JSONResponse({}, status_code=401)
    )
    monkeypatch.setattr(server, "_check_rate_limit", lambda label, **_kw: None)
    monkeypatch.setattr(server, "MAX_PATIENTS_PER_ACCOUNT", 100)
    monkeypatch.setattr(server, "MAX_PATIENTS_PER_ACCOUNT_DAY", 100)


async def _create(db, monkeypatch, slug: str, email: str) -> tuple[int, dict]:
    monkeypatch.setattr(server, "_get_dashboard_email", lambda req: email)
    request = MagicMock()
    request.headers = {}
    request.cookies = {}
    body = {
        "patient_id": slug,
        "display_name": "Synthetic Person",
        "consent": True,
        "consent_version": CONSENT_VERSION,
    }

    async def _json():
        return body

    request.json = _json
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    resp = await server.api_create_patient(request)
    return resp.status_code, json.loads(resp.body)


@pytest.mark.usefixtures("api")
async def test_dashboard_refusal_is_429_with_try_later_text(db, monkeypatch):
    base = await _created(db)
    _set_signup(monkeypatch, base)
    monkeypatch.setattr("oncofiles.config.ONBOARDING_INVITE_EMAILS", frozenset({INVITEE}))
    public = SIGNUP_CAP - RESERVE
    for n in range(public):
        status, _ = await _create(db, monkeypatch, f"synth-cap-p{n}", CARER)
        assert status == 201
    status, body = await _create(db, monkeypatch, "synth-cap-px", CARER)
    assert status == 429
    assert body["error"] == "signup_capacity"
    assert body["message_sk"] and body["message_en"]
    assert await db.get_patient_by_slug("synth-cap-px") is None
    # the invitee still gets the reserved slice, then that is spent too
    for n in range(RESERVE):
        status, _ = await _create(db, monkeypatch, f"synth-cap-i{n}", INVITEE)
        assert status == 201
    status, body = await _create(db, monkeypatch, "synth-cap-ix", INVITEE)
    assert status == 429 and body["error"] == "signup_capacity"
    assert capacity_limits.status()["signup"]["alerting"] is True


async def test_welcome_trial_respects_the_budget(db, monkeypatch):
    base = await _created(db)
    monkeypatch.setenv(capacity_limits.SIGNUP_ENV, str(base))
    with pytest.raises(capacity_limits.SignupCapacityError):
        await inbound_welcome._create_trial(db, "trial-cap@example.test", "f" * 64)


def test_welcome_admit_lists_a_signup_capacity_refusal():
    src = inspect.getsource(inbound_welcome.admit)
    assert "except SignupCapacityError" in src and "_listed(sender, SIGNUP_CAPACITY" in src


def test_every_insert_patient_caller_passes_the_limit():
    import pathlib
    import re

    root = pathlib.Path(server.__file__).parent
    callers = []
    for path in root.rglob("*.py"):
        text = path.read_text()
        for m in re.finditer(r"\.insert_patient\(", text):
            callers.append(path.name)
            assert "signup_limit=" in text[m.start() : m.start() + 900], path.name
    assert sorted(callers) == ["inbound_welcome.py", "server.py"]


def test_signup_capacity_is_an_mcp_reason():
    assert mcp_errors.REASONS["signup_capacity"] is mcp_errors.ErrorCode.QUOTA_EXCEEDED


async def test_readiness_status_holds_counts_only(monkeypatch):
    monkeypatch.setenv(capacity_limits.DCR_ENV, str(DCR_CAP))
    st = capacity_limits.status()
    assert set(st) == {"alert_ratio", "dcr", "signup"}
    flat = json.dumps(st)
    assert "@" not in flat


def test_readiness_wires_capacity_for_operators_only():
    src = inspect.getsource(server.readiness)
    public_end = src.index("_readiness_caller_is_operator(request)")
    assert src.index('result["capacity"] = capacity_limits.status()') > public_end
    assert "capacity" not in inspect.getsource(server.health)


# ── dry run: token-less DCR clients ─────────────────────────────────────


DRY_NOW = datetime(2029, 7, 14, 9, 30, tzinfo=UTC)
OLD_AT = (DRY_NOW - timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%SZ")
NEW_AT = (DRY_NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _snapshot(tmp_path):
    path = tmp_path / "copy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE mcp_oauth_clients (client_id TEXT PRIMARY KEY,
            client_info_json TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE mcp_oauth_tokens (token TEXT PRIMARY KEY, token_type TEXT,
            client_id TEXT, expires_at INTEGER);
        """
    )
    conn.executemany(
        "INSERT INTO mcp_oauth_clients VALUES (?, '{}', ?)",
        [("c-old-none", OLD_AT), ("c-old-tok", OLD_AT), ("c-new-none", NEW_AT)],
    )
    conn.execute("INSERT INTO mcp_oauth_tokens VALUES ('d1', 'access', 'c-old-tok', NULL)")
    conn.commit()
    conn.close()
    return path


def test_dry_run_counts_tokenless_clients(tmp_path):
    out = job_dryrun.run("oauth_client_gc", _snapshot(tmp_path), now=DRY_NOW)
    assert out["would_count_tokenless"] == 1
    assert out["clients_total"] == 3
    assert out["clients_with_tokens"] == 1
    assert out["registered_last_24h"] == 1
    assert out["gc_implemented"] is False
    assert "c-old" not in json.dumps(out)


def test_client_sql_module_is_import_free():
    import ast

    from oncofiles import oauth_client_sql

    tree = ast.parse(inspect.getsource(oauth_client_sql))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("oncofiles")
        if isinstance(node, ast.Import):
            assert all(not a.name.startswith("oncofiles") for a in node.names)
