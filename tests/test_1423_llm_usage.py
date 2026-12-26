"""#1423: local-model usage per day, model, caller, lane and patient.

* aggregation keys: every answered ``curated.llm.chat`` call counts under
  (UTC day, model alias, caller code, lane, patient), the patient from
  ``llm_usage.patient_scope`` or the chat scope, else the system marker;
* the request body is byte for byte the same with the counter and when the
  counter fails, and a failing counter never breaks a call;
* the re-OCR child's rows are folded into the parent's patient;
* flush: upsert into ``llm_usage_daily`` / ``llm_usage_system_daily``, a
  failed flush puts the counters back;
* the admin route (ACL, shape, counts only, ``no-store``), the panel, the
  demo twin, data rights / store map, retention, operator /readiness.

Synthetic values only (invented ids, slugs, aliases; dates 2027+).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from starlette.responses import JSONResponse

from oncofiles import (
    adoption_retention,
    data_rights,
    demo_dashboard,
    job_dryrun,
    llm_usage,
    llm_usage_view,
    scheduled_jobs,
    server,
    store_map,
    vocab,
)
from oncofiles import config as cfg
from oncofiles.chat.scope import chat_scope
from oncofiles.constants import SYSTEM_NO_PATIENT
from oncofiles.curated import llm, llm_lanes

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
URL = "http://127.0.0.1:9/v1"
PROD = "synthetic-local-model"
PID_A = "c1423000-0000-4000-8000-000000000001"
PID_B = "c1423000-0000-4000-8000-000000000002"
PID_GONE = "c1423000-0000-4000-8000-0000000000ff"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    llm_usage._reset_for_tests()
    monkeypatch.setattr(cfg, "LOCAL_LLM_BASE_URL", URL)
    monkeypatch.setattr(cfg, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(cfg, "LOCAL_LLM_SEND_CALLER_TAGS", False)
    monkeypatch.setattr(cfg, "CLOUD_AI_ENABLED", False)
    monkeypatch.setattr(llm, "_ROUTES", {})
    monkeypatch.setattr(llm_lanes, "_ARBITER", llm_lanes.Arbiter())
    monkeypatch.setattr(llm_lanes, "_MODEL_ARBITERS", {})
    yield
    llm_usage._reset_for_tests()


def _answer(*, status=200, usage=None, finish="stop", content="ok") -> httpx.Response:
    if status != 200:
        return httpx.Response(status, json={"error": "synthetic"})
    body = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


USAGE = {"prompt_tokens": 120, "completion_tokens": 30,
         "completion_tokens_details": {"reasoning_tokens": 7}}  # fmt: skip


def _client(response: httpx.Response, raw: list | None = None) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if raw is not None:
            raw.append(request.content)
        return response

    return httpx.Client(transport=httpx.MockTransport(handler))


def _call(caller="classify", lane="background", response=None, raw=None, **kw):
    return llm.chat(
        "Synthetic system.", "Synthetic question.", caller=caller, lane=lane,
        client=_client(response or _answer(usage=USAGE), raw), **kw,
    )  # fmt: skip


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


# ── aggregation keys ──────────────────────────────────────────────────────


def test_calls_are_keyed_by_day_model_caller_lane_and_patient():
    _call("classify")
    _call("classify")
    with llm_usage.patient_scope(PID_A):
        _call("extract_lab")
    with chat_scope(PID_B):
        _call("chat", lane="interactive")
    rows = {(r["caller_code"], r["lane"], r["patient_id"]): r for r in llm_usage.drain()}
    assert set(rows) == {
        ("classify", "background", SYSTEM_NO_PATIENT),
        ("extract_lab", "background", PID_A),
        ("chat", "interactive", PID_B),
    }
    sys_row = rows[("classify", "background", SYSTEM_NO_PATIENT)]
    assert sys_row["usage_date"] == _today() and sys_row["model_alias"] == PROD
    assert (sys_row["call_count"], sys_row["prompt_tokens"], sys_row["completion_tokens"],
            sys_row["reasoning_tokens"]) == (2, 240, 60, 14)  # fmt: skip
    assert sys_row["model_seconds"] >= 0
    assert llm_usage.drain() == []  # drained


def test_unknown_codes_are_folded_never_stored_as_text():
    llm_usage.record(model="bad model id!", caller="free text", lane="nope",
                     prompt_tokens="12", completion_tokens=-4, seconds=float("nan"))  # fmt: skip
    (row,) = llm_usage.drain()
    assert (row["model_alias"], row["caller_code"], row["lane"]) == ("-", "other", "background")
    assert (row["prompt_tokens"], row["completion_tokens"], row["model_seconds"]) == (0, 0, 0.0)


def test_error_answers_with_a_response_still_count():
    with pytest.raises(llm.LocalLLMTransportError):
        _call(response=_answer(status=500))
    with pytest.raises(llm.LocalLLMAnswerError):  # the whole budget went to reasoning
        _call(response=_answer(usage=USAGE, finish="length", content=""))
    rows = llm_usage.drain()
    assert sum(r["call_count"] for r in rows) == 2
    assert sum(r["prompt_tokens"] for r in rows) == 120  # only the 200 answer had usage


def test_a_transport_failure_is_not_counted():
    def boom(request):
        raise httpx.ConnectError("synthetic")

    with pytest.raises(llm.LocalLLMTransportError):
        llm.chat("s", "q", caller="classify",
                 client=httpx.Client(transport=httpx.MockTransport(boom)))  # fmt: skip
    assert llm_usage.drain() == []


def test_patient_scope_follows_tasks_and_threads():
    async def main():
        with llm_usage.patient_scope(PID_A):
            await asyncio.to_thread(_call, "ocr_ingest")
            await asyncio.create_task(asyncio.to_thread(_call, "orientation"))
        await asyncio.to_thread(_call, "ocr_ingest")

    asyncio.run(main())
    got = {(r["caller_code"], r["patient_id"]) for r in llm_usage.drain()}
    assert got == {("ocr_ingest", PID_A), ("orientation", PID_A),
                   ("ocr_ingest", SYSTEM_NO_PATIENT)}  # fmt: skip


def test_today_status_counts_today_and_survives_a_drain():
    _call()
    llm_usage.drain()
    st = llm_usage.today_status()
    assert st["calls_today"] == 1 and st["prompt_tokens_today"] == 120
    assert st["pending_keys"] == 0 and st["recorded"] == 1


# ── no request change ─────────────────────────────────────────────────────


def test_request_bytes_are_unchanged_by_the_counter_and_its_failure(monkeypatch):
    with_counter: list = []
    _call(raw=with_counter)
    _call(caller="chat", lane="interactive", raw=with_counter,
          thinking=False, reasoning_marker=True, max_tokens=800)  # fmt: skip

    def broken(**_kw):
        raise RuntimeError("synthetic counter failure")

    monkeypatch.setattr(llm_usage, "record", broken)
    without: list = []
    assert _call(raw=without) == "ok"  # the call still answers
    _call(caller="chat", lane="interactive", raw=without,
          thinking=False, reasoning_marker=True, max_tokens=800)  # fmt: skip
    assert with_counter == without
    expected = httpx.Request("POST", f"{URL}/chat/completions", json={
        "model": PROD, "temperature": 0.0, "max_tokens": llm.REASONING_BUDGET,
        "reasoning_effort": "low",
        "messages": [{"role": "system", "content": "Synthetic system.\n/no_think"},
                     {"role": "user", "content": "Synthetic question."}],
    }).content  # fmt: skip
    assert with_counter[0] == expected


def test_record_never_raises(monkeypatch):
    monkeypatch.setattr(llm_usage, "_clean_key", MagicMock(side_effect=RuntimeError("x")))
    llm_usage.record(model=PROD, caller="classify", lane="background")
    assert llm_usage.today_status()["record_errors"] == 1


# ── the re-OCR child ──────────────────────────────────────────────────────


def test_child_rows_are_folded_into_the_parents_patient():
    _call("reocr_pass")
    exported = llm_usage.export_rows()  # the child's stdout part
    assert exported and "patient_id" not in exported[0]
    json.dumps(exported)  # plain JSON
    with llm_usage.patient_scope(PID_A):
        assert llm_usage.merge_rows(exported + ["junk", {"usage_date": "x"}]) == 1
    (row,) = llm_usage.drain()
    assert (row["patient_id"], row["caller_code"], row["call_count"]) == (PID_A, "reocr_pass", 1)


def test_reread_isolated_folds_the_child_usage(monkeypatch):
    from oncofiles.curated import reocr

    child_rows = [{
        "usage_date": _today(), "model_alias": PROD, "caller_code": "reocr_pass",
        "lane": "background", "call_count": 2, "prompt_tokens": 10,
        "completion_tokens": 5, "reasoning_tokens": 0, "model_seconds": 1.5,
    }]  # fmt: skip
    fields = {"pages": [], "method": "vision", "engine": "local"}

    def fake_run(*_a, **_kw):
        out = MagicMock()
        out.returncode = 0
        out.stdout = json.dumps({**fields, "peak_rss_mb": 1.0, "llm_usage": child_rows}).encode()
        return out

    monkeypatch.setattr("subprocess.run", fake_run)
    with llm_usage.patient_scope(PID_B):
        rr = reocr.reread_isolated("synthetic.pdf", b"%PDF-synthetic")
    assert rr.error is None or "llm_usage" not in str(rr.error)
    (row,) = llm_usage.drain()
    assert (row["patient_id"], row["call_count"]) == (PID_B, 2)


# ── flush ─────────────────────────────────────────────────────────────────


async def _patients(db):
    for pid, slug in ((PID_A, "usage-a"), (PID_B, "usage-b")):
        await db.db.execute(
            "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
            "VALUES (?, ?, ?, ?)",
            (pid, slug, "Synthetic " + slug, "carer@example.test"),
        )
    await db.db.commit()


async def _table(db, name):
    async with db.db.execute(f"SELECT * FROM {name} ORDER BY id") as cur:
        return [dict(r) for r in await cur.fetchall()]


async def test_flush_upserts_patient_and_system_rows(db):
    await _patients(db)
    with llm_usage.patient_scope(PID_A):
        _call("extract_clinical")
    with llm_usage.patient_scope(PID_GONE):  # erased meanwhile: no patient row
        _call("extract_clinical")
    _call("classify")
    out = await llm_usage.flush(db)
    assert out == {"rows_patient": 1, "rows_system": 2}
    with llm_usage.patient_scope(PID_A):
        _call("extract_clinical")
    await llm_usage.flush(db)
    (prow,) = await _table(db, "llm_usage_daily")
    assert (prow["patient_id"], prow["caller_code"], prow["call_count"],
            prow["prompt_tokens"]) == (PID_A, "extract_clinical", 2, 240)  # fmt: skip
    srows = await _table(db, "llm_usage_system_daily")
    assert {(r["caller_code"], r["call_count"]) for r in srows} == {
        ("extract_clinical", 1), ("classify", 1)}  # fmt: skip
    assert await llm_usage.flush(db) == {"rows_patient": 0, "rows_system": 0}


async def test_a_failed_flush_puts_the_counters_back(db):
    _call("classify")
    with (
        patch.object(type(db), "flush_llm_usage", side_effect=sqlite3.OperationalError("x")),
        pytest.raises(sqlite3.OperationalError),
    ):
        await llm_usage.flush(db)
    assert llm_usage.today_status()["pending_keys"] == 1
    assert llm_usage.today_status()["flush_errors"] == 1
    await llm_usage.flush(db)
    assert len(await _table(db, "llm_usage_system_daily")) == 1


def test_flush_loop_is_a_registered_lifespan_loop():
    assert scheduled_jobs.INTERVAL_LOOPS[llm_usage.JOB_ID] is llm_usage.LLM_USAGE_FLUSH
    assert llm_usage.JOB_ID in scheduled_jobs.CATALOGUE
    src = (SRC / "server.py").read_text()
    assert 'local_only_task("llm_usage_flush", llm_usage_flush_loop)(db)' in src
    assert "await llm_usage.flush(db)" in src  # the shutdown flush
    assert llm_usage.JOB_ID == "llm_usage_flush"


# ── admin route ───────────────────────────────────────────────────────────


def _request(db, **query) -> MagicMock:
    request = MagicMock()
    request.query_params = query
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic"}
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    return request


@contextmanager
def _caller(email, *, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


async def test_route_refuses_non_admins_before_any_read(db):
    spy = patch.object(type(db), "llm_usage_rows", side_effect=AssertionError("no read"))
    with _caller("carer@example.test"), spy:
        resp = await server.api_admin_llm_usage(_request(db))
    assert resp.status_code == 403
    with _caller(None), spy:
        resp = await server.api_admin_llm_usage(_request(db))
    assert resp.status_code == 401


async def test_route_serves_counts_by_group_to_an_admin(db):
    await _patients(db)
    with llm_usage.patient_scope(PID_A):
        _call("extract_lab")
    await llm_usage.flush(db)
    _call("classify")  # still in memory: counted too
    with _caller("admin@example.test", admin=True):
        resp = await server.api_admin_llm_usage(_request(db, days="90", group="patient"))
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    body = json.loads(resp.body)
    assert (body["days"], body["group"]) == (90, "patient")
    assert body["totals"]["calls"] == 2
    assert len(body["series"]["days"]) == 90
    assert set(body["series"]["keys"]) == {"usage-a", "system"}
    assert {r["caller_code"] for r in body["by_caller"]} == {"extract_lab", "classify"}
    assert [r["model_alias"] for r in body["by_model"]] == [PROD]
    named = [p for p in body["by_patient"] if not p["system"]]
    assert named[0]["display_name"] == "Synthetic usage-a" and named[0]["slug"] == "usage-a"
    assert PID_A not in resp.body.decode()  # names and slugs, never the id
    assert body["cloud"]["show"] is False  # cloud AI off and no prompt_log rows


async def test_route_clamps_parameters(db):
    with _caller("admin@example.test", admin=True):
        resp = await server.api_admin_llm_usage(_request(db, days="7", group="x; drop"))
    body = json.loads(resp.body)
    assert (body["days"], body["group"]) == (30, "caller")
    assert body["series"]["keys"] == []


async def test_cloud_line_shows_when_prompt_log_has_rows(db, monkeypatch):
    await db.db.execute(
        "INSERT INTO prompt_log (call_type, model, input_tokens, output_tokens, "
        "estimated_cost_usd, patient_id) VALUES ('ocr', 'synthetic-cloud', 10, 5, 0.01, ?)",
        (PID_A,),
    )
    await db.db.commit()
    with _caller("admin@example.test", admin=True):
        body = json.loads((await server.api_admin_llm_usage(_request(db))).body)
    assert body["cloud"]["show"] is True and body["cloud"]["calls"] == 1
    assert body["cloud"]["enabled"] is False


def test_series_folds_the_tail_into_other():
    today = date(2027, 5, 31)
    rows = [{"usage_date": "2027-05-30", "model_alias": f"m{i}", "caller_code": "classify",
             "lane": "background", "patient_id": None, "call_count": 1, "prompt_tokens": 100 + i,
             "completion_tokens": 0, "reasoning_tokens": 0, "model_seconds": 1.0}
            for i in range(12)]  # fmt: skip
    out = llm_usage_view.build(rows, {}, days=30, group="model", today=today, cloud={})
    keys = out["series"]["keys"]
    assert len(keys) == llm_usage_view.MAX_SERIES_KEYS + 1 and keys[-1] == "_other"
    assert keys[0] == "m11"  # the most tokens first
    day = out["series"]["days"].index("2027-05-30")
    assert sum(v[day] for v in out["series"]["tokens"].values()) == sum(100 + i for i in range(12))
    assert len(out["by_model"]) == 12  # the tables keep every key


# ── panel and demo twin ───────────────────────────────────────────────────


def _js_function(name: str) -> str:
    js = (SRC / "dashboard.js").read_text()
    start = js.index(f"function {name}(")
    depth = 0
    for pos in range(js.index("{", start), len(js)):
        if js[pos] == "{":
            depth += 1
        elif js[pos] == "}":
            depth -= 1
            if depth == 0:
                return js[start : pos + 1]
    raise AssertionError(name)


def test_panel_replaces_the_cloud_cost_panel():
    page = server._load_admin_dashboard_html()
    assert 'data-en="Local model usage"' in page and 'data-sk="Využitie lokálneho modelu"' in page
    assert "Cloud AI calls and cost" not in page
    assert 'id="admin-body-ai" hidden' in page
    for action in ("setLlmUsageDays|30", "setLlmUsageDays|90", "setLlmUsageGroup|caller",
                   "setLlmUsageGroup|model", "setLlmUsageGroup|patient"):  # fmt: skip
        assert f'data-action="{action}"' in page, action
    for el in ("llm-usage-totals", "llm-usage-cloud", "llm-usage-chart", "llm-usage-tables"):
        assert f'id="{el}"' in page
    js = (SRC / "dashboard.js").read_text()
    for gone in ("renderCostLeaderboard", "renderPromptLog", "renderAnalytics"):
        assert gone not in js, gone
    panel = _js_function("loadAdminPanel")
    assert "await loadLlmUsage();" in panel
    assert "'/api/admin/llm-usage?days='" in _js_function("llmUsageUrl")


def test_panel_builds_the_dom_without_inner_html():
    for name in ("renderLlmUsage", "renderLlmUsageChart", "renderLlmUsageTable",
                 "setLlmUsageDays", "setLlmUsageGroup"):  # fmt: skip
        body = _js_function(name)
        assert "innerHTML" not in body and "insertAdjacentHTML" not in body, name
    assert "cloud.show" in _js_function("renderLlmUsage")  # the cloud line only when shown


def test_demo_twin_answers_every_period_and_group():
    js = (SRC / "dashboard.js").read_text()
    assert "if (path === '/api/admin/llm-usage')" in js
    twin = demo_dashboard._llm_usage_demo()
    assert set(twin) == {f"{d}:{g}" for d in llm_usage_view.DAYS for g in llm_usage_view.GROUPS}
    for key, view in twin.items():
        assert view["totals"]["calls"] > 0, key
        assert view["series"]["days"][-1].startswith("2031"), key  # invented dates
        assert len(view["series"]["days"]) == view["days"]
    assert "llm_usage" in demo_dashboard.build([], "0.0.0")


# ── data rights, store map, vocab ─────────────────────────────────────────


def test_tables_are_classified():
    rules = {r.table: r for r in data_rights.REGISTRY}
    assert rules["llm_usage_daily"].export is True  # exported and erased
    assert "llm_usage_system_daily" in data_rights.NOT_PATIENT_DATA
    for table in ("llm_usage_daily", "llm_usage_system_daily"):
        assert store_map.TABLES[table][0] == "operational"
    assert vocab.codes("llm_caller") == llm.CALLERS
    assert vocab.codes("llm_lane") == set(llm_lanes.LANES)


# ── retention ─────────────────────────────────────────────────────────────

NOW = datetime(2031, 3, 15, 12, 0, tzinfo=UTC)


async def test_retention_keeps_13_months(db, monkeypatch):
    await _patients(db)
    rows = []
    for day in ("2030-01-31", "2030-06-01"):
        for pid in (PID_A, SYSTEM_NO_PATIENT):
            rows.append({"usage_date": day, "model_alias": PROD, "caller_code": "classify",
                         "lane": "background", "patient_id": pid, "call_count": 1,
                         "prompt_tokens": 37, "completion_tokens": 23, "reasoning_tokens": 9,
                         "model_seconds": 2.75})  # fmt: skip
    await db.flush_llm_usage(rows)
    sem = asyncio.Semaphore(1)
    monkeypatch.delenv("ADOPTION_RETENTION_MODE", raising=False)
    assert await adoption_retention.adoption_retention_iteration(db, sem, now=NOW) == {
        "mode_off": 1}  # fmt: skip
    monkeypatch.setenv("ADOPTION_RETENTION_MODE", "report")
    out = await adoption_retention.adoption_retention_iteration(db, sem, now=NOW)
    assert (out["would_delete_llm_usage"], out["would_delete_llm_usage_system"]) == (1, 1)
    monkeypatch.setenv("ADOPTION_RETENTION_MODE", "on")
    out = await adoption_retention.adoption_retention_iteration(db, sem, now=NOW)
    assert out["llm_usage_deleted"] == 2
    for table in ("llm_usage_daily", "llm_usage_system_daily"):
        assert [r["usage_date"] for r in await _table(db, table)] == ["2030-06-01"]


def test_dry_run_counts_the_llm_usage_rows(tmp_path):
    path = tmp_path / "copy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE activity_log (id INTEGER PRIMARY KEY, created_at TEXT);"
        "CREATE TABLE llm_usage_daily (id INTEGER PRIMARY KEY, usage_date TEXT);"
        "INSERT INTO llm_usage_daily (usage_date) VALUES ('2029-01-01'), ('2031-03-01');"
    )
    conn.commit()
    conn.close()
    report = job_dryrun.run("adoption_retention", path, now=NOW.isoformat())
    assert report["would_delete_llm_usage"] == 1
    assert report["would_delete_llm_usage_system"] is None  # table absent on this copy


# ── operator /readiness ───────────────────────────────────────────────────


def test_readiness_carries_the_counts_block_and_health_does_not():
    src = (SRC / "server.py").read_text()
    readiness = src[src.index("async def readiness(") :]
    readiness = readiness[: readiness.index("\n@mcp.custom_route")]
    assert 'result["llm_usage"] = _llm_usage.today_status()' in readiness
    health = src[src.index("async def health(") :]
    health = health[: health.index("\n@mcp.custom_route")]
    assert "llm_usage" not in health
