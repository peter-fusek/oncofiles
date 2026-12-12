"""Withings connector, personal use only (#1306).

A fake Withings API runs on 127.0.0.1 (tests cannot reach the network).
Synthetic data only: invented patients (example.test addresses), invented
tokens, invented measurements and dates (2027+).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from oncofiles import device_store, server, withings
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

OWNER = "owner-wi@example.test"
STRANGER = "stranger-wi@example.test"
ADMIN = "admin-wi@example.test"
A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-0000000013a6"
NOW = datetime.fromisoformat("2027-06-01T12:00:00+00:00")
SECRET = "synthetic-withings-client-secret"
ACCESS = "synthetic-access-token-1"
REFRESH = "synthetic-refresh-token-1"
TID = "synthetic-session-tid-1"
EXPIRED = withings._iso(NOW - timedelta(days=150))


# ── the fake Withings API ────────────────────────────────────────────────


class FakeWithings:
    """Answers by path + action; records every request (form fields)."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict, str]] = []
        self.answers: dict[tuple[str, str], list] = {}
        self.http_status: dict[tuple[str, str], int] = {}

    def answer(self, path: str, action: str, *bodies) -> None:
        self.answers[(path, action)] = list(bodies)

    def handle(self, path: str, form: dict, auth: str) -> tuple[int, dict]:
        action = form.get("action", "")
        self.requests.append((path, form, auth))
        if (path, action) in self.http_status:
            return self.http_status[(path, action)], {}
        queue = self.answers.get((path, action))
        if not queue:
            if action in ("getactivity",):
                return 200, {"status": 0, "body": {"activities": [], "more": False, "offset": 0}}
            if action == "getsummary":
                return 200, {"status": 0, "body": {"series": [], "more": False, "offset": 0}}
            if action == "getmeas":
                return 200, {"status": 0, "body": {"measuregrps": [], "updatetime": 1}}
            return 200, {"status": 2555}
        return 200, queue.pop(0) if len(queue) > 1 else queue[0]

    def count(self, action: str) -> int:
        return sum(1 for _, f, _ in self.requests if f.get("action") == action)


@pytest.fixture
def fake(monkeypatch):
    state = FakeWithings()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("content-length") or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
            code, body = state.handle(
                urlsplit(self.path).path, form, self.headers.get("authorization") or ""
            )
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):  # quiet
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(withings, "API_BASE", f"http://127.0.0.1:{httpd.server_address[1]}")
    yield state
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-wi")
    monkeypatch.setenv("WITHINGS_ENABLED", "true")
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "synthetic-client-id")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", SECRET)
    monkeypatch.setenv("WITHINGS_ALLOWED_PATIENTS", "wi-a")
    monkeypatch.setattr(device_store, "_now", lambda: NOW)
    monkeypatch.setattr(withings, "_now", lambda: NOW)
    withings._reset_for_tests()
    yield
    withings._reset_for_tests()


@pytest.fixture
async def wdb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("wi-a", "Ada Invented", OWNER, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "wi-b", "Bo Invented", OWNER),
    )
    await db.db.commit()
    return db


def _token_body(access=ACCESS, refresh=REFRESH, expires_in=10800, userid=12345):
    return {
        "status": 0,
        "body": {
            "userid": userid,
            "access_token": access,
            "refresh_token": refresh,
            "scope": "user.metrics,user.activity",
            "expires_in": expires_in,
            "token_type": "Bearer",
        },
    }


async def _connect(db, fake, pid=A) -> None:
    fake.answer("/v2/oauth2", "requesttoken", _token_body())
    assert await withings.complete_connect(db, patient_id=pid, code="c0de", email=OWNER) == (
        "connected"
    )


async def _due(db) -> list[dict]:
    return await db.due_withings_connections(now=withings._iso(NOW))


async def _facts(db, pid=A) -> list[dict]:
    async with db.db.execute(
        "SELECT * FROM clinical_records WHERE extracted_by = 'device:withings' "
        "AND patient_id = ? AND deleted_at IS NULL ORDER BY code, occurred_at",
        (pid,),
    ) as c:
        return [dict(r) for r in await c.fetchall()]


# Withings attrib / category / meastype codes (one per line)
MEASURED = 0
MANUAL = 2
REAL_MEASURE = 1
GOAL = 2
TYPES = {
    "weight": 1,
    "fat_ratio": 6,
    "diastolic": 9,
    "systolic": 10,
    "pulse": 11,
    "spo2": 54,
    "body_temp": 71,
}


def _m(value, kind, unit=0):
    return {"value": value, "type": TYPES[kind], "unit": unit}


def _grp(when, *measures, attrib=MEASURED, category=REAL_MEASURE):
    return {"attrib": attrib, "date": when, "category": category, "measures": list(measures)}


T0 = int(datetime(2027, 5, 20, 7, 30, tzinfo=UTC).timestamp())
MEAS = {
    "status": 0,
    "body": {
        "updatetime": T0 + 999,
        "timezone": "Europe/Bratislava",
        "more": False,
        "offset": 0,
        "measuregrps": [
            _grp(T0, _m(72350, "weight", -3), _m(215, "fat_ratio", -1)),
            _grp(T0 + 60, _m(121, "systolic"), _m(79, "diastolic"), _m(66, "pulse")),
            _grp(T0 + 120, _m(90000, "weight", -3), attrib=MANUAL),
            _grp(T0 + 180, _m(97, "spo2")),
            _grp(T0 + 240, _m(95, "spo2")),
            _grp(T0 + 300, _m(3680, "body_temp", -2)),
        ],
    },
}  # fmt: skip
ACTIVITY = {
    "status": 0,
    "body": {
        "activities": [
            {"date": "2027-05-20", "steps": 8123, "calories": 410.5},
            {"date": "2027-05-20", "steps": 500, "calories": 20},
            {"date": "2027-05-21", "steps": 6000, "calories": 300},
        ],
        "more": False,
        "offset": 0,
    },
}
SLEEP = {
    "status": 0,
    "body": {
        "series": [
            {
                "date": "2027-05-21",
                "startdate": T0 + 80000,
                "enddate": T0 + 110000,
                "data": {"total_sleep_time": 25200},
            },
            {
                "date": "2027-05-21",
                "startdate": T0 + 120000,
                "enddate": T0 + 122000,
                "data": {"total_sleep_time": 1800},
            },
        ],
        "more": False,
        "offset": 0,
    },
}


# ── configuration and the allowlist ──────────────────────────────────────


def test_off_unless_every_setting_is_there(monkeypatch):
    assert withings.enabled()
    for name in ("WITHINGS_CLIENT_ID", "WITHINGS_CLIENT_SECRET", "HOLDING_STORE_SECRET"):
        with monkeypatch.context() as m:
            m.delenv(name)
            assert not withings.enabled() and name in withings.missing_settings()
    with monkeypatch.context() as m:
        m.setenv("WITHINGS_ENABLED", "TRUE")
        assert not withings.enabled()


async def test_allowlist_by_slug(wdb, monkeypatch):
    assert await withings.patient_allowed(wdb, A)
    assert not await withings.patient_allowed(wdb, B)
    monkeypatch.setenv("WITHINGS_ALLOWED_PATIENTS", "")
    assert not await withings.patient_allowed(wdb, A)
    monkeypatch.setenv("WITHINGS_ALLOWED_PATIENTS", " WI-A , wi-b ")
    assert await withings.patient_allowed(wdb, B)
    monkeypatch.setenv("WITHINGS_ENABLED", "false")
    assert not await withings.patient_allowed(wdb, A)


# ── OAuth state ──────────────────────────────────────────────────────────


def test_state_is_signed_single_use_and_expires():
    state = withings.make_state(A, TID, now=1_900_000_000)
    payload = withings.verify_state(state, now=1_900_000_100)
    assert payload["pid"] == A and payload["tid"] == TID
    assert withings.verify_state(state, now=1_900_000_101) is None  # replay
    old = withings.make_state(A, TID, now=1_900_000_000)
    assert withings.verify_state(old, now=1_900_000_000 + withings.STATE_TTL_S + 1) is None
    body, sig = withings.make_state(A, TID, now=1_900_000_000).split(".")
    assert withings.verify_state(body + "." + sig[:-2] + "AA", now=1_900_000_001) is None
    assert withings.verify_state(None) is None and withings.verify_state("x" * 600) is None


def test_authorize_url_names_the_app_scopes_and_callback():
    url = withings.authorize_url("st.ate")
    q = parse_qs(urlsplit(url).query)
    assert url.startswith("https://account.withings.com/oauth2_user/authorize2?")
    assert q["client_id"] == ["synthetic-client-id"] and q["state"] == ["st.ate"]
    assert q["scope"] == ["user.metrics,user.activity"]
    assert q["redirect_uri"] == ["https://oncofiles.com/oauth/withings/callback"]
    assert SECRET not in url


# ── connect, tokens, refresh ─────────────────────────────────────────────


async def test_connect_stores_sealed_tokens(wdb, fake):
    await _connect(wdb, fake)
    path, form, _ = fake.requests[0]
    assert path == "/v2/oauth2" and form["grant_type"] == "authorization_code"
    assert form["code"] == "c0de" and form["client_secret"] == SECRET
    row = await wdb.get_withings_connection(patient_id=A)
    assert row["status"] == "connected" and row["next_pull_at"] == withings._iso(NOW)
    blob = bytes(row["tokens_enc"])
    assert ACCESS.encode() not in blob and REFRESH.encode() not in blob
    tokens = withings.open_tokens(blob, A, row["row_uuid"])
    assert tokens["access_token"] == ACCESS and tokens["userid"] == "12345"
    # bound to the patient and the row: another patient's AAD never opens it
    assert withings.open_tokens(blob, B, row["row_uuid"]) is None


async def test_failed_exchange_stores_nothing(wdb, fake):
    fake.answer("/v2/oauth2", "requesttoken", {"status": 503})
    assert await withings.complete_connect(wdb, patient_id=A, code="c", email=OWNER) == "api_error"
    assert await wdb.get_withings_connection(patient_id=A) is None


async def test_expired_access_token_is_refreshed_and_stored_first(wdb, fake):
    await _connect(wdb, fake)
    row = (await _due(wdb))[0]
    tokens = withings.open_tokens(row["tokens_enc"], A, row["row_uuid"])
    tokens["expires_at"] = withings._iso(NOW - timedelta(minutes=1))
    await wdb.update_withings_tokens(
        patient_id=A, row_uuid=row["row_uuid"],
        tokens_enc=withings.seal_tokens(tokens, A, row["row_uuid"]),
        access_expires_at=tokens["expires_at"],
    )  # fmt: skip
    fake.answer(
        "/v2/oauth2", "requesttoken", _token_body("synthetic-access-b", "synthetic-refresh-b")
    )
    counts = Counter()
    assert await withings.pull_connection(wdb, (await _due(wdb))[0], counts) == "ok"
    refresh = [f for p, f, _ in fake.requests if f.get("grant_type") == "refresh_token"]
    assert refresh and refresh[0]["refresh_token"] == REFRESH
    stored = await wdb.get_withings_connection(patient_id=A)
    fresh = withings.open_tokens(stored["tokens_enc"], A, stored["row_uuid"])
    assert fresh["refresh_token"] == "synthetic-refresh-b" and fresh["userid"] == "12345"
    data_calls = [a for p, f, a in fake.requests if f.get("action") != "requesttoken"]
    assert data_calls and all(a == "Bearer synthetic-access-b" for a in data_calls)


async def test_rejected_refresh_needs_reauth(wdb, fake):
    await _connect(wdb, fake)
    row = (await _due(wdb))[0]
    await wdb.db.execute(
        "UPDATE withings_connections SET access_expires_at = ? WHERE patient_id = ?",
        (EXPIRED, A),
    )
    tokens = withings.open_tokens(row["tokens_enc"], A, row["row_uuid"])
    tokens["expires_at"] = EXPIRED
    await wdb.update_withings_tokens(
        patient_id=A, row_uuid=row["row_uuid"],
        tokens_enc=withings.seal_tokens(tokens, A, row["row_uuid"]),
        access_expires_at=tokens["expires_at"],
    )  # fmt: skip
    fake.answer("/v2/oauth2", "requesttoken", {"status": 401})
    assert await withings.pull_connection(wdb, (await _due(wdb))[0], Counter()) == "needs_reauth"
    stored = await wdb.get_withings_connection(patient_id=A)
    assert stored["status"] == "needs_reauth" and stored["next_pull_at"] is None
    assert await _due(wdb) == []


# ── pull mapping ─────────────────────────────────────────────────────────


def test_measures_map_points_and_spo2_per_day():
    items, skipped = withings.map_measures(MEAS["body"]["measuregrps"], "Europe/Bratislava")
    by = Counter(i["metric"] for i in items)
    assert by == Counter(["WEIGHT", "BP_SYS", "BP_DIA", "TEMP", "SPO2"])
    weight = next(i for i in items if i["metric"] == "WEIGHT")
    assert weight["value"] == pytest.approx(72.35) and weight["at"].endswith("+00:00")
    sat = next(i for i in items if i["metric"] == "SPO2")
    assert sat["day"] == "2027-05-20" and sat["value"] == 96
    assert sat["stats"] == {"min": 95.0, "max": 97.0, "mean": 96.0, "n": 2}
    temp = next(i for i in items if i["metric"] == "TEMP")
    assert temp["value"] == pytest.approx(36.8)
    # fat ratio + pulse unsupported; the manual weight skipped
    assert skipped["unsupported"] == 2 and skipped["manual_entry"] == 1


def test_goals_and_malformed_groups_are_skipped():
    groups = [
        _grp(T0, _m(70, "weight"), category=GOAL),
        _grp("x"),
        "nope",
        _grp(T0, {"value": True, "type": TYPES["weight"], "unit": 0}),
    ]
    items, skipped = withings.map_measures(groups, None)
    assert items == [] and skipped["not_a_measure"] == 1 and skipped["malformed"] == 3


def test_activity_takes_the_largest_row_and_sleep_sums_naps():
    items, _ = withings.map_activity(ACTIVITY["body"]["activities"])
    steps = {i["day"]: i["value"] for i in items if i["metric"] == "STEPS"}
    assert steps == {"2027-05-20": 8123, "2027-05-21": 6000}
    # the same series in two windows counts once
    sleep, skipped = withings.map_sleep(SLEEP["body"]["series"] * 2)
    assert skipped["duplicate"] == 2
    assert sleep == [
        {"metric": "SLEEP_DURATION", "value": 7.5, "day": "2027-05-21", "stats": {"n": 2}}
    ]


async def test_pull_writes_through_device_store_and_is_idempotent(wdb, fake):
    await _connect(wdb, fake)
    fake.answer("/measure", "getmeas", MEAS)
    fake.answer("/v2/measure", "getactivity", ACTIVITY)
    fake.answer("/v2/sleep", "getsummary", SLEEP)
    counts = await withings.run_pass(wdb)
    assert counts["pulled"] == 1
    facts = await _facts(wdb)
    codes = Counter(f["code"] for f in facts)
    once = ["WEIGHT", "BP_SYS", "BP_DIA", "TEMP", "SPO2", "SLEEP_DURATION"]
    assert codes == Counter(once + ["STEPS", "ACTIVE_ENERGY"] * 2)
    assert all(f["verification"] == "device" and f["source_document_id"] is None for f in facts)
    meas = [f for p, f, _ in fake.requests if f.get("action") == "getmeas"][0]
    assert meas["category"] == "1" and meas["meastypes"] == withings.MEASTYPES
    row = await wdb.get_withings_connection(patient_id=A)
    assert row["meas_lastupdate"] == T0 + 999 and row["synced_through_date"] == "2027-06-01"
    assert row["last_pull_result"] == "ok"
    assert row["next_pull_at"] == withings._iso(NOW + timedelta(hours=6))
    # the next pull asks for changes since updatetime and re-reads two days
    await wdb.db.execute(
        "UPDATE withings_connections SET next_pull_at = ? WHERE patient_id = ?",
        (withings._iso(NOW), A),
    )
    await wdb.db.commit()
    before = len(fake.requests)
    await withings.run_pass(wdb)
    second = fake.requests[before:]
    meas2 = next(f for p, f, _ in second if f.get("action") == "getmeas")
    act2 = next(f for p, f, _ in second if f.get("action") == "getactivity")
    assert meas2["lastupdate"] == str(T0 + 999) and act2["startdateymd"] == "2027-05-30"
    assert await _facts(wdb) == facts  # nothing new, nothing versioned
    last = json.loads((await wdb.get_withings_connection(patient_id=A))["last_pull_json"])
    assert last["inserted"] == 0 and last["unchanged"] == last["items"]


async def test_first_pull_walks_windows_and_pages(wdb, fake, monkeypatch):
    monkeypatch.setenv("WITHINGS_INITIAL_DAYS", "45")
    await _connect(wdb, fake)
    first_page = {"status": 0, "body": {"activities": [{"date": "2027-05-01", "steps": 10}],
                                    "more": True, "offset": 7}}  # fmt: skip
    next_page = {"status": 0, "body": {"activities": [{"date": "2027-05-02", "steps": 20}],
                                    "more": False, "offset": 0}}  # fmt: skip
    fake.answer("/v2/measure", "getactivity", first_page, next_page)
    await withings.run_pass(wdb)
    acts = [f for p, f, _ in fake.requests if f.get("action") == "getactivity"]
    assert acts[0]["startdateymd"] == "2027-04-17" and acts[0]["enddateymd"] == "2027-05-16"
    assert acts[1]["offset"] == "7"
    assert acts[-1]["enddateymd"] == "2027-06-01"
    assert fake.count("getsummary") == 2  # two windows


# ── failures, back-off, rate limit ───────────────────────────────────────


@pytest.mark.parametrize(
    "setup",
    [
        lambda f: f.answer("/measure", "getmeas", {"status": 601}),
        lambda f: f.http_status.__setitem__(("/measure", "getmeas"), 429),
    ],
)
async def test_rate_limit_backs_off_and_writes_nothing(wdb, fake, setup):
    await _connect(wdb, fake)
    setup(fake)
    counts = await withings.run_pass(wdb)
    assert counts["rate_limited"] == 1
    row = await wdb.get_withings_connection(patient_id=A)
    assert row["status"] == "connected" and row["last_pull_result"] == "rate_limited"
    assert row["consecutive_failures"] == 1 and row["meas_lastupdate"] is None
    assert row["next_pull_at"] == withings._iso(NOW + timedelta(seconds=withings.BACKOFF_BASE_S))
    assert await _due(wdb) == [] and await _facts(wdb) == []


def test_backoff_doubles_up_to_a_day():
    assert withings._backoff_s(1) == withings.BACKOFF_BASE_S
    assert withings._backoff_s(2) == 2 * withings.BACKOFF_BASE_S
    assert withings._backoff_s(30) == withings.BACKOFF_MAX_S


async def test_api_rejecting_the_token_needs_reauth(wdb, fake):
    await _connect(wdb, fake)
    fake.answer("/measure", "getmeas", {"status": 401})
    await withings.run_pass(wdb)
    assert (await wdb.get_withings_connection(patient_id=A))["status"] == "needs_reauth"


async def test_pass_skips_unlisted_and_disabled(wdb, fake, monkeypatch):
    await _connect(wdb, fake)
    fake.requests.clear()
    monkeypatch.setenv("WITHINGS_ALLOWED_PATIENTS", "someone-else")
    counts = await withings.run_pass(wdb)
    assert counts["not_allowed"] == 1 and fake.requests == []
    monkeypatch.setenv("WITHINGS_ENABLED", "false")
    assert (await withings.run_pass(wdb))["disabled"] == 1 and fake.requests == []


async def test_disconnect_forgets_the_grant_and_keeps_data(wdb, fake):
    await _connect(wdb, fake)
    fake.answer("/measure", "getmeas", MEAS)
    await withings.run_pass(wdb)
    kept = await _facts(wdb)
    assert kept
    res = await withings.disconnect(wdb, patient_id=A, email=OWNER)
    assert res["ok"] and res["changed"]
    row = await wdb.get_withings_connection(patient_id=A)
    assert row["status"] == "disconnected" and row["tokens_enc"] is None
    assert await _due(wdb) == [] and await _facts(wdb) == kept
    assert not (await withings.disconnect(wdb, patient_id=A, email=OWNER))["changed"]


async def test_no_secret_or_value_in_logs(wdb, fake, caplog):
    caplog.set_level(logging.DEBUG, logger="oncofiles")
    await _connect(wdb, fake)
    fake.answer("/measure", "getmeas", MEAS)
    await withings.run_pass(wdb)
    fake.answer("/measure", "getmeas", {"status": 601})
    await wdb.db.execute("UPDATE withings_connections SET next_pull_at = ?", (withings._iso(NOW),))
    await wdb.db.commit()
    await withings.run_pass(wdb)
    text = caplog.text
    for secret in (ACCESS, REFRESH, SECRET, "c0de", "72.35", "12345", A):
        assert secret not in text


# ── routes ───────────────────────────────────────────────────────────────


def _request(db, path, *, method="GET", query=b"", body=None, headers=None):
    app = MagicMock()
    app.state.fastmcp_server._lifespan_result = {"db": db}
    raw = json.dumps(body).encode() if body is not None else b""
    h = {"content-type": "application/json", "content-length": str(len(raw)), **(headers or {})}
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query,
        "headers": [(k.encode(), str(v).encode()) for k, v in h.items()],
        "app": app,
    }
    sent = [False]

    async def receive():
        if sent[0]:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent[0] = True
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request(scope, receive)


async def _as(email, route, request, *, admin=False, tid=TID):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
        patch.object(server, "_dashboard_session_token", return_value="session:x"),
        patch.object(server, "_parse_session_token", return_value=(email, 0, tid, "s", "|")),
    ):
        return await route(request)


async def _status(db, email, slug="wi-a"):
    req = _request(db, "/api/withings", query=f"patient_id={slug}".encode())
    return await _as(email, server.api_withings, req)


async def test_routes_are_404_when_off(wdb, monkeypatch):
    monkeypatch.setenv("WITHINGS_ENABLED", "false")
    for route, path, method in (
        (server.api_withings, "/api/withings", "GET"),
        (server.api_withings_connect, "/api/withings/connect", "POST"),
        (server.api_withings_disconnect, "/api/withings/disconnect", "POST"),
        (server.withings_oauth_callback, "/oauth/withings/callback", "GET"),
    ):
        with pytest.raises(HTTPException) as exc:
            await route(_request(wdb, path, method=method, body={"patient_id": "wi-a"}))
        assert exc.value.status_code == 404


async def test_unlisted_patient_gets_the_unknown_path_404(wdb):
    with pytest.raises(HTTPException) as exc:
        await _status(wdb, OWNER, "wi-b")
    assert exc.value.status_code == 404
    for route, path in (
        (server.api_withings_connect, "/api/withings/connect"),
        (server.api_withings_disconnect, "/api/withings/disconnect"),
    ):
        with pytest.raises(HTTPException) as exc:
            await _as(OWNER, route, _request(wdb, path, method="POST", body={"patient_id": "wi-b"}))
        assert exc.value.status_code == 404


async def test_status_route_owner_only_and_no_token(wdb, fake):
    await _connect(wdb, fake)
    ok = await _status(wdb, OWNER)
    data = json.loads(ok.body)
    assert ok.status_code == 200 and data["status"] == "connected"
    assert ok.headers["cache-control"] == "no-store"
    assert ACCESS not in ok.body.decode() and "tokens" not in ok.body.decode()
    foreign = await _status(wdb, STRANGER)
    assert foreign.status_code == 404
    admin = await _as(
        ADMIN,
        server.api_withings,
        _request(wdb, "/api/withings", query=b"patient_id=wi-a"),
        admin=True,
    )
    assert admin.status_code == 403


async def test_connect_route_returns_a_session_bound_url(wdb):
    resp = await _as(
        OWNER,
        server.api_withings_connect,
        _request(wdb, "/api/withings/connect", method="POST", body={"patient_id": "wi-a"}),
    )
    assert resp.status_code == 200
    url = json.loads(resp.body)["authorize_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    payload = withings.verify_state(state)
    assert payload["pid"] == A and payload["tid"] == TID
    cross = await _as(
        OWNER,
        server.api_withings_connect,
        _request(
            wdb,
            "/api/withings/connect",
            method="POST",
            body={"patient_id": "wi-a"},
            headers={"origin": "https://evil.example.test", "host": "oncofiles.test"},
        ),
    )
    assert cross.status_code == 403


async def _callback(db, state, code="c0de", *, email=OWNER, tid=TID, extra=""):
    q = f"state={state}&code={code}{extra}".encode()
    return await _as(
        email, server.withings_oauth_callback, _request(db, CALLBACK, query=q), tid=tid
    )


CALLBACK = "/oauth/withings/callback"


async def test_callback_connects_once(wdb, fake):
    fake.answer("/v2/oauth2", "requesttoken", _token_body())
    state = withings.make_state(A, TID)
    resp = await _callback(wdb, state)
    assert resp.status_code == 302 and resp.headers["location"] == "/dashboard?withings=connected"
    assert (await wdb.get_withings_connection(patient_id=A))["status"] == "connected"
    with pytest.raises(HTTPException):  # the state is single use
        await _callback(wdb, state)


async def test_callback_refuses_another_session_or_patient(wdb, fake):
    fake.answer("/v2/oauth2", "requesttoken", _token_body())
    with pytest.raises(HTTPException) as exc:
        await _callback(wdb, withings.make_state(A, TID), tid="another-session")
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        await _callback(wdb, "forged.state")
    with pytest.raises(HTTPException):  # an unlisted patient
        await _callback(wdb, withings.make_state(B, TID))
    foreign = await _callback(wdb, withings.make_state(A, TID), email=STRANGER)
    assert foreign.status_code == 404
    assert fake.count("requesttoken") == 0
    assert await wdb.get_withings_connection(patient_id=A) is None


async def test_callback_denied_and_failed(wdb, fake):
    resp = await _callback(wdb, withings.make_state(A, TID), code="", extra="&error=access_denied")
    assert resp.headers["location"] == "/dashboard?withings=denied"
    fake.answer("/v2/oauth2", "requesttoken", {"status": 503})
    resp = await _callback(wdb, withings.make_state(A, TID))
    assert resp.headers["location"] == "/dashboard?withings=failed"
    assert await wdb.get_withings_connection(patient_id=A) is None


async def test_disconnect_route(wdb, fake):
    await _connect(wdb, fake)
    resp = await _as(
        OWNER,
        server.api_withings_disconnect,
        _request(wdb, "/api/withings/disconnect", method="POST", body={"patient_id": "wi-a"}),
    )
    assert resp.status_code == 200
    assert (await wdb.get_withings_connection(patient_id=A))["status"] == "disconnected"


async def test_patients_list_names_only_listed_own_patients(wdb):
    req = _request(wdb, "/api/patients")
    with (
        patch.object(server, "_check_dashboard_auth", return_value=None),
        patch.object(server, "_get_dashboard_email", return_value=OWNER),
        patch.object(server, "_check_bearer", return_value=JSONResponse({"e": 1}, status_code=401)),
        patch.object(server, "_is_admin_email", return_value=False),
    ):
        data = json.loads((await server.api_list_patients(req)).body)
    assert data["withings_patients"] == [A]


# ── classification and wiring ────────────────────────────────────────────


def test_table_is_classified_and_secrets_never_exported():
    from oncofiles import data_rights, store_map

    rule = data_rights.rule_for("withings_connections")
    assert rule.export
    assert data_rights.is_secret_column("tokens_enc")
    assert data_rights.is_secret_column("connected_by_hash")
    assert "withings_connections" in store_map.TABLES


def test_loop_is_registered_as_a_background_job():
    from oncofiles import scheduled_jobs

    assert withings.JOB_ID in scheduled_jobs.CATALOGUE
    assert withings.JOB_ID in scheduled_jobs.BACKGROUND_LOOP_JOBS
    assert scheduled_jobs.background_loop_state(withings.JOB_ID)["schedule"] == "every 15 min"


def test_keys_derive_from_the_holding_secret_not_the_bearer(monkeypatch):
    from oncofiles import secrets_keys

    token_key, state_key = secrets_keys.withings_token_key(), secrets_keys.withings_state_key()
    assert token_key != state_key and len(token_key) == 32
    monkeypatch.setenv("HOLDING_STORE_SECRET", "another-synthetic-secret")
    assert secrets_keys.withings_token_key() != token_key
    names = {k.name for k in secrets_keys.BEARER_DERIVED_KEYS}
    assert not any("withings" in n for n in names)


def test_terms_note_points_to_the_issue():
    import inspect

    src = inspect.getsource(withings)
    assert "#1306" in src and "§11.2" in src


async def test_loop_iteration_runs_under_the_semaphore(wdb, fake):
    await _connect(wdb, fake)
    sem = asyncio.Semaphore(1)
    counts = await withings.withings_pull_iteration(wdb, sem)
    assert counts["pulled"] == 1 and not sem.locked()
