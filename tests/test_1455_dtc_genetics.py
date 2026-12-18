"""Direct-to-consumer genetics: storage + import (#1455, #1456, epic #1454).

Synthetic captures only: invented provider codes (TST_*), invented titles,
dates in 2027. No real capture is ever read.
"""

from __future__ import annotations

import ast
import json
import logging
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from oncofiles import dtc_genetics, server
from oncofiles.database import Database
from tests.helpers import PRIMARY_TEST_UUID

OWNER = "owner-dtc@example.test"
STRANGER = "stranger-dtc@example.test"
ADMIN = "admin-dtc@example.test"
A = PRIMARY_TEST_UUID
B = "00000000-0000-4000-8000-0000000014a5"
NOW = datetime.fromisoformat("2027-06-01T12:00:00+00:00")

FAR_FUTURE = "2031-01-01" + "T" + "00:00Z"

LIST_TEXT = "\n".join(
    [
        "Zdravie",
        "Invented alpha marker",
        "Variant not found",
        "",
        "Invented beta marker",
        "Variant found",
        "Vlastnosti",
        "Invented gamma marker",
        "Slightly different printed status",
        "Invented twin marker",
        "Variant found",
        "Invented twin marker",
        "Variant not found",
    ]
)


def _capture(results=None, *, captured_at="2027-03-01T10:00:00Z", list_text=LIST_TEXT, **extra):
    if results is None:
        results = {
            "TST_ALPHA": _result("Zdravie/Invented group", "Zdravie\nInvented alpha marker\nrs0"),
            "TST_BETA": _result("Zdravie", "Invented beta marker\nGenotype AG"),
            "TST_GAMMA": _result("Vlastnosti/Sub", "Invented gamma marker"),
            "TST_TWIN": _result("Unknown segment", "Invented twin marker"),
            "TST_NONE": _result(None, "Nothing printed on the list"),
        }
    body = {
        "format": dtc_genetics.FORMAT,
        "provider": "dnaera",
        "captured_at": captured_at,
        "source": "synthetic capture",
        "list_text": list_text,
        "result_links": len(results),
        "results": results,
        **extra,
    }
    return json.dumps(body).encode()


def _result(path, main, *, ok=True, tabs=None):
    parts = {"main": main, **(tabs or {})}
    return {"path_category": path, "ok": ok, "parts": parts}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("HOLDING_STORE_SECRET", "synthetic-holding-secret-dtc")
    monkeypatch.setenv("DTC_GENETICS_ENABLED", "true")
    monkeypatch.setenv("DTC_GENETICS_ALLOWED_PATIENTS", "dtc-a")
    monkeypatch.setattr(dtc_genetics, "_now", lambda: NOW)


@pytest.fixture
async def gdb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = ? WHERE patient_id = ?",
        ("dtc-a", "Ada Invented", OWNER, A),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (B, "dtc-b", "Bo Invented", OWNER),
    )
    await db.db.commit()
    return db


async def _rows(db, table, pid=A):
    async with db.db.execute(
        f"SELECT * FROM {table} WHERE patient_id = ? ORDER BY id", (pid,)
    ) as c:
        return [dict(r) for r in await c.fetchall()]


# ── switch + allowlist ───────────────────────────────────────────────────


def test_off_unless_switch_and_secret(monkeypatch):
    assert dtc_genetics.enabled()
    monkeypatch.setenv("DTC_GENETICS_ENABLED", "TRUE")
    assert not dtc_genetics.enabled()
    monkeypatch.setenv("DTC_GENETICS_ENABLED", "true")
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    assert dtc_genetics.missing_settings() == ["HOLDING_STORE_SECRET"]


async def test_allowlist_by_slug(gdb, monkeypatch):
    assert await dtc_genetics.patient_allowed(gdb, A)
    assert not await dtc_genetics.patient_allowed(gdb, B)
    monkeypatch.setenv("DTC_GENETICS_ALLOWED_PATIENTS", "")
    assert not await dtc_genetics.patient_allowed(gdb, A)


# ── parse ────────────────────────────────────────────────────────────────


def test_parse_maps_title_status_and_category():
    parsed = dtc_genetics.parse_capture(_capture())
    by = {r["provider_code"]: r for r in parsed.results}
    assert parsed.provider == "dnaera" and parsed.captured_at == "2027-03-01T10:00:00Z"
    # the heading "Zdravie" is on both pages but has no status under it
    assert by["TST_ALPHA"]["title_printed"] == "Invented alpha marker"
    assert by["TST_ALPHA"]["status"] == "variant_not_found"
    assert by["TST_ALPHA"]["category"] == "health_risk"
    assert by["TST_BETA"]["status_printed"] == "Variant found"
    assert by["TST_BETA"]["status"] == "variant_found"
    gamma = by["TST_GAMMA"]
    assert gamma["status_printed"] == "Slightly different printed status"
    assert gamma["status"] == "other" and gamma["category"] == "traits"
    twin = by["TST_TWIN"]  # printed twice on the list: no status
    assert twin["title_printed"] == "Invented twin marker"
    assert twin["status_printed"] is None and twin["status"] == "other"
    assert twin["category"] == "other"
    none = by["TST_NONE"]
    assert none["title_printed"] is None and none["status"] == "other"
    assert none["category"] == "other" and none["category_path"] is None
    assert parsed.counts == {
        "results": 5,
        "not_ok": 0,
        "without_title": 1,
        "without_status": 2,
        "status_other": 3,
    }


def test_status_match_is_whole_and_case_insensitive():
    assert dtc_genetics.status_for("VARIANT  FOUND") == "variant_found"
    assert dtc_genetics.status_for("Variant found (likely)") == "other"
    assert dtc_genetics.status_for(None) == "other"
    assert dtc_genetics.category_for("Zdravotné rizika/x") == "health_risk"
    assert dtc_genetics.category_for("farmakogenetika") == "drug_response"


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"not json", "invalid_json"),
        (b'{"format": "a", "format": "b"}', "duplicate_key"),
        (b'{"x": NaN}', "non_finite_number"),
        (b"[]", "not_an_object"),
        (b"[" * 200_000 + b"]" * 200_000, "invalid_json"),
        (b"\xff\xfe", "invalid_json"),
    ],
)
def test_strict_json(raw, code):
    with pytest.raises(dtc_genetics.CaptureError) as exc:
        dtc_genetics.parse_capture(raw)
    assert exc.value.code == code


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"format": "other.v1"}, "unknown_format"),
        ({"provider": "elsewhere"}, "unknown_provider"),
        ({"captured_at": "2027-03-01T10:00:00"}, "bad_captured_at"),
        ({"captured_at": FAR_FUTURE}, "bad_captured_at"),
        ({"surprise": 1}, "unknown_field"),
        ({"results": {}}, "no_results"),
        ({"results": {"lower_case": _result(None, "x")}}, "bad_provider_code"),
        ({"results": {"TST_X": {"parts": {}, "extra": 1}}}, "bad_result"),
        ({"results": {"TST_X": _result(None, "x", tabs={"other": "y"})}}, "bad_part"),
        ({"result_links": -1}, "bad_result_links"),
        ({"list_text": None}, "bad_list_text"),
    ],
)
def test_shape_refusals(change, code):
    body = json.loads(_capture())
    body.update(change)
    with pytest.raises(dtc_genetics.CaptureError) as exc:
        dtc_genetics.parse_capture(json.dumps(body).encode())
    assert exc.value.code == code


def test_caps(monkeypatch):
    monkeypatch.setattr(dtc_genetics, "MAX_RESULTS", 2)
    with pytest.raises(dtc_genetics.CaptureError) as exc:
        dtc_genetics.parse_capture(_capture())
    assert exc.value.code == "too_many_results"
    monkeypatch.setattr(dtc_genetics, "MAX_RESULTS", 100)
    monkeypatch.setattr(dtc_genetics, "PART_MAX_CHARS", 10)
    with pytest.raises(dtc_genetics.CaptureError) as exc:
        dtc_genetics.parse_capture(_capture())
    assert exc.value.code == "string_too_long"
    monkeypatch.setattr(dtc_genetics, "UPLOAD_MAX_BYTES", 10)
    with pytest.raises(dtc_genetics.CaptureError) as exc:
        dtc_genetics.parse_capture(_capture())
    assert exc.value.code == "body_too_large"


# ── import: store, diff, idempotency ─────────────────────────────────────


async def test_import_stores_sealed_snapshot_and_results(gdb):
    raw = _capture()
    result = await dtc_genetics.import_capture(gdb, A, raw, email=OWNER)
    assert result["ok"] and result["code"] == "imported"
    assert result["new"] == 5 and result["missing"] == 0
    snaps = await _rows(gdb, "genetic_test_snapshots")
    assert len(snaps) == 1
    assert snaps[0]["result_count"] == 5
    # the payload is sealed: no clear text of the capture in any column
    assert b"Genotype" not in bytes(snaps[0]["payload_enc"])
    preds = await _rows(gdb, "genetic_predispositions")
    assert {p["provider_code"] for p in preds} == {
        "TST_ALPHA", "TST_BETA", "TST_GAMMA", "TST_TWIN", "TST_NONE"
    }  # fmt: skip
    assert all(p["first_seen_snapshot_id"] == snaps[0]["id"] for p in preds)
    for p in preds:
        assert "rs0" not in json.dumps(p) and "AG" not in str(p.get("title_printed"))
    history = await _rows(gdb, "genetic_predisposition_history")
    assert {h["change"] for h in history} == {"new"}
    # the audit row carries counts only
    async with gdb.db.execute(
        "SELECT output_summary FROM activity_log WHERE tool_name = 'dtc_genetics_import'"
    ) as c:
        summary = (await c.fetchone())[0]
    assert "Invented" not in summary and "TST_" not in summary


async def test_same_bytes_are_a_no_op(gdb):
    raw = _capture()
    await dtc_genetics.import_capture(gdb, A, raw)
    again = await dtc_genetics.import_capture(gdb, A, raw)
    assert again["ok"] and again["code"] == "already_imported"
    assert len(await _rows(gdb, "genetic_test_snapshots")) == 1
    assert len(await _rows(gdb, "genetic_predisposition_history")) == 5


async def test_new_snapshot_diffs_and_keeps_missing_rows(gdb):
    await dtc_genetics.import_capture(gdb, A, _capture())
    later = {
        "TST_ALPHA": _result("Zdravie/Invented group", "Zdravie\nInvented alpha marker"),
        "TST_BETA": _result("Zdravie", "Invented beta marker"),
        "TST_NEW": _result("Vlastnosti", "Invented gamma marker"),
    }
    changed_list = LIST_TEXT.replace(
        "Invented beta marker\nVariant found", "Invented beta marker\nVariant not found"
    )
    result = await dtc_genetics.import_capture(
        gdb, A, _capture(later, captured_at="2027-05-01T10:00:00Z", list_text=changed_list)
    )
    assert result["new"] == 1 and result["changed"] == 1
    assert result["unchanged"] == 1 and result["missing"] == 3
    preds = {p["provider_code"]: p for p in await _rows(gdb, "genetic_predispositions")}
    assert len(preds) == 6 and all(p["deleted_at"] is None for p in preds.values())
    beta = preds["TST_BETA"]
    assert beta["status"] == "variant_not_found" and beta["version"] == 2
    assert preds["TST_ALPHA"]["version"] == 1
    second = result["snapshot_id"]
    assert preds["TST_ALPHA"]["last_seen_snapshot_id"] == second
    assert preds["TST_GAMMA"]["last_seen_snapshot_id"] != second
    history = await _rows(gdb, "genetic_predisposition_history")
    beta_change = [h for h in history if h["predisposition_id"] == beta["id"]][-1]
    assert beta_change["change"] == "changed"
    assert json.loads(beta_change["changed_fields_json"]) == ["status_printed", "status"]
    overview = await dtc_genetics.overview(gdb, A)
    assert overview["results"] == 6 and overview["snapshots"] == 2
    assert overview["last_snapshot"]["captured_at"] == "2027-05-01T10:00:00Z"
    assert "TST_" not in json.dumps(overview) and "Invented" not in json.dumps(overview)


async def test_older_capture_is_refused(gdb):
    await dtc_genetics.import_capture(gdb, A, _capture(captured_at="2027-05-01T10:00:00Z"))
    older = await dtc_genetics.import_capture(gdb, A, _capture(captured_at="2027-04-01T10:00:00Z"))
    assert older == {"ok": False, "code": "older_than_latest"}


async def test_failed_store_rolls_everything_back(gdb, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(type(gdb), "_dtc_history", boom)
    with pytest.raises(RuntimeError):
        await dtc_genetics.import_capture(gdb, A, _capture())
    assert await _rows(gdb, "genetic_test_snapshots") == []
    assert await _rows(gdb, "genetic_predispositions") == []


async def test_refused_capture_logs_only_a_code(gdb, caplog):
    caplog.set_level(logging.INFO, logger="oncofiles.dtc_genetics")
    result = await dtc_genetics.import_capture(gdb, A, b'{"format": "x"}')
    assert result == {"ok": False, "code": "unknown_format"}
    await dtc_genetics.import_capture(gdb, A, _capture())
    for record in caplog.records:
        text = record.getMessage()
        assert "Invented" not in text and "TST_" not in text and "synthetic" not in text


# ── encryption ───────────────────────────────────────────────────────────


def test_payload_round_trip_and_aad_binding(monkeypatch):
    raw = _capture()
    blob = dtc_genetics.seal_payload(raw, A, "row-1")
    assert dtc_genetics.open_payload(blob, A, "row-1") == raw
    assert dtc_genetics.open_payload(blob, B, "row-1") is None  # another patient
    assert dtc_genetics.open_payload(blob, A, "row-2") is None  # another row
    monkeypatch.setenv("HOLDING_STORE_SECRET", "another-synthetic-secret")
    assert dtc_genetics.open_payload(blob, A, "row-1") is None


def test_key_derives_from_the_holding_secret_not_the_bearer(monkeypatch):
    from oncofiles import secrets_keys

    key = secrets_keys.dtc_genetics_payload_key()
    assert len(key) == 32 and key != secrets_keys.withings_token_key()
    monkeypatch.setenv("HOLDING_STORE_SECRET", "another-synthetic-secret")
    assert secrets_keys.dtc_genetics_payload_key() != key
    assert not any("dtc" in k.name for k in secrets_keys.BEARER_DERIVED_KEYS)


# ── never a model ────────────────────────────────────────────────────────


def test_module_imports_no_model_client():
    src = Path(dtc_genetics.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    forbidden = ("llm", "enhance", "anthropic", "doc_analysis", "chat", "llm_input", "extract")
    assert not [m for m in imported if any(f in m for f in forbidden)], imported
    assert "insert_document" not in src


async def test_no_documents_row_is_created(gdb):
    async with gdb.db.execute("SELECT COUNT(*) FROM documents") as c:
        before = (await c.fetchone())[0]
    await dtc_genetics.import_capture(gdb, A, _capture())
    async with gdb.db.execute("SELECT COUNT(*) FROM documents") as c:
        assert (await c.fetchone())[0] == before


# ── data rights ──────────────────────────────────────────────────────────


def test_tables_are_classified():
    from oncofiles import data_rights, store_map

    for table in (
        "genetic_test_snapshots",
        "genetic_predispositions",
        "genetic_predisposition_history",
    ):
        assert data_rights.rule_for(table).export
        assert table in store_map.TABLES
    assert data_rights.rule_for("genetic_test_snapshots").decoder == "dtc_genetics"
    assert data_rights.is_secret_column("payload_enc")
    assert data_rights.is_secret_column("created_by_hash")
    order = [r.table for r in data_rights.REGISTRY]
    assert (
        order.index("genetic_predisposition_history")
        < order.index("genetic_predispositions")
        < order.index("genetic_test_snapshots")
    )


async def test_export_decrypts_the_payload(gdb):
    raw = _capture()
    await dtc_genetics.import_capture(gdb, A, raw)
    snap = (await _rows(gdb, "genetic_test_snapshots"))[0]
    out = dtc_genetics.export_row(snap, A)
    assert out["payload"] == json.loads(raw)
    assert "payload_enc" not in out and "row_uuid" not in out
    broken = dtc_genetics.export_row({**snap, "row_uuid": "other"}, A)
    assert broken["payload"] is None and broken["payload_unreadable"]


async def test_full_export_holds_the_decrypted_capture(gdb):
    import io
    import zipfile

    from oncofiles import data_rights

    await dtc_genetics.import_capture(gdb, A, _capture())
    raw = b"".join([c async for c in data_rights.export_stream(gdb, A)])
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        snap_file = next(n for n in zf.namelist() if "genetic_test_snapshots" in n)
        line = json.loads(zf.read(snap_file).decode().splitlines()[0])
        preds = [n for n in zf.namelist() if n.endswith("genetic_predispositions.jsonl")]
        assert preds
    assert line["payload"]["results"]["TST_ALPHA"]["parts"]["main"].endswith("rs0")
    assert "payload_enc" not in line and "created_by_hash" not in line


async def test_erasure_removes_only_this_patients_rows(gdb):
    from oncofiles import patient_erasure

    await dtc_genetics.import_capture(gdb, A, _capture())
    await dtc_genetics.import_capture(gdb, B, _capture())
    removed = await gdb.db._execute(patient_erasure._delete_rows_sync, gdb.db._conn, A)
    assert removed["genetic_test_snapshots"] == 1
    assert removed["genetic_predispositions"] == 5
    assert removed["genetic_predisposition_history"] == 5
    for table in (
        "genetic_test_snapshots",
        "genetic_predispositions",
        "genetic_predisposition_history",
    ):
        assert await _rows(gdb, table, A) == []
        assert await _rows(gdb, table, B)


# ── routes ───────────────────────────────────────────────────────────────


def _request(db, path, *, method="GET", query=b"", body=b"", headers=None):
    app = MagicMock()
    app.state.fastmcp_server._lifespan_result = {"db": db}
    h = {"content-type": "application/json", "content-length": str(len(body)), **(headers or {})}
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
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


async def _as(email, route, request, *, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
        patch.object(server, "_dashboard_session_token", return_value="session:x"),
    ):
        return await route(request)


def _import_req(db, slug="dtc-a", body=None, headers=None):
    return _request(
        db,
        "/api/genetics/import",
        method="POST",
        query=f"patient_id={slug}".encode(),
        body=_capture() if body is None else body,
        headers=headers,
    )


async def test_routes_are_404_when_off(gdb, monkeypatch):
    monkeypatch.setenv("DTC_GENETICS_ENABLED", "false")
    for route, req in (
        (server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-a")),
        (server.api_genetics_import, _import_req(gdb)),
    ):
        with pytest.raises(HTTPException) as exc:
            await route(req)
        assert exc.value.status_code == 404


async def test_unlisted_patient_gets_the_unknown_path_404(gdb):
    with pytest.raises(HTTPException) as exc:
        await _as(
            OWNER, server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-b")
        )
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await _as(OWNER, server.api_genetics_import, _import_req(gdb, "dtc-b"))
    assert exc.value.status_code == 404
    assert await _rows(gdb, "genetic_test_snapshots", B) == []


async def test_import_route_and_overview_for_the_owner(gdb):
    resp = await _as(OWNER, server.api_genetics_import, _import_req(gdb))
    data = json.loads(resp.body)
    assert resp.status_code == 200 and data["code"] == "imported" and data["new"] == 5
    assert resp.headers["cache-control"] == "no-store"
    again = await _as(OWNER, server.api_genetics_import, _import_req(gdb))
    assert json.loads(again.body)["code"] == "already_imported"
    ov = await _as(
        OWNER, server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-a")
    )
    body = json.loads(ov.body)
    assert ov.status_code == 200 and ov.headers["cache-control"] == "no-store"
    assert body["results"] == 5 and body["by_status"]["variant_found"] == 1
    assert body["by_category"]["health_risk"]["variant_not_found"] == 1
    # #1459: the owner's answer carries the card's items (printed fields),
    # never the sealed capture's text (rsIDs, genotypes)
    assert body["items"] and "rs0" not in ov.body.decode() and "Genotype" not in ov.body.decode()


async def test_import_route_refusals(gdb):
    bad = await _as(OWNER, server.api_genetics_import, _import_req(gdb, body=b'{"a": 1, "a": 2}'))
    assert bad.status_code == 400 and json.loads(bad.body) == {"error": "duplicate_key"}
    empty = await _as(OWNER, server.api_genetics_import, _import_req(gdb, body=b""))
    assert empty.status_code == 400
    with patch.object(dtc_genetics, "UPLOAD_MAX_BYTES", 10):
        big = await _as(OWNER, server.api_genetics_import, _import_req(gdb))
    assert big.status_code == 413
    cross = await _as(
        OWNER,
        server.api_genetics_import,
        _import_req(
            gdb, headers={"origin": "https://elsewhere.example", "sec-fetch-site": "cross-site"}
        ),
    )
    assert cross.status_code == 403
    assert await _rows(gdb, "genetic_test_snapshots") == []


async def test_foreign_admin_and_operator_are_refused(gdb):
    foreign = await _as(STRANGER, server.api_genetics_import, _import_req(gdb))
    assert foreign.status_code == 404
    foreign_get = await _as(
        STRANGER, server.api_genetics, _request(gdb, "/api/genetics", query=b"patient_id=dtc-a")
    )
    assert foreign_get.status_code == 404
    admin = await _as(ADMIN, server.api_genetics_import, _import_req(gdb), admin=True)
    assert admin.status_code == 403
    admin_get = await _as(
        ADMIN,
        server.api_genetics,
        _request(gdb, "/api/genetics", query=b"patient_id=dtc-a"),
        admin=True,
    )
    assert admin_get.status_code == 403
    with (
        patch.object(server, "_get_dashboard_email", return_value=None),
        patch.object(server, "_check_bearer", return_value=None),
        patch.object(server, "_is_admin_email", return_value=False),
    ):
        operator = await server.api_genetics_import(_import_req(gdb))
    assert operator.status_code in (403, 404)
    assert await _rows(gdb, "genetic_test_snapshots") == []


def test_rate_limiter_has_its_own_body_cap():
    from oncofiles import ratelimit

    assert "/api/genetics/import" in ratelimit.GENETICS_IMPORT_PATHS
    cfg = ratelimit.RateLimitConfig.from_env()
    assert cfg.genetics_import_max_body_bytes == dtc_genetics.UPLOAD_MAX_BYTES


def test_first_provider_url_category_slugs_map_to_categories():
    from oncofiles import dtc_genetics as dg

    expect = {
        "carrier-status/x": "carrier_status", "medications": "drug_response",
        "intolerances": "health_risk", "health-other/y": "health_risk",
        "heart-and-blood-vessels": "health_risk", "mental-and-neurological-health/z": "health_risk",
        "oncology": "health_risk", "beauty/w": "traits", "sport-predispositions": "wellness",
        "nutrition-and-health": "wellness", "vitamins-and-minerals": "wellness",
    }  # fmt: skip
    for path, category in expect.items():
        assert dg.category_for(path) == category, path


# ── operator import (the container's tmpfs handoff) ─────────────────────


class _OpsCtx:
    def __init__(self, db):
        self.request_context = type("R", (), {"lifespan_context": {"db": db}})()


async def test_operator_import_reads_only_the_handoff_dir(gdb, tmp_path, monkeypatch, admin_scope):
    from oncofiles.tools import patient as tp

    monkeypatch.setattr(tp, "DTC_IMPORT_DIR", str(tmp_path))
    monkeypatch.setattr("oncofiles.tools._helpers._require_admin_or_raise", lambda _n: None)
    (tmp_path / "capture.json").write_bytes(_capture())
    ctx = _OpsCtx(gdb)

    dry = json.loads(await tp.dtc_genetics_import(ctx, "dtc-a", "capture.json"))
    assert dry["dry_run"] is True and dry["results"] == len(json.loads(_capture())["results"])
    assert await _rows(gdb, "genetic_predispositions") == []  # a dry run stores nothing

    real = json.loads(await tp.dtc_genetics_import(ctx, "dtc-a", "capture.json", dry_run=False))
    assert real["dry_run"] is False and real.get("ok") is True
    assert await _rows(gdb, "genetic_test_snapshots")

    for bad in ("../capture.json", "/etc/passwd", ".hidden", ""):
        out = json.loads(await tp.dtc_genetics_import(ctx, "dtc-a", bad))
        assert out["error"] in {"bad_file_name"}, bad
    missing = json.loads(await tp.dtc_genetics_import(ctx, "dtc-a", "nope.json"))
    assert missing["error"] == "file_not_found"
    other = json.loads(await tp.dtc_genetics_import(ctx, "dtc-b", "capture.json"))
    assert other["error"] == "patient_not_allowed"
    (tmp_path / "broken.json").write_bytes(b'{"a": 1, "a": 2}')
    broken = json.loads(await tp.dtc_genetics_import(ctx, "dtc-a", "broken.json"))
    assert broken == {"error": "invalid_capture", "capture_error": "duplicate_key"}
