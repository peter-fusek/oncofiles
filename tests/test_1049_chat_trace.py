"""#1049: the encrypted per-turn chat trace, owner only, kept 7 days.

Covered:

* the core writes one trace per turn while ``CHAT_TRACE_MODE=owner`` (fake
  model): route, tool calls with argument values, model calls with sizes and
  the raw reply, the grounding check with its offending tokens, citation ids,
  the end state; an error turn too; ``done`` / ``error`` carry ``trace_id``;
* never the full prompt or the full tool result; bounded size;
* the switch: off (the default) writes nothing and ``trace_id`` is null;
* AES-GCM round trip, the associated data binds a trace to patient + row (a
  copied payload never decrypts), no key = nothing stored;
* ``GET /api/chat/trace``: the caregiver reads it; an admin who is not the
  caregiver, the operator bearer, a foreign / unknown / malformed / older
  trace and the mode off all get the identical 404;
* retention: only traces older than 7 days are deleted, through the
  allowlisted retention loop, in its mode;
* data rights: registry + store map, export decrypted, erased with the
  patient; the reopened conversation shows the answer's trace id;
* demo twin; no trace content in any log.

Synthetic only: invented names, example.test addresses, 2027+ dates.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
import zipfile
from datetime import datetime, timedelta

import pytest
from cryptography.exceptions import InvalidTag
from starlette.exceptions import HTTPException

from oncofiles import (
    chat_dashboard,
    chat_history,
    chat_retention,
    chat_retention_sql,
    chat_trace,
    config,
    dashboard_audit,
    data_rights,
    demo_dashboard,
    patient_erasure,
    secrets_keys,
    server,
    store_map,
)
from oncofiles.chat import core
from oncofiles.chat import trace as turn_trace
from oncofiles.curated import llm
from tests import test_1020_chat_core as c1020
from tests import test_1023_dashboard_chat as c1023
from tests.test_856_data_rights import fake_copy, fake_revoke  # noqa: F401 - fixtures

seeded = c1020.seeded
chat_db = c1023.chat_db
A = c1020.A
NOW = datetime.fromisoformat("2027-08-17T09:30:00+00:00")
JS = c1023.JS
KEEP = chat_retention_sql.TRACE_KEEP_DAYS


def _is_uuid(value) -> bool:
    return isinstance(value, str) and str(uuid.UUID(value)) == value


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    core.reset_state()
    chat_dashboard.limiter.reset()
    dashboard_audit._reset_for_tests()
    monkeypatch.setattr(core, "_today", lambda: c1020.TODAY)
    monkeypatch.setattr(config, "CHAT_ENABLED", True)
    monkeypatch.setenv(secrets_keys.CHAT_HISTORY_SECRET_ENV, "synthetic-chat-trace-secret-1049")
    monkeypatch.setenv(chat_trace.MODE_ENV, "owner")
    monkeypatch.delenv(chat_retention.MODE_ENV, raising=False)
    chat_trace._reset_for_tests()
    chat_history._reset_for_tests()
    chat_retention._reset_for_tests()
    yield
    core.reset_state()
    chat_dashboard.limiter.reset()


async def _trace_rows(db) -> list[dict]:
    async with db.db.execute(
        "SELECT patient_id, trace_uuid, trace_enc, created_at FROM chat_turn_traces ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


def _trace_dict(**summary) -> dict:
    trace = turn_trace.TurnTrace()
    trace.summary.update(summary)
    return trace.as_dict()


# ── the core writes one trace per turn ──


async def test_a_turn_writes_one_trace_with_the_steps(seeded, db, monkeypatch):
    c1020._fake(monkeypatch, c1020._seq("Posledná hodnota CEA je 7,9 ug/L z 4. 5. 2027 [doc 2]."))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA?")
    assert out["error"] is None
    trace_id = out["done"]["trace_id"]
    assert _is_uuid(trace_id)
    [row] = await _trace_rows(db)
    assert row["patient_id"] == A and row["trace_uuid"] == trace_id

    got = await chat_trace.read(db, patient_id=A, trace_id=trace_id)
    trace = got["trace"]
    assert trace["trace_id"] == trace_id and trace["version"] == turn_trace.TRACE_VERSION
    assert trace["route"] == "router:labs" and trace["result"] == "answered"
    assert trace["error"] is None and trace["not_found_reason"] is None
    assert any(c["document_id"] == seeded["lab_new"] for c in trace["citations"])
    assert set(trace["counts"]) >= {"model_calls", "tool_calls", "prompt_tokens"}
    kinds = [s["kind"] for s in trace["steps"]]
    assert kinds[0] == "route" and "tool" in kinds and "model" in kinds and "grounding" in kinds
    route = trace["steps"][0]
    assert route["intent"] == "labs" and route["calls"][0]["name"] == "fact_series"
    tool = next(s for s in trace["steps"] if s["kind"] == "tool")
    assert tool["name"] == "fact_series" and tool["ok"] is True
    assert "CEA" in json.dumps(tool["args"])  # the argument VALUES are kept
    assert tool["result_bytes"] > 0 and tool["truncated"] is False
    model = next(s for s in trace["steps"] if s["kind"] == "model")
    assert model["purpose"] == "router_answer" and model["outcome"] == "ok"
    assert model["max_tokens"] == core.ROUTER_ANSWER_BUDGET and model["prompt_bytes"] > 0
    assert "7,9 ug/L" in model["reply"]  # the raw reply (encrypted, owner only)
    grounding = next(s for s in trace["steps"] if s["kind"] == "grounding")
    assert grounding["ok"] is True and grounding["ungrounded"] == []


async def test_the_trace_never_holds_the_prompt_the_question_or_the_tool_result(
    seeded, db, monkeypatch
):
    fake = c1020._fake(monkeypatch, c1020._seq("Posledná hodnota CEA je 7,9 ug/L [doc 2]."))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA? QWERTY-QUESTION")
    got = await chat_trace.read(db, patient_id=A, trace_id=out["done"]["trace_id"])
    blob = json.dumps(got, ensure_ascii=False)
    prompt = fake.calls[0]["user"]
    assert len(prompt) > 200 and prompt not in blob
    assert fake.calls[0]["system"] not in blob
    for secret in ("QWERTY-QUESTION", "TOOL RESULT", "Alma", "CEA 7,9 ug/L", "Hemoglobin"):
        assert secret not in blob, secret
    assert len(json.dumps(got["trace"]).encode()) <= turn_trace.MAX_TRACE_BYTES


async def test_ungrounded_tokens_are_in_the_trace(seeded, db, monkeypatch):
    c1020._fake(monkeypatch, c1020._seq("CEA je 55,5 ug/L [doc 2].", "CEA je 55,5 ug/L [doc 2]."))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA?")
    trace = (await chat_trace.read(db, patient_id=A, trace_id=out["done"]["trace_id"]))["trace"]
    checks = [s for s in trace["steps"] if s["kind"] == "grounding"]
    assert checks and checks[0]["ok"] is False
    assert any("55" in tok for tok in checks[0]["ungrounded"])
    assert trace["grounding"]["ungrounded"] >= 1
    assert trace["result"] in ("grounding_replaced", "answered", "not_found")
    purposes = [s["purpose"] for s in trace["steps"] if s["kind"] == "model"]
    if trace["grounding"]["regenerated"]:
        assert "regenerate" in purposes


async def test_an_error_turn_writes_a_trace_with_the_code_and_class(seeded, db, monkeypatch):
    c1020._fake(monkeypatch, lambda s, u, n: llm.LocalLLMTransportError("local LLM unreachable: X"))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA?")
    assert out["error"]["code"] == "model_unavailable"
    trace_id = out["error"]["trace_id"]
    trace = (await chat_trace.read(db, patient_id=A, trace_id=trace_id))["trace"]
    assert trace["error"] == "model_unavailable" and trace["result"] == "error"
    assert trace["exception"] == "LocalLLMTransportError"
    model = next(s for s in trace["steps"] if s["kind"] == "model")
    assert model["outcome"] == "unavailable" and model["exception"] == "LocalLLMTransportError"


async def test_mode_off_writes_nothing(seeded, db, monkeypatch):
    monkeypatch.delenv(chat_trace.MODE_ENV)
    assert chat_trace.mode() == "off"  # the default
    c1020._fake(monkeypatch, c1020._seq("Posledná hodnota CEA je 7,9 ug/L [doc 2]."))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA?")
    assert out["done"]["trace_id"] is None
    assert await _trace_rows(db) == []
    monkeypatch.setenv(chat_trace.MODE_ENV, "loud")
    assert chat_trace.mode() == "off"  # unknown = off


async def test_no_key_stores_nothing_and_the_answer_still_works(seeded, db, monkeypatch):
    monkeypatch.delenv(secrets_keys.CHAT_HISTORY_SECRET_ENV)
    monkeypatch.delenv(secrets_keys.HOLDING_STORE_SECRET_ENV, raising=False)
    c1020._fake(monkeypatch, c1020._seq("Posledná hodnota CEA je 7,9 ug/L [doc 2]."))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA?")
    assert out["error"] is None and out["done"]["trace_id"] is None
    assert await _trace_rows(db) == []
    assert chat_trace.counters()["key_missing"] == 1


async def test_no_trace_content_in_logs(seeded, db, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    c1020._fake(monkeypatch, c1020._seq("Posledná hodnota CEA je 7,9 ug/L QWERTY-REPLY [doc 2]."))
    out = await c1020.ask(db, "Aká je posledná hodnota CEA?")
    await chat_trace.read(db, patient_id=A, trace_id=out["done"]["trace_id"])
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert f"trace={out['done']['trace_id']}" in logged  # the id joins the code-only line
    for secret in ("QWERTY-REPLY", "7,9", "Alma"):
        assert secret not in logged, secret


# ── bounded, sealed ──


def test_bounded_cuts_replies_then_steps():
    trace = turn_trace.TurnTrace()
    for i in range(turn_trace.STEPS_MAX + 5):
        trace.add("model", {"reply": "x" * turn_trace.REPLY_MAX_CHARS, "i": i})
    data = trace.as_dict()
    assert data["steps_dropped"] == 5
    out = turn_trace.bounded(data)
    assert len(json.dumps(out, ensure_ascii=False).encode()) <= turn_trace.MAX_TRACE_BYTES
    assert out["trace_id"] == trace.trace_id


def test_clean_args_keeps_values_capped():
    long = "a" * 1000
    out = turn_trace.clean_args({"query": long, "codes": ["CEA"], "limit": 5, 7: "x"})
    assert out["limit"] == 5 and out["codes"] == '["CEA"]'
    assert len(out["query"]) <= turn_trace.ARG_VALUE_MAX_CHARS + 1
    assert turn_trace.clean_args("nope") == {"_type": "str"}


async def test_seal_round_trip_and_the_associated_data_binds_patient_and_row(chat_db):
    data = _trace_dict(result="answered")
    tid = data["trace_id"]
    blob = chat_trace.seal(data, A, tid)
    assert data["result"].encode() not in blob
    assert chat_trace.unseal(blob, A, tid) == data
    with pytest.raises(InvalidTag):
        chat_trace.unseal(blob, c1023.B_UUID, tid)
    with pytest.raises(InvalidTag):
        chat_trace.unseal(blob, A, str(uuid.uuid4()))
    # a payload copied onto another row (another trace id) never decrypts
    stored = await chat_trace.store(chat_db, patient_id=A, trace=data)
    other = _trace_dict(result="other")
    await chat_trace.store(chat_db, patient_id=A, trace=other)
    rows = await _trace_rows(chat_db)
    await chat_db.db.execute(
        "UPDATE chat_turn_traces SET trace_enc = ? WHERE trace_uuid = ?",
        (rows[0]["trace_enc"], other["trace_id"]),
    )
    await chat_db.db.commit()
    assert (await chat_trace.read(chat_db, patient_id=A, trace_id=stored))["trace"] == data
    assert await chat_trace.read(chat_db, patient_id=A, trace_id=other["trace_id"]) is None
    assert chat_trace.counters()["unreadable"] == 1


def test_the_key_has_its_own_purpose():
    assert secrets_keys.chat_trace_key() != secrets_keys.chat_history_key()
    assert len(secrets_keys.chat_trace_key()) == 32


async def test_read_never_returns_a_trace_older_than_seven_days(chat_db):
    data = _trace_dict()
    tid = data["trace_id"]
    old = chat_retention_sql.ts(NOW - timedelta(days=8))
    await chat_db.add_chat_trace(
        patient_id=A, trace_uuid=tid, trace_enc=chat_trace.seal(data, A, tid), created_at=old
    )
    assert await chat_trace.read(chat_db, patient_id=A, trace_id=tid, now=NOW) is None
    recent = NOW - timedelta(days=6)
    assert await chat_trace.read(chat_db, patient_id=A, trace_id=tid, now=recent) is not None


# ── the dashboard route ──


async def _get_trace(db, trace_id, *, patient="alma-vzorova", email=c1023.A_EMAIL, **kw):
    q = {"patient_id": patient, "trace_id": trace_id}
    with c1023._caller(email, **kw):
        return await server.api_chat_trace(c1023._request(db, query=q))


async def test_route_owner_reads_everyone_else_gets_the_same_404(chat_db, monkeypatch):
    own = await chat_trace.store(chat_db, patient_id=A, trace=_trace_dict(result="answered"))
    foreign = await chat_trace.store(
        chat_db, patient_id=c1023.B_UUID, trace=_trace_dict(result="answered")
    )
    resp = await _get_trace(chat_db, own)
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["trace_id"] == own and body["trace"]["result"] == "answered"
    assert resp.headers["cache-control"] == "no-store"

    expected = server._patient_not_found()
    refusals = [
        await _get_trace(chat_db, own, email=c1023.ADMIN_EMAIL, admin=True),  # admin, not carer
        await _get_trace(chat_db, own, email=None, bearer=True),  # operator bearer
        await _get_trace(chat_db, foreign),  # another patient's trace
        await _get_trace(chat_db, str(uuid.uuid4())),  # unknown
        await _get_trace(chat_db, "not-a-uuid"),  # malformed
        await _get_trace(chat_db, own, patient="bruno-ukazka"),  # a foreign patient
    ]
    monkeypatch.setenv(chat_trace.MODE_ENV, "off")
    refusals.append(await _get_trace(chat_db, own))  # the switch off
    for resp in refusals:
        assert resp.status_code == expected.status_code == 404
        assert resp.body == expected.body


async def test_route_is_hidden_while_the_chat_is_off(chat_db, monkeypatch):
    monkeypatch.setattr(config, "CHAT_ENABLED", False)
    request = c1023._request(chat_db, query={"patient_id": "alma-vzorova", "trace_id": "x"})
    with c1023._caller(None), pytest.raises(HTTPException) as exc:
        await server.api_chat_trace(request)
    assert exc.value.status_code == 404


async def test_route_logs_no_trace(chat_db, caplog):
    caplog.set_level(logging.DEBUG)
    own = await chat_trace.store(
        chat_db, patient_id=A, trace=_trace_dict(result="answered", marker="QWERTY-TRACE")
    )
    await _get_trace(chat_db, own)
    assert "QWERTY-TRACE" not in caplog.text
    assert "chat trace: found" in caplog.text


# ── retention ──


async def test_retention_deletes_only_traces_older_than_seven_days(chat_db, monkeypatch):
    import asyncio

    ids = {}
    ages = {"old": KEEP + 1, "edge": KEEP - 1}
    ages["new"] = 0
    for name, age in ages.items():
        data = _trace_dict()
        ids[name] = data["trace_id"]
        await chat_db.add_chat_trace(
            patient_id=A,
            trace_uuid=data["trace_id"],
            trace_enc=chat_trace.seal(data, A, data["trace_id"]),
            created_at=chat_retention_sql.ts(NOW - timedelta(days=age)),
        )
    sem = asyncio.Semaphore(1)
    # off (default): nothing touched
    assert await chat_retention.chat_retention_iteration(chat_db, sem, now=NOW) == {"mode_off": 1}
    assert len(await _trace_rows(chat_db)) == 3
    monkeypatch.setenv(chat_retention.MODE_ENV, "report")
    out = await chat_retention.chat_retention_iteration(chat_db, sem, now=NOW)
    assert out["would_delete_traces"] == 1 and len(await _trace_rows(chat_db)) == 3
    monkeypatch.setenv(chat_retention.MODE_ENV, "on")
    out = await chat_retention.chat_retention_iteration(chat_db, sem, now=NOW)
    assert out["traces_deleted"] == 1
    left = {r["trace_uuid"] for r in await _trace_rows(chat_db)}
    assert left == {ids["edge"], ids["new"]}
    assert chat_retention.summarize(out)["traces_deleted"] == 1


def test_the_delete_is_allowlisted_for_the_retention_loop_only():
    from tests import test_no_automatic_deletion as lock

    assert ("database/_chat_trace.py", "chat_turn_traces") in lock.SQL_DELETE_ALLOWLIST
    assert "delete_expired_chat_traces" in lock.FORBIDDEN_IN_JOBS
    key = ("chat_retention.py", "chat_retention_iteration", "delete_expired_chat_traces")
    assert "7-day debug trace" in lock.JOB_REACHABLE_ALLOWLIST[key]
    assert chat_retention_sql.TRACE_KEEP_DAYS == 7


# ── data rights, store map, history link ──


def test_registry_and_store_map_classify_the_table():
    rule = data_rights.rule_for("chat_turn_traces")
    assert rule.export is True and rule.decoder == "chat_trace"
    assert store_map.kind_of("chat_turn_traces") == "authoritative_db"


async def test_export_decrypts_own_traces_and_erasure_removes_them(
    chat_db,
    fake_copy,  # noqa: F811
    fake_revoke,  # noqa: F811
):
    own = await chat_trace.store(chat_db, patient_id=A, trace=_trace_dict(result="answered"))
    await chat_trace.store(chat_db, patient_id=c1023.B_UUID, trace=_trace_dict(result="other"))
    raw = b"".join([c async for c in data_rights.export_stream(chat_db, A, now=NOW)])
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        rows = [json.loads(x) for x in zf.read("tables/chat_turn_traces.jsonl").splitlines()]
    assert len(rows) == 1 and rows[0]["trace_uuid"] == own
    assert rows[0]["trace"]["result"] == "answered" and "trace_enc" not in rows[0]

    assert (await data_rights.count_rows(chat_db, c1023.B_UUID))["chat_turn_traces"] == 1
    out = await patient_erasure.erase_patient(
        chat_db,
        patient_id=c1023.B_UUID,
        confirm_slug="bruno-ukazka",
        dry_run=False,
        reason="request by e-mail 2027-02-03",
        caller_email="admin-1049@example.test",
    )
    assert out["status"] == "erased", out
    left = await _trace_rows(chat_db)
    assert [r["patient_id"] for r in left] == [A]


async def test_a_reopened_answer_carries_its_trace_id(chat_db, monkeypatch):
    cid = chat_history.new_conversation_id()
    tid = str(uuid.uuid4())
    for role, text in (("user", "Synthetic question 2027?"), ("assistant", "Synthetic answer.")):
        await chat_history.store_message(
            chat_db,
            patient_id=A,
            conversation_id=cid,
            channel="dashboard",
            role=role,
            text=text,
            trace_id=tid,
        )
    turns = await chat_dashboard.conversation_turns(chat_db, A, cid)
    assert "trace_id" not in turns[0] and turns[1]["trace_id"] == tid
    monkeypatch.setenv(chat_trace.MODE_ENV, "off")
    turns = await chat_dashboard.conversation_turns(chat_db, A, cid)
    assert "trace_id" not in turns[1]


# ── demo twin and UI ──


def test_demo_twin_and_ui():
    data = demo_dashboard.build([], "test")
    assert data is not None
    dash = data.get("dashboard", data)
    trace = dash["chat_trace"]
    assert trace["trace_id"] == demo_dashboard.DEMO_TRACE_ID == trace["trace"]["trace_id"]
    assert "2027" in trace["created_at"]
    for conv in dash["chat_conversation_turns"].values():
        assert conv["turns"][-1]["trace_id"] == demo_dashboard.DEMO_TRACE_ID
    assert f"var DEMO_TRACE_ID = '{demo_dashboard.DEMO_TRACE_ID}';" in JS
    assert "if (path === '/api/chat/trace') return d.chat_trace;" in JS
    assert "apiFetch('/api/chat/trace?trace_id='" in JS
    start = JS.index("function chatAppendTrace(")
    block = JS[start : JS.index("function stopChat()", start)]
    assert "innerHTML" not in block and "textContent" in block
    assert "'Ako vznikla odpoveď', 'How this answer was found'" in block
    assert "'toggleChatTrace|'" in block
    assert "toggleChatTrace" not in JS[JS.index("var DEMO_BLOCKED_ACTIONS") :][:2000]
