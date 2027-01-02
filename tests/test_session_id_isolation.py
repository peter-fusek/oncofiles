"""Two callers sending the same ``Mcp-Session-Id`` each see only their own patient.

The server runs stateless (``stateless_http=True``): the patient of a call comes
from the caller's own credential on every request, never from a session id a
client sends. Two app keys (read-only) bound to two different patients share
one session id header; each call of a patient-scoped read tool (``whoami``,
``list_documents``) must answer with that caller's patient and documents only,
also when the calls interleave and run concurrently. The real streamable-http
stack is served by uvicorn on loopback.

Synthetic patients, documents and dates only.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
from contextlib import asynccontextmanager
from datetime import date

import httpx
import pytest

from oncofiles import builder_keys
from oncofiles.database import Database
from oncofiles.models import Patient
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OPERATOR_TOKEN = "synthetic-operator-token-session"
OWNER = "owner-session@example.test"
OTHER_UUID = "00000000-0000-4000-8000-00000000f00d"
_ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
async def live_server(db: Database, monkeypatch):
    import uvicorn
    from fastmcp.server.auth.auth import ClientRegistrationOptions

    from oncofiles import server
    from oncofiles.persistent_oauth import PersistentOAuthProvider

    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    provider = PersistentOAuthProvider(
        bearer_token=OPERATOR_TOKEN,
        base_url="http://127.0.0.1",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    )
    provider.set_db(db)

    @asynccontextmanager
    async def test_lifespan(_server):
        yield {"db": db, "files": None, "gdrive": None, "gmail": None, "calendar": None}

    monkeypatch.setattr(server.mcp, "auth", provider)
    monkeypatch.setattr(server.mcp, "_lifespan", test_lifespan)
    app = server.mcp.http_app(transport="streamable-http", stateless_http=True)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="warning"))
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(500):
        if srv.started:
            break
        await asyncio.sleep(0.01)
    assert srv.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


async def _app_key(db: Database, pid: str) -> str:
    patient = (await db.get_patient(pid)).model_copy(update={"caregiver_email": OWNER})
    await db.db.execute(
        "UPDATE patients SET caregiver_email = ? WHERE patient_id = ?", (OWNER, pid)
    )
    await db.db.commit()
    res = await builder_keys.create(db, patient=patient, owner_email=OWNER)
    assert res["ok"], res
    return res["key"]


@pytest.fixture
async def two_patients(db: Database, monkeypatch) -> dict:
    monkeypatch.setenv("BUILDER_KEYS_ENABLED", "true")
    monkeypatch.setenv("BUILDER_KEY_SECRET", "synthetic-session-isolation-key")
    await db.insert_patient(
        Patient(patient_id=OTHER_UUID, slug="other-session", display_name="Other Session")
    )
    mine = await db.insert_document(
        make_doc(
            file_id="file_session_a",
            filename="20270311_JanaTestova_Lab_Labs_BloodCount.pdf",
            original_filename="session-a.pdf",
            document_date=date(2027, 3, 11),
        ),
        patient_id=PRIMARY_TEST_UUID,
    )
    theirs = await db.insert_document(
        make_doc(
            file_id="file_session_b",
            filename="20270412_OtherSession_Lab_Labs_Chemistry.pdf",
            original_filename="session-b.pdf",
            document_date=date(2027, 4, 12),
        ),
        patient_id=OTHER_UUID,
    )
    return {
        "a": {
            "token": await _app_key(db, PRIMARY_TEST_UUID),
            "slug": (await db.get_patient(PRIMARY_TEST_UUID)).slug,
            "doc": mine.id,
        },
        "b": {
            "token": await _app_key(db, OTHER_UUID),
            "slug": "other-session",
            "doc": theirs.id,
        },
    }


def _payload(response: httpx.Response) -> dict:
    assert response.status_code == 200, (response.status_code, response.text[:200])
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = data[-1]
    result = json.loads(text)["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


async def _call(http, base, token, session_id, name, args=None) -> dict:
    body = {
        "jsonrpc": "2.0",
        "id": secrets.randbelow(10_000),
        "method": "tools/call",
        "params": {"name": name, "arguments": args or {}},
    }
    headers = {**_ACCEPT, "Authorization": f"Bearer {token}", "Mcp-Session-Id": session_id}
    return _payload(await http.post(f"{base}/mcp", json=body, headers=headers))


def _doc_ids(listing: dict) -> set[int]:
    return {d["id"] for d in listing["documents"]}


async def test_shared_session_id_never_mixes_two_patients(live_server, two_patients):
    session_id = f"shared-{secrets.token_hex(8)}"
    a, b = two_patients["a"], two_patients["b"]
    async with httpx.AsyncClient(timeout=30) as http:
        # Interleaved, one after another: A, B, A, B.
        for _ in range(2):
            for me, other in ((a, b), (b, a)):
                who = await _call(http, live_server, me["token"], session_id, "whoami")
                assert who["bound_patient"]["slug"] == me["slug"], who
                assert [p["slug"] for p in who["patients"]] == [me["slug"]], who
                listing = await _call(http, live_server, me["token"], session_id, "list_documents")
                assert _doc_ids(listing) == {me["doc"]}, listing
                assert other["doc"] not in _doc_ids(listing)

        # Concurrent calls with the same session id.
        calls = [
            _call(http, live_server, me["token"], session_id, "list_documents")
            for me in (a, b, a, b, a, b)
        ]
        results = await asyncio.gather(*calls)
    for me, listing in zip((a, b, a, b, a, b), results, strict=True):
        assert _doc_ids(listing) == {me["doc"]}, listing
