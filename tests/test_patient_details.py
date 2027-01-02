"""Settings form "Patient details": the caregiver edits the name, the date of
birth and the record type; nobody else, and no value is logged or audited.

Invented patients and addresses only (example.test).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from oncofiles import patient_context, patient_details, server
from oncofiles.database import Database
from oncofiles.models import Patient

OWNER = "owner-details@example.test"
OTHER = "other-details@example.test"
ADMIN = "admin-details@example.test"
HOST = "oncofiles.example.test"
SAME_ORIGIN = {"sec-fetch-site": "same-origin"}
SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
URL = "/api/patient-details"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(server, "MCP_TRANSPORT", "streamable-http")
    for mod in ("oncofiles.config", "oncofiles.server"):
        monkeypatch.setattr(f"{mod}.MCP_BEARER_TOKEN", "synthetic-bearer-details")
    monkeypatch.setattr(server, "_is_admin_email", lambda e: e == ADMIN)
    saved = dict(patient_context._contexts)
    patient_context._contexts.clear()
    yield
    patient_context._contexts.clear()
    patient_context._contexts.update(saved)


@pytest.fixture
async def record():
    db = Database(":memory:")
    await db.connect()
    await db.migrate()
    p = await db.insert_patient(
        Patient(patient_id="details-one", display_name="Testa Alfa", caregiver_email=OWNER)
    )
    await patient_context.save_to_db(
        db.db, {"patient_type": "oncology", "note": "stays"}, patient_id=p.patient_id
    )
    yield db, p.patient_id
    await db.close()


def _client(db, email: str | None) -> httpx.AsyncClient:
    app = Starlette(
        routes=[
            Route(URL, server.api_patient_details, methods=["GET"]),
            Route(URL, server.api_patient_details_save, methods=["POST"]),
        ]
    )
    app.state.fastmcp_server = type("S", (), {"_lifespan_result": {"db": db, "files": None}})()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"https://{HOST}")
    if email:
        token = server._make_session_token(email)
        client.cookies.set("__Host-oncofiles_session", quote(token, safe=""), domain=HOST)
    return client


async def _stored(db, pid) -> dict:
    patient_context._contexts.clear()
    return await patient_context.load_from_db(db.db, patient_id=pid)


async def test_owner_reads_and_changes_only_the_sent_fields(record, caplog):
    db, pid = record
    async with _client(db, OWNER) as client:
        first = await client.get(URL, params={"patient_id": pid})
        assert first.headers["cache-control"] == "no-store"
        assert first.json() == {
            "name": "Testa Alfa",
            "date_of_birth": "",
            "patient_type": "oncology",
            "drive_readme": False,
        }
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("oncofiles.curated.bootstrap.datetime", _LateClock)
            resp = await client.post(
                URL,
                json={"patient_id": pid, "name": " Testa  Beta ", "date_of_birth": "2027-03-04"},
                headers=SAME_ORIGIN,
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["name"] == "Testa Beta"
    stored = await _stored(db, pid)
    assert stored["name"] == "Testa Beta" and stored["date_of_birth"] == "2027-03-04"
    assert stored["patient_type"] == "oncology" and stored["note"] == "stays"
    assert (await db.get_patient(pid)).display_name == "Testa Beta"
    rows = await (
        await db.db.execute(
            "SELECT input_summary, output_summary FROM activity_log "
            "WHERE tool_name = 'patient_details_set'"
        )
    ).fetchall()
    assert [json.loads(r["input_summary"]) for r in rows] == [{"fields": ["date_of_birth", "name"]}]
    assert "Beta" not in caplog.text and "2027-03-04" not in caplog.text


class _LateClock:
    """A clock after the invented birth dates (year 2027 or later)."""

    @staticmethod
    def now(tz=None):
        from datetime import datetime

        return datetime(2044, 1, 1, tzinfo=tz)


async def test_a_patient_with_a_drive_readme_is_told_about_its_copy(record):
    db, pid = record
    await db.set_curated_nightly(patient_id=pid, enabled=True, updated_by="test")
    async with _client(db, OWNER) as client:
        got = (await client.get(URL, params={"patient_id": pid})).json()
        saved = await client.post(
            URL, json={"patient_id": pid, "patient_type": "general"}, headers=SAME_ORIGIN
        )
    assert got["drive_readme"] is True and saved.json()["drive_readme"] is True


async def test_the_same_values_write_nothing(record):
    db, pid = record
    async with _client(db, OWNER) as client:
        resp = await client.post(
            URL, json={"patient_id": pid, "name": "Testa Alfa"}, headers=SAME_ORIGIN
        )
    assert resp.status_code == 200
    count = await (
        await db.db.execute(
            "SELECT COUNT(*) AS n FROM activity_log WHERE tool_name = 'patient_details_set'"
        )
    ).fetchone()
    assert count["n"] == 0


async def test_a_failed_second_write_is_repaired_by_saving_again(record, monkeypatch):
    db, pid = record
    await _stored(db, pid)
    body = {"patient_id": pid, "name": "Testa Beta"}
    async with _client(db, OWNER) as client:
        await client.post(URL, json={"patient_id": pid, "name": "Testa Prva"}, headers=SAME_ORIGIN)
        with monkeypatch.context() as mp:

            async def broken(*args, **kwargs):
                raise RuntimeError("synthetic")

            mp.setattr(patient_context, "save_to_db", broken)
            failed = await client.post(URL, json=body, headers=SAME_ORIGIN)
        assert failed.status_code == 500
        shown = (await client.get(URL, params={"patient_id": pid})).json()
        assert shown["name"] == "Testa Prva", "an unstored value is never shown"
        again = await client.post(URL, json=body, headers=SAME_ORIGIN)
    assert again.status_code == 200
    assert (await _stored(db, pid))["name"] == "Testa Beta"
    assert (await db.get_patient(pid)).display_name == "Testa Beta"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", ""),
        ("name", "  "),
        ("name", "123"),
        ("name", "x" * 121),
        ("name", "Testa\u202eBeta"),
        ("name", None),
        ("date_of_birth", ""),
        ("date_of_birth", None),
        ("date_of_birth", "2027-02-30"),
        ("date_of_birth", "9999-01-01"),
        ("date_of_birth", "4. 3. 2027"),
        ("patient_type", "other"),
        ("patient_type", ["general"]),
    ],
)
async def test_an_invalid_value_refuses_the_whole_request(record, field, value):
    db, pid = record
    body = {"patient_id": pid, "name": "Testa Nova", "patient_type": "general"} | {field: value}
    async with _client(db, OWNER) as client:
        resp = await client.post(URL, json=body, headers=SAME_ORIGIN)
    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_input", "field": field}
    assert (await _stored(db, pid))["patient_type"] == "oncology"
    assert (await db.get_patient(pid)).display_name == "Testa Alfa"


@pytest.mark.parametrize(("email", "status"), [(None, 401), (OTHER, 404), (ADMIN, 403)])
async def test_nobody_else_reads_or_writes(record, email, status):
    db, pid = record
    async with _client(db, email) as client:
        got = await client.get(URL, params={"patient_id": pid})
        sent = await client.post(
            URL, json={"patient_id": pid, "patient_type": "general"}, headers=SAME_ORIGIN
        )
    assert got.status_code == sent.status_code == status
    assert "Testa" not in got.text + sent.text
    assert (await _stored(db, pid))["patient_type"] == "oncology"


async def test_a_foreign_origin_is_refused(record):
    db, pid = record
    async with _client(db, OWNER) as client:
        resp = await client.post(
            URL,
            json={"patient_id": pid, "patient_type": "general"},
            headers={"origin": "https://evil.example.test"},
        )
    assert resp.status_code in (401, 403)
    assert (await _stored(db, pid))["patient_type"] == "oncology"


def test_the_form_and_the_lock_name_the_same_fields():
    from oncofiles.tools.patient import CONTEXT_IDENTITY_FIELDS

    assert set(patient_details.FIELDS) == CONTEXT_IDENTITY_FIELDS
    for path in (SRC / "tools").rglob("*.py"):
        assert "patient_details" not in path.read_text(), path


def test_card_texts_and_demo():
    html = (SRC / "dashboard.html").read_text()
    js = (SRC / "dashboard.js").read_text()
    for text in (
        "Údaje o pacientovi",
        "Patient details",
        "Podľa týchto údajov kontrolujeme dokumenty. AI asistent ich meniť nemôže.",
        "We check documents against these details. An AI assistant cannot change them.",
        "Opravte ich aj tam, podľa neho zaraďujeme dokumenty.",
        "Correct them there too, we file documents by it.",
    ):
        assert text in html
    blocked = js[js.index("var DEMO_BLOCKED_ACTIONS") :][:4000]
    assert re.search(r"savePatientDetails:\s*1", blocked)
    block = js[
        js.index("function renderDetailsCard") : js.index("#1557: whose record this is (the")
    ]
    assert "innerHTML" not in block
    # read through the one helper that also answers the demo
    assert "apiFetch('/api/patient-details')" in block
    from oncofiles import demo_dashboard

    demo = demo_dashboard.build([], "test")["patient_details"]
    assert set(patient_details.FIELDS) <= set(demo)
