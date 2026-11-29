"""#1052 delivery ledger on operator /readiness: counts and oldest age per stage.

Synthetic patients, invented file names and 2027+ instants only.
"""

from __future__ import annotations

import ast
import inspect
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from oncofiles import delivery_ledger, memory_ceiling
from oncofiles.database import Database
from oncofiles.tools import curated
from tests.test_one_scheduler_per_process import OPERATOR_TOKEN, _request

A = "aaaa1052-0000-4000-8000-00000000000a"
B = "bbbb1052-0000-4000-8000-00000000000b"
C = "cccc1052-0000-4000-8000-00000000000c"
NOW = datetime(2031, 10, 17, 13, 47, 0, tzinfo=UTC)
FILE_NAME = "Synthetic_Secret_Report_1052.pdf"
CARER = "carer-1052@example.test"


def _ts(**delta) -> str:
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    delivery_ledger._reset_for_tests()
    for env in ("LEDGER_ALERT_RECEIVED_S", "LEDGER_ALERT_HOLDING_S", "LEDGER_ALERT_INBOX_S"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(curated, "probe_stats", lambda: {})
    monkeypatch.setattr(curated, "inbox_snapshot", lambda pid: [])
    yield
    delivery_ledger._reset_for_tests()


async def _patient(db: Database, pid: str, slug: str) -> None:
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (pid, slug, "Synthetic " + slug, CARER),
    )


async def _job(db: Database, pid: str, state: str, created: str, updated: str | None = None):
    await db.db.execute(
        "INSERT INTO inbound_jobs (job_uuid, patient_id, token_hash, message_id_hash, "
        "sender_hash, payload_enc, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            str(uuid.uuid4()),
            pid,
            "tok-" + pid[:4],
            uuid.uuid4().hex,
            "snd",
            "enc",
            state,
            created,
            updated or created,
        ),
    )


async def _held(db: Database, pid: str, created: str, holding: dict) -> None:
    await db.db.execute(
        "INSERT INTO documents (patient_id, file_id, filename, original_filename, "
        "structured_metadata, created_at) VALUES (?,?,?,?,?,?)",
        (
            pid,
            f"holding:{uuid.uuid4()}",
            FILE_NAME,
            FILE_NAME,
            json.dumps({"holding": holding}),
            created,
        ),
    )


async def _quarantine(db: Database, pid: str, state: str, received: str) -> None:
    await db.db.execute(
        "INSERT INTO inbound_quarantine (patient_id, item_uuid, source_hash, sender_hash, "
        "sender_enc, files_enc, refusal_reason, file_count, total_bytes, state, received_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            pid,
            str(uuid.uuid4()),
            uuid.uuid4().hex,
            "s",
            "e",
            "f",
            "unknown_sender",
            1,
            10,
            state,
            received,
        ),
    )


@pytest.fixture
async def seeded(db: Database) -> Database:
    for pid, slug in ((A, "ledger-anna"), (B, "ledger-boris"), (C, "ledger-cyril")):
        await _patient(db, pid, slug)
    # patient A: three jobs in flight, one recent failure; the old failure and done rows are ignored
    await _job(db, A, "pending", _ts(hours=3))
    await _job(db, A, "pending", _ts(minutes=10))
    await _job(db, A, "processing", _ts(minutes=5))
    await _job(db, A, "failed", _ts(days=3), _ts(days=2))
    await _job(db, A, "failed", _ts(days=12), _ts(days=10))
    await _job(db, A, "done", _ts(days=1))
    # A: trial with Drive connected 30 h ago; two held rows not moved, one moved
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at, "
        "drive_connected_at) VALUES (?,?,?,?,?)",
        (A, "sh-a", "welcome", _ts(days=-20), _ts(hours=30)),
    )
    await _held(db, A, _ts(days=2), {"extract": "done"})
    await _held(db, A, _ts(hours=40), {"extract": "done", "move_error": "listing_failed"})
    await _held(db, A, _ts(days=3), {"moved_to_drive": {"drive_id": "d1", "via": "copied"}})
    # B: held without Drive (expected to wait: no alert), quarantine pending + rejected
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?,?,?,?)",
        (B, "sh-b", "welcome", _ts(days=-20)),
    )
    await _held(db, B, _ts(days=5), {"extract": "pending"})
    await _quarantine(db, B, "pending", _ts(hours=6))
    await _quarantine(db, B, "rejected", _ts(days=8))
    await db.db.commit()
    return db


async def test_counts_and_ages_per_stage(seeded):
    out = await delivery_ledger.build(seeded, now=NOW)
    a, b = out["patients"]["aaaa1052"], out["patients"]["bbbb1052"]
    assert a["received"] == {"count": 3, "oldest_age_s": 3 * 3600}
    assert a["failed"] == {"inbound_recent": 1, "holding_move_error": 1}
    assert a["stored_locally"]["holding"] == {"count": 2, "oldest_age_s": 48 * 3600}
    # waiting for the mover since the later of row and connection (30 h)
    assert a["stored_locally"]["holding_awaiting_move"] == {"count": 2, "oldest_age_s": 30 * 3600}
    assert a["stored_locally"]["quarantine_pending"]["count"] == 0
    assert b["stored_locally"]["holding"] == {"count": 1, "oldest_age_s": 5 * 86400}
    assert b["stored_locally"]["holding_awaiting_move"]["count"] == 0
    assert b["stored_locally"]["quarantine_pending"] == {"count": 1, "oldest_age_s": 6 * 3600}
    assert b["received"]["count"] == 0
    assert "cccc1052" not in out["patients"]  # nothing in flight
    assert out["errors"] == []
    assert "filed_not_indexed" in out["notes"]


async def test_drive_inbox_from_the_probe_counters(seeded, monkeypatch):
    monkeypatch.setattr(curated, "probe_stats", lambda: {C: {"pending_inbox_count": 3}})
    snapshot = [
        {"id": "x1", "name": FILE_NAME, "modified": _ts(hours=30), "review": True},
        {"id": "x2", "name": FILE_NAME, "modified": _ts(hours=26), "review": False},
        {"id": "x3", "name": FILE_NAME, "modified": _ts(hours=1), "review": False},
    ]
    monkeypatch.setattr(curated, "inbox_snapshot", lambda pid: snapshot if pid == C else [])
    out = await delivery_ledger.build(seeded, now=NOW)
    inbox = out["patients"]["cccc1052"]["drive_inbox"]
    # a file held for review is waiting for a person: counted, not aged
    assert inbox == {"count": 3, "awaiting_review": 1, "oldest_age_s": 26 * 3600}


async def test_age_alerts_use_the_bounds(seeded, monkeypatch):
    monkeypatch.setattr(curated, "probe_stats", lambda: {C: {"pending_inbox_count": 1}})
    monkeypatch.setattr(
        curated,
        "inbox_snapshot",
        lambda pid: [{"id": "x", "modified": _ts(hours=25), "review": False}] if pid == C else [],
    )
    out = await delivery_ledger.build(seeded, now=NOW)
    got = {(x["patient"], x["stage"]) for x in out["alerts"]}
    assert got == {
        ("aaaa1052", "received"),  # 3 h > 2 h
        ("aaaa1052", "holding_awaiting_move"),  # 30 h > 24 h
        ("cccc1052", "drive_inbox"),  # 25 h > 24 h
    }
    # B's held file (5 days, no Drive) and its pending quarantine never alert
    assert not any(x["patient"] == "bbbb1052" for x in out["alerts"])
    assert out["bounds_s"] == delivery_ledger.DEFAULT_BOUNDS_S


async def test_bounds_come_from_the_env(seeded, monkeypatch):
    monkeypatch.setenv("LEDGER_ALERT_RECEIVED_S", str(4 * 3600))
    monkeypatch.setenv("LEDGER_ALERT_HOLDING_S", "not-a-number")
    monkeypatch.setenv("LEDGER_ALERT_INBOX_S", "-5")
    assert delivery_ledger.bounds() == {
        "received": 4 * 3600,
        "holding_awaiting_move": delivery_ledger.DEFAULT_BOUNDS_S["holding_awaiting_move"],
        "drive_inbox": delivery_ledger.DEFAULT_BOUNDS_S["drive_inbox"],
    }
    out = await delivery_ledger.build(seeded, now=NOW)
    assert ("aaaa1052", "received") not in {(x["patient"], x["stage"]) for x in out["alerts"]}


async def test_no_pii_in_the_output(seeded):
    text = json.dumps(await delivery_ledger.build(seeded, now=NOW))
    for needle in (A, B, FILE_NAME, CARER, "@", "ledger-anna", "Synthetic", "tok-", "holding:"):
        assert needle not in text, needle


async def test_a_failing_source_is_a_code_not_a_failure(seeded, monkeypatch):
    real = delivery_ledger._rows

    async def flaky(db, sql, params=()):
        if "inbound_quarantine" in sql:
            raise RuntimeError("synthetic")
        return await real(db, sql, params)

    monkeypatch.setattr(delivery_ledger, "_rows", flaky)
    out = await delivery_ledger.build(seeded, now=NOW)
    assert out["errors"] == ["quarantine:RuntimeError"]
    assert out["patients"]["aaaa1052"]["received"]["count"] == 3


async def test_cached_for_sixty_seconds(seeded, monkeypatch):
    calls = []
    real = delivery_ledger.build

    async def counting(db, **kw):
        calls.append(1)
        return await real(db, **kw)

    monkeypatch.setattr(delivery_ledger, "build", counting)
    first = await delivery_ledger.ledger(seeded)
    second = await delivery_ledger.ledger(seeded)
    assert first is second and len(calls) == 1
    delivery_ledger._cache["at"] -= delivery_ledger.CACHE_TTL_S + 1
    await delivery_ledger.ledger(seeded)
    assert len(calls) == 2


def test_sources_are_read_sequentially():
    """Single DB connection: never gather, never a worker thread."""
    tree = ast.parse(inspect.getsource(delivery_ledger))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"gather", "to_thread", "run_in_executor", "create_task"}


# ── surfaces: operator /readiness only ────────────────────────────────


async def test_operator_readiness_carries_the_ledger(monkeypatch):
    import oncofiles.server as server

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    stub = {"patients": {"aaaa1052": {}}, "alerts": [], "errors": []}

    async def fake(db):
        return stub

    monkeypatch.setattr(delivery_ledger, "ledger", fake)
    request, _db = _request(operator=True)
    body = json.loads((await server.readiness(request)).body)
    assert body["delivery_ledger"] == stub


async def test_public_readiness_and_health_never_carry_it(monkeypatch):
    import oncofiles.server as server

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)

    async def forbidden(db):
        raise AssertionError("the ledger must not be built here")

    monkeypatch.setattr(delivery_ledger, "ledger", forbidden)
    monkeypatch.setattr(delivery_ledger, "build", forbidden)
    request, _db = _request(operator=False)
    body = json.loads((await server.readiness(request)).body)
    assert "delivery_ledger" not in body
    monkeypatch.setattr(curated, "run_active", lambda: False)
    # a real RSS reading over the ceiling would make /health stop the process
    monkeypatch.setattr(server, "get_rss_mb", lambda: 100.0)
    monkeypatch.setattr(memory_ceiling, "check", lambda rss, sem=None: "ok")
    health = json.loads((await server.health(request)).body)
    assert "delivery_ledger" not in health
    assert "delivery_ledger" not in inspect.getsource(server.health)
