"""Apple Health import (#1305): phone push webhook + export.zip / export.xml.

Synthetic data only: invented patients (example.test addresses), invented
measurements and dates (2027+), an invented export.xml built in the test.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import struct
import threading
import tracemalloc
import zipfile
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from oncofiles import apple_health, device_store, ratelimit, server
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

OWNER = "owner-ah@example.test"
STRANGER = "stranger-ah@example.test"
ADMIN = "admin-ah@example.test"
A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-0000000013a5"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-ah")
    # synthetic dates are in 2027: fix the device writer's clock after them
    now = datetime.fromisoformat("2027-06-01T12:00:00+00:00")
    monkeypatch.setattr(device_store, "_now", lambda: now)
    monkeypatch.setattr(apple_health, "_now", lambda: now)


@pytest.fixture
async def adb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("ah-a", "Alma Invented", OWNER, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "ah-b", "Bela Invented", STRANGER),
    )
    await db.db.commit()
    return db


async def _token(db, pid=A, email=OWNER) -> str:
    res = await apple_health.create_token(db, patient_id=pid, email=email)
    assert res["ok"], res
    return res["token"]


async def _facts(db, pid=None) -> list[dict]:
    sql = "SELECT * FROM clinical_records WHERE extracted_by = 'device:apple_health'"
    params: tuple = ()
    if pid:
        sql += " AND patient_id = ?"
        params = (pid,)
    async with db.db.execute(
        sql + " AND deleted_at IS NULL ORDER BY code, occurred_at", params
    ) as c:
        return [dict(r) for r in await c.fetchall()]


class _Body:
    """A real Starlette Request whose receive() records whether it was read."""

    def __init__(self, body: bytes, chunk: int = 0):
        self.body = body
        self.chunk = chunk or max(1, len(body))
        self.read = False

    def request(self, db, path, headers=None, method="POST", query=b""):
        app = MagicMock()
        app.state.fastmcp_server._lifespan_result = {"db": db}
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query,
            "headers": [(k.lower().encode(), str(v).encode()) for k, v in (headers or {}).items()],
            "app": app,
        }
        parts = [self.body[i : i + self.chunk] for i in range(0, len(self.body), self.chunk)] or [
            b""
        ]

        async def receive():
            self.read = True
            if parts:
                part = parts.pop(0)
                return {"type": "http.request", "body": part, "more_body": bool(parts)}
            return {"type": "http.request", "body": b"", "more_body": False}

        return Request(scope, receive)


def _push(token: str | None, payload, *, raw: bytes | None = None, headers=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    h = {"content-type": "application/json", "content-length": str(len(body))}
    if token is not None:
        h["authorization"] = f"Bearer {token}"
    h.update(headers or {})
    return _Body(body), h


async def _send(db, token, payload, **kw):
    body, headers = _push(token, payload, **kw)
    resp = await server.ingest_apple_health(body.request(db, "/ingest/apple-health", headers))
    return resp, body


def _hae(metrics: list[dict]) -> dict:
    return {"data": {"metrics": metrics, "workouts": []}}


STEPS = {
    "name": "step_count",
    "units": "count",
    "data": [
        {"qty": 3000, "date": "2027-03-04 09:00:00 +0100", "source": "Synthetic Phone"},
        {"qty": 4500, "date": "2027-03-04 18:00:00 +0100", "source": "Synthetic Phone"},
        {"qty": 1200, "date": "2027-03-05 08:00:00 +0100", "source": "Synthetic Phone"},
    ],
}
ENERGY_KJ = {
    "name": "active_energy",
    "units": "kJ",
    "data": [{"qty": 1000, "date": "2027-03-04 12:00:00 +0100"}],
}
BP = {
    "name": "blood_pressure",
    "units": "mmHg",
    "data": [{"systolic": 128, "diastolic": 82, "date": "2027-03-04 07:30:00 +0100"}],
}
SLEEP = {
    "name": "sleep_analysis",
    "units": "hr",
    "data": [
        {
            "date": "2027-03-04 00:00:00 +0100",
            "totalSleep": 7.25,
            "asleep": 0,
            "core": 4,
            "deep": 1.5,
            "rem": 1.75,
            "sleepStart": "2027-03-03 23:10:00 +0100",
            "sleepEnd": "2027-03-04 06:40:00 +0100",
            "inBed": 7.6,
            "source": "Synthetic Watch",
        }
    ],
}


# ── token ────────────────────────────────────────────────────────────────


async def test_token_is_shown_once_and_stored_only_as_keyed_hash(adb):
    res = await apple_health.create_token(adb, patient_id=A, email=OWNER)
    token = res["token"]
    assert token.startswith("ah_") and len(token) == 46
    async with adb.db.execute("SELECT * FROM device_ingest_tokens") as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    assert len(rows) == 1
    assert token not in json.dumps(rows, default=str)
    assert rows[0]["token_hash"] == apple_health.token_hash(token)
    assert OWNER not in json.dumps(rows, default=str)
    state = await apple_health.status(adb, A)
    assert state["enabled"] is True and state["token"]["id"] == res["token_id"]
    assert token not in json.dumps(state) and rows[0]["token_hash"] not in json.dumps(state)


async def test_ingest_token_is_not_the_mcp_patient_token(adb):
    """Its own key purpose: the hash differs from a plain or bearer-keyed one."""
    import hashlib

    token = await _token(adb)
    assert apple_health.token_hash(token) != hashlib.sha256(token.encode()).hexdigest()
    async with adb.db.execute("SELECT COUNT(*) FROM patient_tokens") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_new_token_revokes_the_previous_one(adb):
    old = await _token(adb)
    new = await _token(adb)
    assert await apple_health.lookup(adb, old) is None
    assert (await apple_health.lookup(adb, new))["patient_id"] == A


async def test_token_daily_limit(adb, monkeypatch):
    monkeypatch.setattr(apple_health, "MAX_CREATES_PER_DAY", 2)
    await _token(adb)
    await _token(adb)
    res = await apple_health.create_token(adb, patient_id=A, email=OWNER)
    assert res == {"ok": False, "code": "daily_limit"}


async def test_no_secret_no_token(adb, monkeypatch):
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    res = await apple_health.create_token(adb, patient_id=A, email=OWNER)
    assert res == {"ok": False, "code": "apple_health_unavailable"}
    assert apple_health.token_hash("ah_" + "a" * 43) is None


@pytest.mark.parametrize(
    "bad", ["", "ah_short", "onco_" + "a" * 43, "ah_" + "a" * 44, "ah_" + "!" * 43, None, 5]
)
async def test_malformed_tokens_never_match(adb, bad):
    await _token(adb)
    assert apple_health.token_hash(bad) is None
    assert await apple_health.lookup(adb, bad) is None


async def test_inactive_patient_token_is_dead(adb):
    token = await _token(adb)
    await adb.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (A,))
    await adb.db.commit()
    assert await apple_health.lookup(adb, token) is None


# ── push webhook ─────────────────────────────────────────────────────────


async def test_push_stores_documented_metrics_per_day(adb):
    token = await _token(adb)
    resp, _ = await _send(adb, token, _hae([STEPS, ENERGY_KJ, BP, SLEEP]))
    assert resp.status_code == 200
    out = json.loads(resp.body)
    assert out["ok"] and out["inserted"] == 6 and out["read"]["metrics"] == 4
    rows = await _facts(adb, A)
    by = {(r["code"], r["occurred_at"]): r for r in rows}
    assert by[("STEPS", "2027-03-04")]["value_canonical"] == 7500  # summed per local day
    assert by[("STEPS", "2027-03-05")]["value_canonical"] == 1200
    assert round(by[("ACTIVE_ENERGY", "2027-03-04")]["value_canonical"], 1) == 239.0  # kJ → kcal
    assert by[("BP_SYS", "2027-03-04T06:30:00Z")]["value_canonical"] == 128
    assert by[("BP_DIA", "2027-03-04T06:30:00Z")]["value_canonical"] == 82
    assert by[("SLEEP_DURATION", "2027-03-04")]["value_canonical"] == 7.25
    assert all(r["verification"] == "device" and r["source_document_id"] is None for r in rows)
    # never a document, never Drive
    async with adb.db.execute("SELECT COUNT(*) FROM documents") as cur:
        assert (await cur.fetchone())[0] == 0
    state = await apple_health.status(adb, A)
    assert state["token"]["last_used_at"] and state["last_import"]["via"] == "push"


async def test_push_redelivery_is_idempotent(adb):
    token = await _token(adb)
    await _send(adb, token, _hae([STEPS, BP]))
    resp, _ = await _send(adb, token, _hae([STEPS, BP]))
    out = json.loads(resp.body)
    assert not out["inserted"] and not out["versioned"]
    assert out["unchanged"] == len(STEPS["data"]) + 1
    stored = await _facts(adb, A)
    assert len(stored) == out["unchanged"]


async def test_unknown_metrics_are_counted_not_an_error(adb):
    token = await _token(adb)
    other = [
        {
            "name": "heart_rate",
            "units": "count/min",
            "data": [{"Min": 60, "Avg": 70, "Max": 90, "date": "2027-03-04 10:00:00 +0100"}],
        },
        {
            "name": "weight_body_mass",
            "units": "kg",
            "data": [{"qty": 70, "date": "2027-03-04 07:00:00 +0100"}],
        },
        {"name": "something_new", "data": []},
        "not an object",
    ]
    resp, _ = await _send(adb, token, _hae([STEPS, *other]))
    out = json.loads(resp.body)
    assert resp.status_code == 200
    assert out["read"]["unsupported_metrics"] == 3 and out["read"]["bad_metrics"] == 1
    assert {r["code"] for r in await _facts(adb, A)} == {"STEPS"}


async def test_unselected_metrics_are_not_stored(adb):
    token = await _token(adb)
    res = await apple_health.update_settings(
        adb, patient_id=A, email=OWNER, enabled=True, metrics=["steps"]
    )
    assert res["ok"]
    resp, _ = await _send(adb, token, _hae([STEPS, BP, SLEEP]))
    out = json.loads(resp.body)
    assert out["read"]["not_selected"] == 2
    assert {r["code"] for r in await _facts(adb, A)} == {"STEPS"}


async def test_unaggregated_sleep_counts_only_asleep_stages(adb):
    token = await _token(adb)
    sleep = {
        "name": "sleep_analysis",
        "units": "hr",
        "data": [
            {
                "value": "Core",
                "qty": 3.0,
                "start": "2027-03-03 23:00:00 +0100",
                "end": "2027-03-04 02:00:00 +0100",
            },
            {
                "value": "Awake",
                "qty": 0.5,
                "start": "2027-03-04 02:00:00 +0100",
                "end": "2027-03-04 02:30:00 +0100",
            },
            {
                "value": "Deep",
                "qty": 1.0,
                "start": "2027-03-04 02:30:00 +0100",
                "end": "2027-03-04 03:30:00 +0100",
            },
            {
                "value": "In Bed",
                "qty": 8.0,
                "start": "2027-03-03 22:30:00 +0100",
                "end": "2027-03-04 06:30:00 +0100",
            },
        ],
    }
    await _send(adb, token, _hae([sleep]))
    rows = await _facts(adb, A)
    assert [(r["code"], r["value_canonical"]) for r in rows] == [("SLEEP_DURATION", 4.0)]


async def test_bad_points_are_counted(adb):
    token = await _token(adb)
    steps = {
        "name": "step_count",
        "units": "count",
        "data": [
            {"qty": 10, "date": "yesterday"},
            {"qty": "ten", "date": "2027-03-04 09:00:00 +0100"},
            {"qty": -5, "date": "2027-03-04 09:00:00 +0100"},
            7,
            {"qty": 99, "date": "2027-03-04 09:00:00 +0100"},
        ],
    }
    resp, _ = await _send(adb, token, _hae([steps]))
    out = json.loads(resp.body)
    assert out["read"]["bad_points"] == 4 and out["inserted"] == 1


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer ah_" + "Z" * 43},  # well-formed, unknown
        {"authorization": "Bearer short"},
        {"authorization": "Basic " + "a" * 20},
        {"authorization": "Bearer " + "synthetic-static-bearer"},
    ],
)
async def test_unknown_token_is_404_before_reading(adb, headers):
    await _token(adb)
    body = _Body(b"x" * 64)
    h = {"content-length": str(10**12), **headers}  # would be 413 if checked first
    with pytest.raises(HTTPException) as exc:
        await server.ingest_apple_health(body.request(adb, "/ingest/apple-health", h))
    assert exc.value.status_code == 404 and body.read is False


async def test_session_cookie_is_never_an_ingest_credential(adb):
    body = _Body(b"{}")
    h = {"cookie": "__Host-oncofiles_session=synthetic", "content-length": "2"}
    with (
        patch.object(server, "_get_dashboard_email", return_value=OWNER),
        pytest.raises(HTTPException) as exc,
    ):
        await server.ingest_apple_health(body.request(adb, "/ingest/apple-health", h))
    assert exc.value.status_code == 404


async def test_revoked_token_is_404(adb):
    token = await _token(adb)
    await apple_health.disconnect(adb, patient_id=A, email=OWNER)
    with pytest.raises(HTTPException) as exc:
        await _send(adb, token, _hae([STEPS]))
    assert exc.value.status_code == 404


async def test_feature_off_is_404(adb, monkeypatch):
    token = await _token(adb)
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    with pytest.raises(HTTPException) as exc:
        await _send(adb, token, _hae([STEPS]))
    assert exc.value.status_code == 404


async def test_paused_source_refuses_without_storing(adb):
    token = await _token(adb)
    await apple_health.update_settings(
        adb, patient_id=A, email=OWNER, enabled=False, metrics=["steps"]
    )
    resp, body = await _send(adb, token, _hae([STEPS]))
    assert resp.status_code == 409 and body.read is False
    assert await _facts(adb) == []


async def test_isolation_token_writes_only_its_own_patient(adb):
    token_a = await _token(adb, A, OWNER)
    token_b = await _token(adb, B, STRANGER)
    await _send(adb, token_a, _hae([STEPS]))
    assert len(await _facts(adb, A)) == 2 and await _facts(adb, B) == []
    await _send(adb, token_b, _hae([BP]))
    assert {r["code"] for r in await _facts(adb, B)} == {"BP_SYS", "BP_DIA"}
    assert {r["code"] for r in await _facts(adb, A)} == {"STEPS"}


@pytest.mark.parametrize(
    "raw, code",
    [
        (b'{"data": {"metrics": []}, "data": {}}', "duplicate_key"),
        (b'{"data": {"metrics": [{"name": "step_count", "name": "x"}]}}', "duplicate_key"),
        (b'{"data": {"metrics": [{"qty": NaN}]}}', "non_finite_number"),
        (b"not json", "invalid_json"),
        (b"[]", "not_health_auto_export"),
        (b'{"data": {"metrics": {}}}', "metrics_not_a_list"),
        (b"[" * 100000, "invalid_json"),
    ],
)
async def test_malformed_push_is_refused(adb, raw, code):
    token = await _token(adb)
    resp, _ = await _send(adb, token, None, raw=raw)
    assert resp.status_code == 400 and json.loads(resp.body) == {"error": code}
    assert await _facts(adb) == []


async def test_oversized_push_is_refused(adb, monkeypatch):
    token = await _token(adb)
    monkeypatch.setattr(apple_health, "PUSH_MAX_BODY_BYTES", 1000)
    resp, body = await _send(adb, token, None, raw=b" " * 2000)  # declared length over the cap
    assert resp.status_code == 413 and body.read is False
    # no Content-Length: the streamed read stops at the cap
    raw = b"{" + b" " * 3000 + b"}"
    stream = _Body(raw, chunk=256)
    h = {"authorization": f"Bearer {token}"}
    resp = await server.ingest_apple_health(stream.request(adb, "/ingest/apple-health", h))
    assert resp.status_code == 413


async def test_push_points_are_capped(adb, monkeypatch):
    token = await _token(adb)
    monkeypatch.setattr(apple_health, "PUSH_MAX_POINTS", 2)
    resp, _ = await _send(adb, token, _hae([STEPS]))
    assert json.loads(resp.body)["read"]["over_cap"] == 1


async def test_payload_values_never_logged_or_echoed(adb, caplog):
    token = await _token(adb)
    marker = {
        "name": "step_count",
        "units": "count",
        "data": [
            {"qty": 4242, "date": "2027-03-04 09:00:00 +0100", "source": "Synthetic Marker Phone"}
        ],
    }
    with caplog.at_level(logging.DEBUG, logger="oncofiles"):
        resp, _ = await _send(adb, token, _hae([marker]))
    text = caplog.text + resp.body.decode()
    assert "4242" not in text and "Synthetic Marker Phone" not in text and token not in text


# ── export.xml / export.zip parser ───────────────────────────────────────

EXPORT_HEAD = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE HealthData [
<!ELEMENT HealthData (ExportDate,Me,(Record|Correlation|Workout)*)>
<!ATTLIST HealthData locale CDATA #REQUIRED>
<!ELEMENT Record ((MetadataEntry|HeartRateVariabilityMetadataList)*)>
<!ATTLIST Record type CDATA #REQUIRED unit CDATA #IMPLIED value CDATA #IMPLIED
  sourceName CDATA #REQUIRED startDate CDATA #REQUIRED endDate CDATA #REQUIRED>
]>
<HealthData locale="en_SK">
 <ExportDate value="2027-04-01 10:00:00 +0200"/>
 <Me HKCharacteristicTypeIdentifierDateOfBirth=""/>
"""


def _rec(rtype, value, start, end=None, unit="", source="Synthetic Phone"):
    return (
        f' <Record type="{rtype}" sourceName="{source}" unit="{unit}" value="{value}" '
        f'startDate="{start}" endDate="{end or start}"/>\n'
    )


EXPORT_BODY = (
    _rec("HKQuantityTypeIdentifierBodyMass", "154.5", "2027-03-04 07:10:00 +0100", unit="lb")
    + _rec(
        "HKQuantityTypeIdentifierBodyTemperature", "98.6", "2027-03-04 08:00:00 +0100", unit="degF"
    )
    + ' <Correlation type="HKCorrelationTypeIdentifierBloodPressure" sourceName="Synthetic Cuff"'
    ' startDate="2027-03-04 07:30:00 +0100" endDate="2027-03-04 07:30:00 +0100">\n'
    + _rec(
        "HKQuantityTypeIdentifierBloodPressureSystolic",
        "131",
        "2027-03-04 07:30:00 +0100",
        unit="mmHg",
        source="Synthetic Cuff",
    )
    + _rec(
        "HKQuantityTypeIdentifierBloodPressureDiastolic",
        "84",
        "2027-03-04 07:30:00 +0100",
        unit="mmHg",
        source="Synthetic Cuff",
    )
    + " </Correlation>\n"
    + _rec(
        "HKQuantityTypeIdentifierBloodPressureSystolic",
        "131",
        "2027-03-04 07:30:00 +0100",
        unit="mmHg",
        source="Synthetic Cuff",
    )
    + _rec(
        "HKQuantityTypeIdentifierRestingHeartRate",
        "56",
        "2027-03-04 06:00:00 +0100",
        unit="count/min",
    )
    + _rec(
        "HKQuantityTypeIdentifierRestingHeartRate",
        "60",
        "2027-03-04 21:00:00 +0100",
        unit="count/min",
    )
    + _rec(
        "HKQuantityTypeIdentifierHeartRateVariabilitySDNN",
        "48",
        "2027-03-04 03:00:00 +0100",
        unit="ms",
    )
    + _rec(
        "HKQuantityTypeIdentifierOxygenSaturation", "0.97", "2027-03-04 03:10:00 +0100", unit="%"
    )
    + _rec("HKQuantityTypeIdentifierStepCount", "4000", "2027-03-04 10:00:00 +0100", unit="count")
    + _rec("HKQuantityTypeIdentifierStepCount", "2500", "2027-03-04 15:00:00 +0100", unit="count")
    + _rec(
        "HKQuantityTypeIdentifierStepCount",
        "5900",
        "2027-03-04 12:00:00 +0100",
        unit="count",
        source="Synthetic Watch",
    )
    + _rec(
        "HKQuantityTypeIdentifierActiveEnergyBurned",
        "310",
        "2027-03-04 12:00:00 +0100",
        unit="kcal",
    )
    + _rec(
        "HKCategoryTypeIdentifierSleepAnalysis",
        "HKCategoryValueSleepAnalysisAsleepCore",
        "2027-03-03 23:00:00 +0100",
        "2027-03-04 03:00:00 +0100",
        source="Synthetic Watch",
    )
    + _rec(
        "HKCategoryTypeIdentifierSleepAnalysis",
        "HKCategoryValueSleepAnalysisAsleepUnspecified",
        "2027-03-04 02:00:00 +0100",
        "2027-03-04 05:00:00 +0100",
    )  # overlaps: counted once
    + _rec(
        "HKCategoryTypeIdentifierSleepAnalysis",
        "HKCategoryValueSleepAnalysisInBed",
        "2027-03-03 22:00:00 +0100",
        "2027-03-04 06:00:00 +0100",
    )
    + _rec("HKQuantityTypeIdentifierDietaryWater", "250", "2027-03-04 12:00:00 +0100", unit="mL")
)
EXPORT_XML = (EXPORT_HEAD + EXPORT_BODY + "</HealthData>\n").encode()
ALL = apple_health.enabled_codes(apple_health.GROUPS)


def _parse(data: bytes, codes=ALL):
    return apple_health.parse_export_file(io.BytesIO(data), codes)


def test_export_xml_is_aggregated_per_day():
    agg = _parse(EXPORT_XML)
    items = {(i["metric"], i.get("day") or i.get("at")): i for i in agg.items()}
    assert round(items[("WEIGHT", "2027-03-04T07:10:00+01:00")]["value"], 2) == 70.08  # lb → kg
    assert round(items[("TEMP", "2027-03-04T08:00:00+01:00")]["value"], 1) == 37.0  # °F → °C
    assert items[("BP_SYS", "2027-03-04T07:30:00+01:00")]["value"] == 131
    assert items[("BP_DIA", "2027-03-04T07:30:00+01:00")]["value"] == 84
    hr = items[("HR_REST", "2027-03-04")]
    assert hr["value"] == 58 and hr["stats"] == {
        "min": 56,
        "max": 60,
        "mean": 58,
        "last": 60,
        "n": 2,
    }
    assert items[("HRV", "2027-03-04")]["value"] == 48
    assert items[("SPO2", "2027-03-04")]["value"] == 97  # fraction → %
    assert items[("STEPS", "2027-03-04")]["value"] == 6500  # the larger source, never the sum
    assert items[("ACTIVE_ENERGY", "2027-03-04")]["value"] == 310
    assert items[("SLEEP_DURATION", "2027-03-04")]["value"] == 6.0  # union 23:00–05:00
    assert agg.counts["unsupported_records"] == 1 and agg.counts["duplicate_records"] == 1
    assert agg.counts["sleep_not_asleep"] == 1


def test_export_respects_the_metric_selection():
    agg = _parse(EXPORT_XML, apple_health.enabled_codes(["weight"]))
    assert {i["metric"] for i in agg.items()} == {"WEIGHT"}
    assert agg.counts["not_selected"] > 0


def test_export_zip_is_read():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("apple_health_export/export_cda.xml", "<ClinicalDocument/>")
        zf.writestr("apple_health_export/export.xml", EXPORT_XML)
    agg = _parse(buf.getvalue())
    assert any(i["metric"] == "WEIGHT" for i in agg.items())


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.mark.parametrize(
    "data, code",
    [
        (_zip({"apple_health_export/other.xml": b"<x/>"}), "export_xml_not_found"),
        (_zip({"a/export.xml": EXPORT_XML, "b/export.xml": EXPORT_XML}), "export_xml_not_found"),
        # a zip bomb: highly compressible member, ratio far over the cap
        (_zip({"apple_health_export/export.xml": b" " * (5 * 1024 * 1024)}), "zip_ratio"),
        (b"PK\x03\x04 truncated zip", "zip_unreadable"),
        (b"%PDF-1.7 synthetic", "not_zip_or_xml"),
        (b"<?xml version='1.0'?><Other/>", "not_an_apple_health_export"),
        (b"<HealthData><Record type='x'", "xml_malformed"),
    ],
)
def test_bad_uploads_are_refused(data, code):
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(data)
    assert exc.value.args[0] == code


def test_entity_expansion_is_refused():
    bomb = b"""<?xml version="1.0"?>
<!DOCTYPE HealthData [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>
<HealthData><Record type="HKQuantityTypeIdentifierStepCount" value="&b;"/></HealthData>"""
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(bomb)
    assert exc.value.args[0] == "entity_declaration"


def test_external_entity_is_never_loaded():
    xxe = b"""<?xml version="1.0"?>
<!DOCTYPE HealthData SYSTEM "file:///etc/passwd">
<HealthData><Record type="HKQuantityTypeIdentifierStepCount" value="&ext;"/></HealthData>"""
    # the external subset is never fetched, so the entity stays unresolved:
    # either a refusal or a record without a value, never the file's content
    try:
        agg = _parse(xxe)
    except apple_health.ExportError:
        return
    assert agg.items() == [] and agg.counts.get("used_records", 0) == 0


def test_zip_member_count_is_capped(monkeypatch):
    monkeypatch.setattr(apple_health, "ZIP_MAX_MEMBERS", 2)
    data = _zip({"x/export.xml": EXPORT_XML, "x/a.csv": b"1", "x/b.csv": b"2"})
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(data)
    assert exc.value.args[0] == "zip_too_many_members"


def test_xml_size_is_capped(monkeypatch):
    monkeypatch.setattr(apple_health, "XML_MAX_BYTES", 1024)
    monkeypatch.setattr(apple_health, "CHUNK", 256)
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(EXPORT_XML)
    assert exc.value.args[0] == "xml_too_large"


def test_day_accumulators_are_capped(monkeypatch):
    monkeypatch.setattr(apple_health, "MAX_DAY_KEYS", 3)
    body = "".join(
        _rec(
            "HKQuantityTypeIdentifierStepCount",
            "10",
            f"2027-01-{d:02d} 10:00:00 +0100",
            unit="count",
        )
        for d in range(1, 11)
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert len(agg.items()) == 3 and agg.counts["over_cap"] == 7


def test_parser_memory_is_bounded_by_the_accumulators_not_the_file():
    """A large export streamed in chunks (never held whole): the peak stays
    small although the file is tens of megabytes."""
    n_records = 150_000
    line = _rec(
        "HKQuantityTypeIdentifierStepCount", "7", "2027-02-{d:02d} 10:00:00 +0100", unit="count"
    )

    def chunks():
        yield EXPORT_HEAD.encode()
        batch = []
        for i in range(n_records):
            batch.append(line.replace("{d:02d}", f"{i % 28 + 1:02d}"))
            if len(batch) == 1000:
                yield "".join(batch).encode()
                batch = []
        yield ("".join(batch) + "</HealthData>").encode()

    size = len(line) * n_records
    assert size > 20 * 1024 * 1024
    tracemalloc.start()
    try:
        agg = apple_health.parse_xml_chunks(chunks(), ALL)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert agg.counts["used_records"] == n_records and len(agg.items()) == 28
    assert peak < 5 * 1024 * 1024, peak


# ── dashboard routes ─────────────────────────────────────────────────────


def _caller(email, *, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    return (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    )


async def _as(email, route, request, *, admin=False):
    e, b, a = _caller(email, admin=admin)
    with e, b, a:
        return await route(request)


def _json_post(db, path, payload, headers=None):
    raw = json.dumps(payload).encode()
    h = {"content-type": "application/json", "content-length": str(len(raw)), **(headers or {})}
    return _Body(raw).request(db, path, h)


async def test_token_route_owner_only(adb):
    ok = await _as(
        OWNER,
        server.api_apple_health_token,
        _json_post(adb, "/api/apple-health/token", {"patient_id": "ah-a"}),
    )
    data = json.loads(ok.body)
    assert ok.status_code == 200 and data["token"].startswith("ah_")
    assert ok.headers["cache-control"] == "no-store"
    # a stranger: the one not-found answer (no existence oracle)
    foreign = await _as(
        STRANGER,
        server.api_apple_health_token,
        _json_post(adb, "/api/apple-health/token", {"patient_id": "ah-a"}),
    )
    unknown = await _as(
        STRANGER,
        server.api_apple_health_token,
        _json_post(adb, "/api/apple-health/token", {"patient_id": "no-such"}),
    )
    assert foreign.status_code == unknown.status_code == 404 and foreign.body == unknown.body
    # an admin who is not the caregiver: read-only
    admin = await _as(
        ADMIN,
        server.api_apple_health_token,
        _json_post(adb, "/api/apple-health/token", {"patient_id": "ah-a"}),
        admin=True,
    )
    assert admin.status_code == 403
    # cross-origin write refused
    cross = await _as(
        OWNER,
        server.api_apple_health_token,
        _json_post(
            adb,
            "/api/apple-health/token",
            {"patient_id": "ah-a"},
            headers={"origin": "https://evil.example.test", "host": "oncofiles.test"},
        ),
    )
    assert cross.status_code == 403


async def test_status_route_never_returns_a_token(adb):
    token = await _token(adb)
    req = _Body(b"").request(adb, "/api/apple-health", method="GET", query=b"patient_id=ah-a")
    resp = await _as(OWNER, server.api_apple_health, req)
    data = json.loads(resp.body)
    assert data["available"] and data["enabled"] and data["token"]["id"]
    assert (
        token not in resp.body.decode() and apple_health.token_hash(token) not in resp.body.decode()
    )
    req = _Body(b"").request(adb, "/api/apple-health", method="GET", query=b"patient_id=ah-a")
    resp = await _as(ADMIN, server.api_apple_health, req, admin=True)
    assert resp.status_code == 403


async def test_settings_route_validates(adb):
    for bad in (
        {"enabled": "yes", "metrics": []},
        {"enabled": True, "metrics": ["dna"]},
        {"enabled": True, "metrics": "steps"},
    ):
        resp = await _as(
            OWNER,
            server.api_apple_health_settings,
            _json_post(adb, "/api/apple-health/settings", {"patient_id": "ah-a", **bad}),
        )
        assert resp.status_code == 400, bad
    resp = await _as(
        OWNER,
        server.api_apple_health_settings,
        _json_post(
            adb,
            "/api/apple-health/settings",
            {"patient_id": "ah-a", "enabled": True, "metrics": ["sleep", "weight"]},
        ),
    )
    assert json.loads(resp.body) == {"ok": True, "enabled": True, "metrics": ["weight", "sleep"]}


async def test_disconnect_revokes_and_keeps_data(adb):
    token = await _token(adb)
    await _send(adb, token, _hae([STEPS]))
    resp = await _as(
        OWNER,
        server.api_apple_health_disconnect,
        _json_post(adb, "/api/apple-health/disconnect", {"patient_id": "ah-a"}),
    )
    assert json.loads(resp.body) == {"ok": True, "revoked": 1}
    assert await apple_health.lookup(adb, token) is None
    assert (await apple_health.status(adb, A))["enabled"] is False
    assert len(await _facts(adb, A)) == 2  # kept


def _import(db, data: bytes, patient="ah-a", chunk=4096):
    h = {"content-type": "application/octet-stream", "content-length": str(len(data))}
    return _Body(data, chunk=chunk).request(
        db, "/api/apple-health/import", h, query=f"patient_id={patient}".encode()
    )


async def _drain():
    """Wait for every background import task (the route answers 202 first)."""
    while apple_health._BACKGROUND:
        await asyncio.gather(*list(apple_health._BACKGROUND), return_exceptions=True)


async def _accepted(resp) -> str:
    assert resp.status_code == 202, resp.body
    out = json.loads(resp.body)
    assert out["status"] == "accepted" and len(out["import_id"]) == 32
    await _drain()
    return out["import_id"]


async def test_import_route_stores_the_export(adb):
    await _token(adb)
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    import_id = await _accepted(resp)
    state = await apple_health.status(adb, A)
    assert state["import"]["id"] == import_id and state["import"]["state"] == "done"
    assert state["import"]["code"] == "ok" and state["last_import"]["inserted"] == 10
    codes = {r["code"] for r in await _facts(adb, A)}
    assert codes == {
        "WEIGHT",
        "TEMP",
        "BP_SYS",
        "BP_DIA",
        "HR_REST",
        "HRV",
        "SPO2",
        "STEPS",
        "ACTIVE_ENERGY",
        "SLEEP_DURATION",
    }
    async with adb.db.execute("SELECT COUNT(*) FROM documents") as cur:
        assert (await cur.fetchone())[0] == 0  # never a document row
    again = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    await _accepted(again)
    last = (await apple_health.status(adb, A))["last_import"]
    assert last["unchanged"] == 10 and last["via"] == "export"  # idempotent


async def test_import_route_acl_and_refusals(adb):
    await _token(adb)
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    foreign = await _as(STRANGER, server.api_apple_health_import, _import(adb, data))
    unknown = await _as(STRANGER, server.api_apple_health_import, _import(adb, data, "nobody"))
    assert foreign.status_code == unknown.status_code == 404 and foreign.body == unknown.body
    admin = await _as(ADMIN, server.api_apple_health_import, _import(adb, data), admin=True)
    assert admin.status_code == 403
    bad = await _as(OWNER, server.api_apple_health_import, _import(adb, b"%PDF-1.7 synthetic"))
    await _accepted(bad)
    state = (await apple_health.status(adb, A))["import"]
    assert state["state"] == "failed" and state["code"] == "not_zip_or_xml"
    assert await _facts(adb) == []


async def test_import_route_refuses_when_off_or_oversized(adb, monkeypatch):
    data = EXPORT_XML
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    assert resp.status_code == 409  # never switched on
    await _token(adb)
    monkeypatch.setattr(apple_health, "UPLOAD_MAX_BYTES", 1000)
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    assert resp.status_code == 413
    h = {"content-type": "application/octet-stream"}  # no declared length: the read stops
    req = _Body(data, chunk=200).request(
        adb, "/api/apple-health/import", h, query=b"patient_id=ah-a"
    )
    resp = await _as(OWNER, server.api_apple_health_import, req)
    assert resp.status_code == 413
    assert await _facts(adb) == []


# ── rate limiter, routing, data rights ───────────────────────────────────


def test_ingest_has_its_own_rate_limit_class():
    assert ratelimit.classify("/ingest/apple-health") == ratelimit.INGEST
    cfg = ratelimit.RateLimitConfig.from_env()
    assert cfg.classes[ratelimit.INGEST].max_body_bytes == apple_health.PUSH_MAX_BODY_BYTES
    assert cfg.device_import_max_body_bytes == apple_health.UPLOAD_MAX_BYTES
    assert "/api/apple-health/import" in ratelimit.DEVICE_IMPORT_PATHS
    scope = {"client": ("198.51.100.5", 1), "headers": [(b"authorization", b"Bearer ah_x")]}
    assert ratelimit.principal_for(scope, ratelimit.INGEST, cfg).key == "ip:198.51.100.5"


async def test_rate_limiter_refuses_an_oversized_push_before_the_route():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["path"])

    mw = ratelimit.RateLimitMiddleware(app, config=ratelimit.RateLimitConfig())
    sent = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/ingest/apple-health",
        "client": ("198.51.100.6", 1),
        "headers": [(b"content-length", str(apple_health.PUSH_MAX_BODY_BYTES + 1).encode())],
    }
    await mw(scope, receive, send)
    assert seen == [] and sent[0]["status"] == 413


def test_hidden_route_is_listed():
    from oncofiles.hidden_routes import HIDDEN_PATHS

    assert "/ingest/apple-health" in HIDDEN_PATHS


def test_data_rights_and_store_map_classify_the_tables():
    from oncofiles import data_rights, store_map, vocab

    rules = {r.table: r for r in data_rights.REGISTRY}
    assert rules["device_ingest_tokens"].export is False
    assert rules["device_source_settings"].export is True
    assert "device_ingest_tokens" in store_map.TABLES
    assert vocab.COLUMN_DOMAINS[("device_ingest_tokens", "source")] == "device_source"


def test_demo_twin_has_no_token():
    from oncofiles import demo_dashboard

    demo = demo_dashboard._apple_health_demo()
    assert demo["available"] and "token" in demo
    assert not any(str(v).startswith("ah_") for v in json.dumps(demo).split('"'))


# ── security review: bounded sleep state, date window, defaults, fairness ──


def _sleep_rec(start, end, value="HKCategoryValueSleepAnalysisAsleepCore"):
    return _rec("HKCategoryTypeIdentifierSleepAnalysis", value, start, end)


def test_overlapping_sleep_is_merged_on_arrival():
    """Thousands of overlapping samples keep ONE stored interval per night."""
    body = "".join(
        _sleep_rec(f"2027-03-03 23:{m % 60:02d}:00 +0100", "2027-03-04 06:00:00 +0100")
        for m in range(5000)
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert len(agg.sleep["2027-03-04"]) == 1
    assert agg.items()[0]["value"] == 7.0  # 23:00 → 06:00


def test_touching_and_bridging_sleep_intervals_merge():
    body = (
        _sleep_rec("2027-03-04 01:00:00 +0100", "2027-03-04 02:00:00 +0100")
        + _sleep_rec("2027-03-04 03:00:00 +0100", "2027-03-04 04:00:00 +0100")
        + _sleep_rec("2027-03-04 05:00:00 +0100", "2027-03-04 06:00:00 +0100")
        + _sleep_rec("2027-03-04 01:30:00 +0100", "2027-03-04 05:00:00 +0100")  # bridges all
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert len(agg.sleep["2027-03-04"]) == 1
    assert agg.items()[0]["value"] == 5.0


def test_total_sleep_intervals_are_capped(monkeypatch):
    monkeypatch.setattr(apple_health, "MAX_SLEEP_INTERVALS", 5)
    body = "".join(
        _sleep_rec(f"2027-01-{d:02d} 0{h}:00:00 +0100", f"2027-01-{d:02d} 0{h}:30:00 +0100")
        for d in range(1, 4)
        for h in range(1, 4)
    )  # nine disjoint intervals on three days
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert sum(len(v) for v in agg.sleep.values()) == 5
    assert agg.counts["over_cap"] == 4


def test_source_slots_are_capped(monkeypatch):
    monkeypatch.setattr(apple_health, "MAX_SOURCE_SLOTS", 2)
    body = "".join(
        _rec(
            "HKQuantityTypeIdentifierStepCount",
            "10",
            "2027-01-05 10:00:00 +0100",
            unit="count",
            source=f"Synthetic Source {i}",
        )
        for i in range(5)
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert agg.counts["over_cap"] == 3


def test_source_names_over_the_caps_are_never_interned(monkeypatch):
    # security review: a name is looked up first and interned only under
    # every cap, so many distinct names never grow the interning table
    monkeypatch.setattr(apple_health, "MAX_SOURCE_SLOTS", 3)
    body = "".join(
        _rec(
            "HKQuantityTypeIdentifierStepCount",
            "10",
            f"2027-01-{1 + i % 28:02d} 10:00:00 +0100",
            unit="count",
            source=f"Synthetic Source {i}",
        )
        for i in range(500)
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert len(agg._source_keys) == 3
    assert agg.counts["over_cap"] == 497
    assert all(v for v in agg.sums.values())  # no empty accumulator left behind
    assert len(agg.items()) == 3


def test_source_name_table_is_capped_and_names_are_cut(monkeypatch):
    monkeypatch.setattr(apple_health, "MAX_SOURCE_NAMES", 2)
    body = "".join(
        _rec(
            "HKQuantityTypeIdentifierStepCount",
            "10",
            f"2027-01-0{1 + i} 10:00:00 +0100",
            unit="count",
            source="S" * 300 + str(i),
        )
        for i in range(4)
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    # the four names share their first 100 characters: one interned key
    assert len(agg._source_keys) == 1
    assert all(len(k) <= apple_health.SOURCE_NAME_MAX_CHARS for k in agg._source_keys)
    body = "".join(
        _rec(
            "HKQuantityTypeIdentifierStepCount",
            "10",
            f"2027-01-0{1 + i} 10:00:00 +0100",
            unit="count",
            source=f"Synthetic Source {i}",
        )
        for i in range(5)
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert len(agg._source_keys) == 2
    assert agg.counts["over_cap"] == 3


@pytest.mark.parametrize(
    "start",
    ["1985-06-01 10:00:00 +0100", "2027-06-03 10:00:00 +0000", "2099-01-01 10:00:00 +0000"],
)
def test_record_dates_outside_the_window_are_refused(start):
    body = _rec("HKQuantityTypeIdentifierBodyMass", "70", start, unit="kg") + _sleep_rec(
        start, start.replace("10:00:00", "11:00:00")
    )
    agg = _parse((EXPORT_HEAD + body + "</HealthData>").encode())
    assert agg.items() == [] and agg.counts["bad_records"] == 2


def test_attlist_defaults_never_become_record_values():
    head = EXPORT_HEAD.replace(
        "<!ATTLIST HealthData locale CDATA #REQUIRED>",
        "<!ATTLIST HealthData locale CDATA #REQUIRED>\n"
        '<!ATTLIST Record value CDATA "9999" unit CDATA "kg"'
        ' type CDATA "HKQuantityTypeIdentifierBodyMass">',
    )
    body = (
        ' <Record type="HKQuantityTypeIdentifierBodyMass" sourceName="Synthetic Phone"'
        ' startDate="2027-03-04 07:00:00 +0100" endDate="2027-03-04 07:00:00 +0100"/>\n'
        ' <Record sourceName="Synthetic Phone" value="71" unit="kg"'
        ' startDate="2027-03-05 07:00:00 +0100" endDate="2027-03-05 07:00:00 +0100"/>\n'
    )
    agg = _parse((head + body + "</HealthData>").encode())
    assert agg.items() == []
    assert agg.counts["bad_records"] == 1 and agg.counts["unsupported_records"] == 1


class _SlowBody:
    """A body that sends one chunk and then never finishes (a slow uploader)."""

    def __init__(self):
        self.release = asyncio.Event()

    def request(self, db, patient="ah-a"):
        app = MagicMock()
        app.state.fastmcp_server._lifespan_result = {"db": db}
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/apple-health/import",
            "query_string": f"patient_id={patient}".encode(),
            "headers": [(b"content-type", b"application/octet-stream")],
            "app": app,
        }
        first = [True]

        async def receive():
            if first[0]:
                first[0] = False
                return {"type": "http.request", "body": b"PK\x03\x04", "more_body": True}
            await self.release.wait()
            return {"type": "http.request", "body": b"", "more_body": False}

        return Request(scope, receive)


async def test_slow_upload_does_not_block_another_patients_import(adb):
    await _token(adb, A, OWNER)
    await _token(adb, B, STRANGER)
    slow = _SlowBody()
    e, b, a = _caller(OWNER)
    with e, b, a:
        slow_task = asyncio.create_task(server.api_apple_health_import(slow.request(adb)))
        await asyncio.sleep(0.05)
    assert not slow_task.done()
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    resp = await _as(STRANGER, server.api_apple_health_import, _import(adb, data, "ah-b"))
    await _accepted(resp)
    assert len(await _facts(adb, B)) == 10
    # the same patient cannot open a second read while the first one hangs
    again = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    assert again.status_code == 429
    slow_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow_task
    ok = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    await _accepted(ok)  # the slot was given back


async def test_slow_upload_hits_the_read_deadline(adb, monkeypatch):
    await _token(adb)
    monkeypatch.setattr(apple_health, "IMPORT_READ_DEADLINE_S", 0.05)
    resp = await _as(OWNER, server.api_apple_health_import, _SlowBody().request(adb))
    assert resp.status_code == 408
    assert not apple_health._import_reading  # slot released
    assert await _facts(adb) == []


async def test_read_slots_are_bounded(adb, monkeypatch):
    await _token(adb)
    monkeypatch.setattr(apple_health, "IMPORT_READ_SLOTS", 1)
    assert apple_health.claim_import_slot("someone-else")
    try:
        resp = await _as(OWNER, server.api_apple_health_import, _import(adb, EXPORT_XML))
        assert resp.status_code == 429
    finally:
        apple_health.release_import_slot("someone-else")


async def test_import_lock_wait_is_bounded(adb, monkeypatch):
    await _token(adb)
    monkeypatch.setattr(apple_health, "IMPORT_LOCK_WAIT_S", 0.05)
    lock = apple_health.import_lock()
    await lock.acquire()
    try:
        resp = await _as(OWNER, server.api_apple_health_import, _import(adb, EXPORT_XML))
        assert resp.status_code == 429
    finally:
        lock.release()
    assert not apple_health._import_reading


# ── infra review: data-volume temp file, 202 + background, limiter ────────


async def test_import_runs_in_the_background_and_reports_progress(adb, monkeypatch):
    await _token(adb)
    gate = threading.Event()
    real_parse = apple_health.parse_export_file

    def slow_parse(fh, codes):
        gate.wait(5)
        return real_parse(fh, codes)

    monkeypatch.setattr(apple_health, "parse_export_file", slow_parse)
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    assert resp.status_code == 202  # answered before parse + store
    state = (await apple_health.status(adb, A))["import"]
    assert state["state"] == "running" and state["finished_at"] is None
    # one running import per patient
    again = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    assert again.status_code == 409 and json.loads(again.body) == {"error": "import_running"}
    gate.set()
    await _drain()
    state = (await apple_health.status(adb, A))["import"]
    assert state["state"] == "done" and state["code"] == "ok" and state["finished_at"]
    assert not apple_health.import_lock().locked()


async def test_import_cancelled_before_it_runs_releases_lock_and_file(adb):
    # security review: a task cancelled before its first step never runs the
    # coroutine body; the done-callback releases the lock, closes the file and
    # records the import as interrupted
    await _token(adb)
    ref = "c" * 32
    assert await adb.start_device_import(
        patient_id=A, source=apple_health.SOURCE, import_uuid=ref, now="2027-05-01T10:00:00Z"
    )
    lock = apple_health.import_lock()
    await lock.acquire()
    fh = io.BytesIO(EXPORT_XML)
    apple_health.start_background_import(
        adb, patient_id=A, import_uuid=ref, fh=fh, codes=frozenset(), lock=lock
    )
    _uuid, task = apple_health._RUNNING[A]
    task.cancel()  # before the task ran a single step
    await _drain()
    assert task.cancelled()
    assert not lock.locked()
    assert fh.closed
    assert A not in apple_health._RUNNING
    state = (await apple_health.status(adb, A))["import"]
    assert state["state"] == "interrupted" and state["code"] == "cancelled"
    # the lock is usable again by the next import
    assert lock.locked() is False and await asyncio.wait_for(lock.acquire(), 1)
    lock.release()


async def test_restart_marks_a_running_import_interrupted(adb):
    await _token(adb)
    ok = await adb.start_device_import(
        patient_id=A, source=apple_health.SOURCE, import_uuid="a" * 32, now="2027-05-01T10:00:00Z"
    )
    assert ok
    assert await apple_health.mark_interrupted(adb) == 1
    state = (await apple_health.status(adb, A))["import"]
    assert state["state"] == "interrupted" and state["code"] == "restart"
    # a late finish of the cut task writes its own row only
    assert not await adb.finish_device_import(
        patient_id=A,
        source=apple_health.SOURCE,
        import_uuid="b" * 32,
        state="done",
        code="ok",
        now="2027-05-01T10:05:00Z",
    )


async def test_temp_file_is_anonymous_on_the_data_volume(adb, tmp_path, monkeypatch):
    from oncofiles import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    await _token(adb)
    seen = {}
    real_new = apple_health.new_import_file

    def spy():
        fh = real_new()
        seen["dir"] = apple_health.tmp_dir()
        seen["listing"] = sorted(p.name for p in seen["dir"].iterdir())
        return fh

    monkeypatch.setattr(apple_health, "new_import_file", spy)
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    await _accepted(resp)
    assert seen["dir"] == tmp_path / "tmp-ingest"
    assert (seen["dir"].stat().st_mode & 0o777) == 0o700
    assert seen["listing"] == []  # never a named file, not even while open
    assert list(seen["dir"].iterdir()) == []


async def test_import_never_reads_the_whole_body_at_once(adb, monkeypatch):
    await _token(adb)

    async def no_full_read(self):
        raise AssertionError("request.body() must not be called")

    monkeypatch.setattr(Request, "body", no_full_read)
    monkeypatch.setattr(Request, "json", no_full_read)
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data, chunk=1024))
    await _accepted(resp)
    assert len(await _facts(adb, A)) == 10


def test_large_zip_member_is_streamed_with_bounded_memory(tmp_path):
    """A stored (uncompressed) member of tens of MB is parsed from the zip
    stream: the peak never approaches the file size."""
    n_records = 120_000
    line = _rec(
        "HKQuantityTypeIdentifierStepCount", "7", "2027-02-{d} 10:00:00 +0100", unit="count"
    )
    path = tmp_path / "export.zip"
    with (
        zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf,
        zf.open("apple_health_export/export.xml", "w") as member,
    ):
        member.write(EXPORT_HEAD.encode())
        for i in range(0, n_records, 1000):
            member.write(
                "".join(
                    line.replace("{d}", f"{(i + j) % 28 + 1:02d}") for j in range(1000)
                ).encode()
            )
        member.write(b"</HealthData>")
    assert path.stat().st_size > 20 * 1024 * 1024
    tracemalloc.start()
    try:
        with path.open("rb") as fh:
            agg = apple_health.parse_export_file(fh, ALL)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert agg.counts["used_records"] == n_records
    assert peak < 5 * 1024 * 1024, peak


def test_ingest_token_check_is_a_keyed_hash_lookup():
    """The token is never compared in clear: only its HMAC goes to the DB."""
    import inspect

    src = inspect.getsource(apple_health.lookup)
    assert "token_hash(token)" in src and "live_device_token(token_hash=" in src
    assert apple_health.token_hash("ah_" + "a" * 43) != apple_health.token_hash("ah_" + "b" * 43)


async def test_refused_ingest_requests_spend_the_per_ip_limiter():
    """Every request of the ingest class costs the per-IP bucket, also the
    ones the route then refuses with 404 (an unknown token)."""
    answered = []

    async def app(scope, receive, send):
        answered.append(scope["path"])
        await send({"type": "http.response.start", "status": 404, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    limits = dict(ratelimit.DEFAULTS)
    c = limits[ratelimit.INGEST]
    limits[ratelimit.INGEST] = ratelimit.ClassLimits(
        ratelimit.Limit(3, 3), c.global_, c.anon_global, c.max_body_bytes
    )
    mw = ratelimit.RateLimitMiddleware(
        app, config=ratelimit.RateLimitConfig(classes=limits), clock=lambda: 1000.0
    )
    statuses = []
    for i in range(5):
        sent = []

        async def send(msg, sent=sent):
            sent.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/ingest/apple-health",
            "client": ("198.51.100.9", 1000 + i),
            "headers": [(b"authorization", f"Bearer ah_{'Q' * 42}{i}".encode())],
        }
        await mw(scope, receive, send)
        statuses.append(sent[0]["status"])
    assert statuses == [404, 404, 404, 429, 429] and len(answered) == 3


# ── security review: re-check before the write, cancel on disable / erase ──


async def _start_gated_import(adb, monkeypatch) -> threading.Event:
    """Upload a full export whose parse waits on the returned gate."""
    await _token(adb)
    gate = threading.Event()
    real_parse = apple_health.parse_export_file

    def gated(fh, codes):
        gate.wait(5)
        return real_parse(fh, codes)

    monkeypatch.setattr(apple_health, "parse_export_file", gated)
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    resp = await _as(OWNER, server.api_apple_health_import, _import(adb, data))
    assert resp.status_code == 202
    assert (await apple_health.status(adb, A))["import"]["state"] == "running"
    return gate


async def _import_state(adb) -> dict:
    return (await apple_health.status(adb, A))["import"]


async def test_disabling_the_source_cancels_a_running_import(adb, monkeypatch):
    gate = await _start_gated_import(adb, monkeypatch)
    res = await apple_health.update_settings(
        adb, patient_id=A, email=OWNER, enabled=False, metrics=list(apple_health.GROUPS)
    )
    assert res["ok"]
    gate.set()
    await _drain()
    state = await _import_state(adb)
    assert state["state"] == "interrupted" and state["code"] == "cancelled"
    assert await _facts(adb) == [] and not apple_health.import_lock().locked()
    assert A not in apple_health._RUNNING


async def test_disconnect_cancels_a_running_import(adb, monkeypatch):
    gate = await _start_gated_import(adb, monkeypatch)
    await apple_health.disconnect(adb, patient_id=A, email=OWNER)
    gate.set()
    await _drain()
    assert (await _import_state(adb))["code"] == "cancelled"
    assert await _facts(adb) == []


async def test_source_switched_off_without_a_cancel_is_caught_before_the_write(adb, monkeypatch):
    """Even when nothing cancels the task (another process wrote the row),
    the re-check after the parse refuses to store."""
    gate = await _start_gated_import(adb, monkeypatch)
    await adb.upsert_device_source_settings(
        patient_id=A, source=apple_health.SOURCE, enabled=False, metrics_json='["weight"]'
    )
    gate.set()
    await _drain()
    state = await _import_state(adb)
    assert state["state"] == "interrupted" and state["code"] == "cancelled"
    assert await _facts(adb) == []


async def test_patient_gone_during_the_parse_stores_nothing(adb, monkeypatch):
    """Archived (is_active = 0) or erased (no row): nothing is written."""
    gate = await _start_gated_import(adb, monkeypatch)
    await adb.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (A,))
    await adb.db.commit()
    gate.set()
    await _drain()
    assert (await _import_state(adb))["code"] == "cancelled"
    assert await _facts(adb) == []


def test_erasure_cancels_a_running_import_before_deleting_rows():
    import inspect

    from oncofiles import patient_erasure

    src = inspect.getsource(patient_erasure.erase_patient)
    cancel = src.index("apple_health.cancel_import(patient_id)")
    assert cancel < src.index("_delete_rows_sync")


async def test_cancel_import_cancels_the_patients_task_only(adb, monkeypatch):
    gate = await _start_gated_import(adb, monkeypatch)
    assert not await apple_health.cancel_import(B)  # another patient: nothing
    assert await apple_health.cancel_import(A)
    gate.set()
    await _drain()
    assert (await _import_state(adb))["code"] == "cancelled"


async def test_metric_deselected_during_the_parse_is_not_stored(adb, monkeypatch):
    gate = await _start_gated_import(adb, monkeypatch)
    res = await apple_health.update_settings(
        adb, patient_id=A, email=OWNER, enabled=True, metrics=["weight", "steps"]
    )
    assert res["ok"]
    gate.set()
    await _drain()
    state = await _import_state(adb)
    assert state["state"] == "done" and state["code"] == "ok"
    assert {r["code"] for r in await _facts(adb, A)} == {"WEIGHT", "STEPS"}


async def test_superseded_import_stores_nothing(adb, monkeypatch):
    gate = await _start_gated_import(adb, monkeypatch)
    await adb.db.execute(
        "UPDATE device_source_settings SET import_uuid = ? WHERE patient_id = ?", ("c" * 32, A)
    )
    await adb.db.commit()
    gate.set()
    await _drain()
    assert await _facts(adb) == []
    # the row now names the other import, which this task never touches
    assert (await _import_state(adb))["state"] == "running"


# ── the zip central directory is bounded before zipfile builds it ────────


def _empty_records(n: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", allowZip64=True) as zf:
        for i in range(n):
            zf.writestr(f"r{i}", b"")
    return buf.getvalue()


def _never_constructed(monkeypatch):
    def _boom(*a, **kw):
        raise AssertionError("zipfile.ZipFile must not be built")

    monkeypatch.setattr(apple_health.zipfile, "ZipFile", _boom)


def test_declared_member_count_is_refused_before_zipfile(monkeypatch):
    data = _empty_records(5)
    monkeypatch.setattr(apple_health, "ZIP_MAX_MEMBERS", 4)
    _never_constructed(monkeypatch)
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(data)
    assert exc.value.args[0] == "zip_too_many_members"


def test_zip64_member_count_is_refused_before_zipfile(monkeypatch):
    data = _empty_records(0x10000 + 1)  # past the 16-bit count: zip64 record
    assert b"PK\x06\x06" in data[-200:]
    monkeypatch.setattr(apple_health, "ZIP_MAX_MEMBERS", 0x10000)
    _never_constructed(monkeypatch)
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(data)
    assert exc.value.args[0] == "zip_too_many_members"


def test_directory_size_is_refused_before_zipfile(monkeypatch):
    data = _empty_records(50)
    monkeypatch.setattr(apple_health, "ZIP_MAX_CENTRAL_DIR_BYTES", 1024)
    _never_constructed(monkeypatch)
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(data)
    assert exc.value.args[0] == "zip_too_many_members"


def test_understated_count_is_caught_by_walking_the_records(monkeypatch):
    data = bytearray(_empty_records(6))
    eocd = data.rfind(b"PK\x05\x06")
    counts_at = eocd + len(b"PK\x05\x06") + 4  # after the signature and disk numbers
    one_record = struct.pack("<HH", 1, 1)  # on this disk, in total
    data[counts_at : counts_at + len(one_record)] = one_record
    monkeypatch.setattr(apple_health, "ZIP_MAX_MEMBERS", 3)
    _never_constructed(monkeypatch)
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(bytes(data))
    assert exc.value.args[0] == "zip_too_many_members"


def test_directory_check_counts_an_ordinary_export_and_rewinds():
    fh = io.BytesIO(_zip({"apple_health_export/export.xml": EXPORT_XML, "x/a.gpx": b"1"}))
    assert apple_health.check_zip_directory(fh) == 2
    assert fh.tell() == 0


def test_zip_without_an_end_record_is_unreadable():
    data = _zip({"apple_health_export/export.xml": EXPORT_XML})
    broken = data[: data.rfind(b"PK\x05\x06")]
    with pytest.raises(apple_health.ExportError) as exc:
        _parse(broken)
    assert exc.value.args[0] == "zip_unreadable"
