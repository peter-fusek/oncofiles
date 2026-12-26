"""#1026 step 5: chat monitoring (``chat/monitor.py``).

* counters by result / channel / day, refusals, grounding repairs, not-found
  reasons, errors by code, p50/p95 seconds;
* the ``grounding_failures_high`` alert: threshold, minimum sample, window,
  one throttled WARNING with counts only;
* the hook in ``chat.core.answer`` (end events of a person's turn, a cancelled
  turn) and the scorecard exclusion (principal and background context);
* operator ``/readiness.chat``, the admin route (403 for a non-admin),
  ``/health`` unchanged, the dashboard panel and its demo twin;
* no text in the payload (lock).

Fake core events only; synthetic values.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from oncofiles.chat import core, monitor
from oncofiles.chat.core import ChatEvent
from oncofiles.curated import llm

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
PID = "00000000-0000-4000-8000-000000000001"
SECRET_Q = "Aky je hemoglobin pacientky Alma Vzorova?"
SECRET_A = "Hemoglobin 123 g/l z 3.4.2027."


@pytest.fixture(autouse=True)
def _fresh():
    monitor._reset_for_tests()
    yield
    monitor._reset_for_tests()


def _done(result="answered", reason=None, seconds=10.0, **counts):
    pruned = counts.get("pruned", 0)
    regenerated = counts.get("regenerated", 0)
    replaced = counts.get("replaced", 0)
    return {
        "result": result,
        "not_found_reason": reason,
        "seconds": seconds,
        "route": "router:labs",
        "grounding": {"pruned": pruned, "regenerated": regenerated, "replaced": replaced},
        # fields the monitor must never copy into its payload
        "text": SECRET_A,
        "question": SECRET_Q,
        "doc_ids": [12, 15],
    }


# ── counters ──


def test_counters_by_result_channel_and_reason():
    monitor.record_end("dashboard", "done", _done())
    monitor.record_end("dashboard", "done", _done("refused"))
    monitor.record_end("signal", "done", _done("not_found", "no_data"))
    monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding", regenerated=1,
                                                  replaced=1))  # fmt: skip
    monitor.record_end("dashboard", "done", _done(pruned=1))
    monitor.record_end("dashboard", "error", {"code": "model_busy", "message": SECRET_A})
    monitor.record_end("signal", "error", {"code": "busy"})
    monitor.record_cancelled("dashboard")
    out = monitor.overview()
    expected = dict.fromkeys(("answered", "not_found", "error"), 2)
    expected.update(refused=1, cancelled=1)
    expected["total"] = 8
    assert out["totals"] == expected
    assert out["refusals"] == 1
    assert out["turns_today"] == 8 and sum(d["total"] for d in out["turns_by_day"].values()) == 8
    assert len(out["turns_by_day"]) == monitor.DAY_KEEP
    assert out["channels"] == {"dashboard": 6, "signal": 2}
    assert out["not_found_reasons"] == {"grounding": 1, "no_data": 1}
    assert out["errors"] == {"busy": 1, "model_busy": 1}
    grounding_keys = ("turns_replaced", "turns_regenerated", "turns_pruned", "regenerated")
    assert out["grounding"] == dict.fromkeys((*grounding_keys, "pruned"), 1)
    assert out["source"] == "memory" and out["since"]


def test_a_bad_code_is_never_copied():
    monitor.record_end("dashboard", "error", {"code": SECRET_A})
    monitor.record_end("dashboard", "done", _done("not_found", "x" * 200))
    out = monitor.overview()
    assert out["errors"] == {"internal_error": 1}
    assert out["not_found_reasons"] == {"unknown": 1}


def test_percentiles():
    assert monitor.percentile([], 50) is None
    values = list(range(1, 101))  # 1..100
    assert monitor.percentile(values, 50) == 50
    assert monitor.percentile(values, 95) == 95
    assert monitor.percentile([7.0], 95) == 7.0
    for s in (1.0, 2.0, 3.0, 4.0, 30.0):
        monitor.record_end("dashboard", "done", _done(seconds=s))
    monitor.record_end("dashboard", "done", _done(seconds=True))  # not a duration
    sec = monitor.overview()["seconds"]
    assert sec["samples"] == 5 and sec["p50"] == 3.0 and sec["p95"] == 30.0


def test_seconds_window_is_bounded(monkeypatch):
    for i in range(monitor.SECONDS_WINDOW + 20):
        monitor.record_end("dashboard", "done", _done(seconds=float(i)))
    assert monitor.overview()["seconds"]["samples"] == monitor.SECONDS_WINDOW


# ── alert ──


def test_alert_needs_the_minimum_sample(caplog):
    for _ in range(monitor.ALERT_MIN_SAMPLE - 1):
        monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
    out = monitor.overview()
    assert out["alerting"] is False and out["alert"]["share"] == 1.0
    assert out["alert"]["window_turns"] == monitor.ALERT_MIN_SAMPLE - 1
    monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
    out = monitor.overview()
    assert out["alerting"] is True and out["alert"]["codes"] == [monitor.ALERT_CODE]
    assert out["alert"]["since"]


def test_alert_threshold_and_refusals_not_in_the_window():
    # 10 attempts, 2 failures = 20 % < 25 %
    for _ in range(8):
        monitor.record_end("dashboard", "done", _done())
    for _ in range(2):
        monitor.record_end("dashboard", "done", _done("not_found", "grounding"))
    for _ in range(20):
        monitor.record_end("dashboard", "done", _done("refused"))  # never in the window
    a = monitor.overview()["alert"]
    assert (a["window_turns"], a["grounding_failures"], a["share"]) == (10, 2, 0.2)
    assert a["alerting"] is False
    # one more failure: 3 of 11 = 27 % ≥ 25 %
    monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
    a = monitor.overview()["alert"]
    assert a["alerting"] is True and a["grounding_failures"] == 3


def test_alert_window_is_bounded_and_clears():
    for _ in range(monitor.ALERT_WINDOW_TURNS):
        monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
    assert monitor.overview()["alerting"] is True
    for _ in range(monitor.ALERT_WINDOW_TURNS):
        monitor.record_end("dashboard", "done", _done())
    out = monitor.overview()
    assert out["alerting"] is False and out["alert"]["since"] is None
    assert out["alert"]["window_turns"] == monitor.ALERT_WINDOW_TURNS


def test_alert_window_drops_old_turns(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    for _ in range(monitor.ALERT_MIN_SAMPLE):
        monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
    assert monitor.overview()["alerting"] is True
    clock[0] += monitor.ALERT_WINDOW_S + 1
    out = monitor.overview()
    assert out["alerting"] is False and out["alert"]["window_turns"] == 0


def test_one_throttled_warning_with_counts_only(monkeypatch, caplog):
    clock = [1000.0]
    monkeypatch.setattr(monitor.time, "monotonic", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger=monitor.__name__):
        for _ in range(monitor.ALERT_MIN_SAMPLE + 5):
            monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
        lines = [r.getMessage() for r in caplog.records if monitor.ALERT_CODE in r.getMessage()]
        assert len(lines) == 1
        clock[0] += monitor.ALERT_LOG_INTERVAL_S + 1
        monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
        lines = [r.getMessage() for r in caplog.records if monitor.ALERT_CODE in r.getMessage()]
    assert len(lines) == 2
    for line in lines:
        assert SECRET_A not in line and SECRET_Q not in line and PID not in line
        assert "failures=" in line and "window=" in line


# ── the hook in chat.core.answer ──


def _fake_turn(events):
    async def fake(db, patient_id, principal, clean, answer_lang, detected, emit):
        for ev in events:
            emit(ev)
        emit(None)

    return fake


async def _drain(principal, monkeypatch, events, messages=None):
    async def no_seed(db, key):
        return None

    monkeypatch.setattr(core, "_seed_turns", no_seed)
    monkeypatch.setattr(core, "_turn", _fake_turn(events))
    msgs = messages or [{"role": "user", "content": "Aky je posledny hemoglobin?"}]
    return [ev async for ev in core.answer(None, patient_id=PID, principal=principal,
                                          messages=msgs, lang="sk")]  # fmt: skip


async def test_core_records_a_dashboard_and_a_signal_turn(monkeypatch):
    done = ChatEvent("done", _done(seconds=4.0))
    out = await _drain("caregiver@example.invalid", monkeypatch, [done])
    assert [e.type for e in out] == ["done"]
    await _drain("signal:abcdef123456", monkeypatch, [ChatEvent("error", {"code": "model_busy"})])
    m = monitor.overview()
    assert m["channels"] == {"dashboard": 1, "signal": 1}
    assert m["totals"]["answered"] == 1 and m["errors"] == {"model_busy": 1}


async def test_core_records_an_early_error(monkeypatch):
    await _drain("caregiver@example.invalid", monkeypatch, [], messages=[{"role": "user"}])
    assert monitor.overview()["errors"] == {"invalid_request": 1}


async def test_core_records_a_turn_without_an_end_event_as_cancelled(monkeypatch):
    await _drain("caregiver@example.invalid", monkeypatch, [ChatEvent("status", {"status": "x"})])
    assert monitor.overview()["totals"]["cancelled"] == 1


async def test_core_records_a_client_that_left(monkeypatch):
    async def no_seed(db, key):
        return None

    async def slow(db, patient_id, principal, clean, answer_lang, detected, emit):
        emit(ChatEvent("status", {"status": "routing"}))
        await asyncio.sleep(10)

    monkeypatch.setattr(core, "_seed_turns", no_seed)
    monkeypatch.setattr(core, "_turn", slow)
    gen = core.answer(None, patient_id=PID, principal="left@example.invalid",
                      messages=[{"role": "user", "content": "Otazka?"}], lang="sk")  # fmt: skip
    assert (await gen.__anext__()).type == "status"
    await gen.aclose()
    assert monitor.overview()["totals"]["cancelled"] == 1
    assert "left@example.invalid" not in core._running


async def test_scorecard_turns_are_never_counted(monkeypatch):
    done = ChatEvent("done", _done())
    await _drain("chat-scorecard:42", monkeypatch, [done])
    with llm.scorecard_call_overrides():
        await _drain("caregiver@example.invalid", monkeypatch, [done])
        await _drain("caregiver@example.invalid", monkeypatch, [], messages=[{"role": "user"}])
    assert monitor.overview()["totals"]["total"] == 0
    assert core.monitor_channel("chat-scorecard:1") is None
    assert core.monitor_channel("signal:x") == "signal"
    assert core.monitor_channel("a@example.invalid") == "dashboard"


# ── no text in the payload (lock) ──


def test_payload_never_holds_text_or_ids():
    for _ in range(12):
        monitor.record_end("dashboard", "done", _done("grounding_replaced", "grounding"))
    monitor.record_end("dashboard", "error", {"code": "busy", "message": SECRET_A})
    raw = json.dumps(monitor.overview())
    for needle in (SECRET_A, SECRET_Q, PID, "Alma", "doc_ids", "router:labs", "message"):
        assert needle not in raw, needle


def test_monitor_signatures_take_no_text():
    tree = ast.parse((SRC / "chat" / "monitor.py").read_text())
    params = {
        a.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_")
        for a in node.args.args
    }
    assert params <= {"channel", "event_type", "data", "values", "q", "self"}, params
    src = (SRC / "chat" / "monitor.py").read_text()
    for name in ('"text"', '"question"', '"citations"', '"patient_id"', "patient_id"):
        assert name not in src, name


# ── surfaces ──


async def test_operator_readiness_has_the_chat_key(monkeypatch):
    import oncofiles.server as server
    from oncofiles import memory_ceiling
    from oncofiles.tools import curated
    from tests.test_one_scheduler_per_process import OPERATOR_TOKEN, _request

    memory_ceiling._reset_for_tests()
    monkeypatch.setattr(server, "get_rss_mb", lambda: 100.0)
    monkeypatch.setattr(curated, "run_active", lambda: False)
    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    monitor.record_end("dashboard", "done", _done())
    request, _db = _request(operator=True)
    body = json.loads((await server.readiness(request)).body)
    assert body["chat"]["totals"]["answered"] == 1
    assert "alerting" in body["chat"] and "codes" in body["chat"]["alert"]
    request, _db = _request(operator=False)
    body = json.loads((await server.readiness(request)).body)
    assert "chat" not in body
    health = json.loads((await server.health(request)).body)
    assert "chat" not in health
    memory_ceiling._reset_for_tests()


async def test_admin_route_is_admin_only():
    from starlette.responses import JSONResponse

    import oncofiles.server as server

    refusal = JSONResponse({"error": "admin only"}, status_code=403)
    with patch.object(server, "_require_admin", return_value=refusal):
        resp = await server.api_admin_chat(MagicMock())
    assert resp.status_code == 403


async def test_admin_route_answers_the_overview():
    import oncofiles.server as server

    monitor.record_end("dashboard", "done", _done("refused"))
    with patch.object(server, "_require_admin", return_value=None):
        resp = await server.api_admin_chat(MagicMock())
    body = json.loads(resp.body)
    assert resp.status_code == 200 and body["refusals"] == 1
    assert resp.headers["cache-control"] == "no-store"


def test_health_source_does_not_read_the_monitor():
    import inspect

    import oncofiles.server as server

    assert "monitor" not in inspect.getsource(server.health)


def test_dashboard_panel_and_demo_twin():
    from oncofiles import demo_dashboard

    html = (SRC / "dashboard.html").read_text()
    js = (SRC / "dashboard.js").read_text()
    assert 'data-action="toggleAdminPanel|chat|@this"' in html
    assert 'id="admin-body-chat"' in html
    start = html.index("<!--admin-page-->")
    assert start < html.index('id="admin-body-chat"') < html.index("<!--/admin-page-->")
    assert "apiFetch('/api/admin/chat')" in js and "function renderChatMonitor" in js
    assert "path === '/api/admin/chat'" in js
    body = js[js.index("function renderChatMonitor") : js.index("// #709 adoption")]
    assert "innerHTML" not in body
    demo = demo_dashboard._chat_monitor_demo()
    assert set(demo) == set(monitor.overview())
    assert set(demo["alert"]) == set(monitor.overview()["alert"])
