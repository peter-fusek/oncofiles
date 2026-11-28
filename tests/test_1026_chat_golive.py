"""Chat go-live preparation (#1026).

* the go-live allowlist ``CHAT_ALLOWED_EMAILS``: listed callers get the chat,
  everyone else (an unlisted session, no session, the operator bearer) the
  unknown-path 404 before any body byte; unset = today's behaviour;
* the "still working" signal: ``heartbeat`` lines, the phase (queued with a
  position from the lane arbiter), the ETA from a rolling window of recent
  turn durations per route kind, and the UI that shows it;
* the scorecard fixes: a planned row cites, ``answer_lang`` / ``phrase_lang``
  on every card;
* the demo's free-text reply follows the question's language.

Synthetic data only: invented names, example.test addresses, dates in 2027+.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest
from starlette.exceptions import HTTPException
from starlette.responses import StreamingResponse

from oncofiles import chat_dashboard, config, server
from oncofiles.chat import core
from oncofiles.chat import scorecard as chs
from oncofiles.chat import tools as chat_tools
from oncofiles.chat.core import ChatEvent
from oncofiles.curated import llm_lanes
from oncofiles.hidden_routes import unknown_path
from tests import test_1020_chat_core as _core_base
from tests import test_1023_dashboard_chat as _dash
from tests.test_1020_chat_core import TODAY, A, _fake, _seq, ask  # noqa: F401
from tests.test_1020_chat_core import _chat_state as _core_chat_state  # noqa: F401
from tests.test_1023_dashboard_chat import (
    A_EMAIL,
    ADMIN_EMAIL,
    _body,
    _caller,
    _fake_answer,
    _lines,
    _request,
)

chat_db = _dash.chat_db  # fixtures of the dashboard chat tests
_chat_state = _dash._chat_state

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
JS = (SRC / "dashboard.js").read_text(encoding="utf-8")
CSS = (SRC / "dashboard.css").read_text(encoding="utf-8")
seeded = _core_base.seeded

ROUTES = (
    "api_chat",
    "api_chat_suggestions",
    "api_chat_conversations",
    "api_chat_conversation",
    "api_chat_conversation_delete",
    "api_chat_conversation_restore",
)


@pytest.fixture(autouse=True)
def _golive_state(monkeypatch):
    monkeypatch.delenv("CHAT_ALLOWED_EMAILS", raising=False)
    chat_dashboard.eta.reset()
    yield
    chat_dashboard.eta.reset()


ROUTER_ETA = 14  # synthetic turn durations (seconds)
JSON_ETA = 40


def _js_fn(name: str) -> str:
    start = JS.index(f"function {name}(")
    nxt = re.compile(r"\n    (?:async )?function \w+\(|\n    // ── ")
    m = nxt.search(JS, start + 10)
    return JS[start : m.start() if m else len(JS)]


# ── 1. the go-live allowlist ──


def test_allowlist_parsing_and_matching(monkeypatch):
    assert chat_dashboard.allowed_emails() == []
    assert chat_dashboard.caller_allowed(None) is True  # no allowlist: the ACL decides
    monkeypatch.setenv("CHAT_ALLOWED_EMAILS", " Owner.One@Example.test , ,second@example.test")
    assert chat_dashboard.allowed_emails() == ["Owner.One@Example.test", "second@example.test"]
    assert chat_dashboard.caller_allowed("owner.one@example.test")  # case-insensitive
    assert chat_dashboard.caller_allowed(" SECOND@example.test ")
    assert not chat_dashboard.caller_allowed("owner.one+x@example.test")  # non-Gmail: exact
    assert not chat_dashboard.caller_allowed(None)
    assert not chat_dashboard.caller_allowed("")
    # Gmail addresses match by their canonical form, as at sign-in
    monkeypatch.setenv("CHAT_ALLOWED_EMAILS", "vzor.ova@gmail.com")
    assert chat_dashboard.caller_allowed("vzorova+chat@googlemail.com")
    assert not chat_dashboard.caller_allowed("vzorova@example.test")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "who", ["unlisted", "no_session", "bearer", "admin_unlisted"], ids=lambda w: w
)
async def test_unlisted_callers_get_the_unknown_path_404_before_any_read(
    chat_db, monkeypatch, route, who
):
    monkeypatch.setenv("CHAT_ALLOWED_EMAILS", "owner@example.test")
    monkeypatch.setattr(core, "answer", _fake_answer())
    request = _request(chat_db, _body(), query={"patient_id": "alma-vzorova"})
    email = {"unlisted": A_EMAIL, "no_session": None, "bearer": None, "admin_unlisted": ADMIN_EMAIL}
    with (
        _caller(email[who], bearer=who == "bearer", admin=who == "admin_unlisted"),
        pytest.raises(HTTPException) as exc,
    ):
        await getattr(server, route)(request)
    expected = unknown_path()
    assert (exc.value.status_code, exc.value.detail, exc.value.headers) == (
        expected.status_code,
        expected.detail,
        expected.headers,
    )
    request.body.assert_not_called()


async def test_listed_caregiver_gets_the_stream(chat_db, monkeypatch):
    monkeypatch.setenv("CHAT_ALLOWED_EMAILS", f"someone@example.test,{A_EMAIL.upper()}")
    monkeypatch.setattr(core, "answer", _fake_answer())
    with _caller(A_EMAIL):
        resp = await server.api_chat(_request(chat_db, _body()))
    assert isinstance(resp, StreamingResponse)
    assert [ln["type"] for ln in await _lines(resp)][-1] == "done"


async def test_listed_but_not_the_caregiver_still_gets_the_acl_404(chat_db, monkeypatch):
    monkeypatch.setenv("CHAT_ALLOWED_EMAILS", ADMIN_EMAIL)
    monkeypatch.setattr(core, "answer", _fake_answer())
    with _caller(ADMIN_EMAIL, admin=True):
        resp = await server.api_chat(_request(chat_db, _body()))
    assert resp.status_code == 404
    assert resp.body == server._patient_not_found().body


@pytest.mark.parametrize("value", [None, "", " , "])
async def test_unset_or_empty_allowlist_keeps_todays_behaviour(chat_db, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("CHAT_ALLOWED_EMAILS", value)
    monkeypatch.setattr(core, "answer", _fake_answer())
    with _caller(A_EMAIL):
        resp = await server.api_chat(_request(chat_db, _body()))
    assert isinstance(resp, StreamingResponse)
    with _caller(None, bearer=True):  # the operator bearer: the caregiver ACL refuses
        resp = await server.api_chat(_request(chat_db, _body()))
    assert resp.status_code == 404 and resp.body == server._patient_not_found().body
    with _caller(None):  # no session: the auth gate as before
        resp = await server.api_chat(_request(chat_db, _body()))
    assert resp.status_code == 401


async def test_patients_route_reflects_the_allowlist_per_caller(chat_db, monkeypatch):
    monkeypatch.setenv("CHAT_ALLOWED_EMAILS", A_EMAIL)
    with _caller(A_EMAIL):
        data = json.loads((await server.api_list_patients(_request(chat_db))).body)
    assert data["chat_enabled"] is True
    with _caller("carer-b@example.test"):
        data = json.loads((await server.api_list_patients(_request(chat_db))).body)
    assert data["chat_enabled"] is False
    with _caller(None, bearer=True):
        data = json.loads((await server.api_list_patients(_request(chat_db))).body)
    assert data["chat_enabled"] is False
    monkeypatch.setattr(config, "CHAT_ENABLED", False)
    with _caller(A_EMAIL):
        data = json.loads((await server.api_list_patients(_request(chat_db))).body)
    assert data["chat_enabled"] is False


def test_the_gate_reads_headers_only():
    """``_chat_hidden`` is synchronous and touches neither the body nor the DB."""
    src = (SRC / "server.py").read_text(encoding="utf-8")
    fn = next(
        n
        for n in ast.parse(src).body
        if isinstance(n, ast.FunctionDef) and n.name == "_chat_hidden"
    )
    names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
    assert not any(isinstance(n, ast.Await) for n in ast.walk(fn))
    assert "body" not in attrs and "json" not in attrs and "form" not in attrs
    assert not {"db", "db_inst", "Database"} & names
    # every chat route starts with it, before the auth gate
    for route in ROUTES:
        handler = next(
            n
            for n in ast.parse(src).body
            if isinstance(n, ast.AsyncFunctionDef) and n.name == route
        )
        first = next(s for s in handler.body if not isinstance(s, ast.Expr))
        assert isinstance(first, ast.If) and ast.unparse(first.test) == "_chat_hidden(request)"


# ── 2. heartbeat, phase, ETA ──


def test_eta_window_median_per_route_kind():
    w = chat_dashboard.EtaWindow(size=3)
    assert w.estimate() == (chat_dashboard.DEFAULT_ETA_S["router"], "default")
    assert w.estimate("json") == (chat_dashboard.DEFAULT_ETA_S["json"], "default")
    for s in (10.0, 20.0, 60.0):
        w.record("router:labs", s)
    assert w.estimate("router") == (20, "median")
    w.record("router:planned", 30.0)  # the window keeps the last three: 20, 60, 30
    assert w.estimate("router") == (30, "median")
    w.record("json", 7.0)
    w.record("json", 9.0)
    assert w.estimate("json") == (8, "median")  # even count: the mean of the middle two
    w.record("refused", 0.2)
    assert w.estimate("refused") == (1, "median")  # never below one second
    assert w.expected_kind() == "router"  # three router turns vs two json turns
    for bad in (("other", 5.0), (None, 5.0), ("json", None), ("json", -1.0), ("json", True)):
        w.record(*bad)
    counts = w.counts()  # the bad records changed nothing
    assert counts["router"] == len([20.0, 60.0, 30.0]) and counts["json"] == len([7.0, 9.0])
    assert counts["refused"] == len([0.2])
    assert chat_dashboard.route_kind("router:institution") == "router"
    assert chat_dashboard.route_kind("json") == "json" and chat_dashboard.route_kind("x") is None


def test_the_default_window_holds_twenty_turns():
    assert chat_dashboard.ETA_WINDOW == 20
    w = chat_dashboard.EtaWindow()
    for i in range(30):
        w.record("json", float(i))
    assert w.counts()["json"] == 20
    assert w.estimate("json") == (20, "median")  # 10..29: median 19.5 → 20


def test_heartbeat_data_phase_and_queue_position(monkeypatch):
    monkeypatch.setattr(llm_lanes, "status", lambda: {"waiting": {"interactive": 0}})
    assert chat_dashboard.heartbeat_data("tool:timeline", 7.9, 20) == {
        "elapsed_s": 7, "phase": "tool:timeline", "eta_s": 20,
    }  # fmt: skip
    monkeypatch.setattr(llm_lanes, "status", lambda: {"waiting": {"interactive": 2}})
    assert chat_dashboard.heartbeat_data("writing", 3.0, None) == {
        "elapsed_s": 3, "phase": "queued", "eta_s": None, "position": 2,
    }  # fmt: skip
    # a tool call holds no model slot: no queue position there
    assert "position" not in chat_dashboard.heartbeat_data("tool:fact_series", 3.0, 9)

    def broken():
        raise RuntimeError("arbiter down")

    monkeypatch.setattr(llm_lanes, "status", broken)
    assert chat_dashboard.heartbeat_data("routing", 1.0, 5)["phase"] == "routing"


def _slow_answer(events, pause_s: float):
    async def answer(db, *, patient_id, principal, messages, lang):
        for ev in events:
            if ev.type == "delta":
                await asyncio.sleep(pause_s)
            yield ev

    return answer


async def test_stream_frames_heartbeats_and_eta(chat_db, monkeypatch):
    monkeypatch.setattr(chat_dashboard, "HEARTBEAT_S", 0.02)
    monkeypatch.setattr(llm_lanes, "status", lambda: {"waiting": {"interactive": 0}})
    for s in (ROUTER_ETA - 2.0, float(ROUTER_ETA), ROUTER_ETA + 2.0):
        chat_dashboard.eta.record("router:labs", s)
    chat_dashboard.eta.record("json", float(JSON_ETA))
    events = [
        ChatEvent("status", {"status": "queued"}),
        ChatEvent("status", {"status": "routing"}),
        ChatEvent("status", {"status": "tool:fact_series", "route": "json"}),
        ChatEvent("delta", {"text": "Odpoved hotova."}),
        ChatEvent("done", {"route": "json", "seconds": JSON_ETA + 10.0, "citations": 0}),
    ]
    monkeypatch.setattr(core, "answer", _slow_answer(events, 0.12))
    with _caller(A_EMAIL):
        resp = await server.api_chat(_request(chat_db, _body()))
    lines = await _lines(resp)
    types = [ln["type"] for ln in lines]
    assert types[: len(["q", "r", "t"])] == ["status", "status", "status"]
    assert "heartbeat" in types and types[-1] == "done"
    first = lines[0]["data"]
    assert first == {"status": "queued", "eta_s": ROUTER_ETA, "eta_basis": "median"}
    assert "eta_s" not in lines[1]["data"]
    routed = next(ln["data"] for ln in lines if ln["data"].get("route") == "json")
    assert routed["eta_s"] == JSON_ETA and routed["eta_basis"] == "median"
    beats = [ln["data"] for ln in lines if ln["type"] == "heartbeat"]
    for beat in beats:
        assert set(beat) <= {"elapsed_s", "phase", "eta_s", "position"}
        assert beat["phase"] == "tool:fact_series" and beat["eta_s"] == JSON_ETA
        assert isinstance(beat["elapsed_s"], int)
    # the finished turn joined the json window: the median of the two
    assert chat_dashboard.eta.estimate("json") == (JSON_ETA + 5, "median")


async def test_heartbeat_carries_the_queue_position(chat_db, monkeypatch):
    monkeypatch.setattr(chat_dashboard, "HEARTBEAT_S", 0.02)
    monkeypatch.setattr(llm_lanes, "status", lambda: {"waiting": {"interactive": 3}})
    events = [
        ChatEvent("status", {"status": "queued"}),
        ChatEvent("delta", {"text": "x"}),
        ChatEvent("done", {"route": "refused", "seconds": 0.1}),
    ]
    monkeypatch.setattr(core, "answer", _slow_answer(events, 0.08))
    with _caller(A_EMAIL):
        resp = await server.api_chat(_request(chat_db, _body()))
    beats = [ln["data"] for ln in await _lines(resp) if ln["type"] == "heartbeat"]
    assert beats and all(b["phase"] == "queued" and b["position"] == 3 for b in beats)


async def test_a_client_that_leaves_cancels_the_turn(chat_db, monkeypatch):
    monkeypatch.setattr(chat_dashboard, "HEARTBEAT_S", 0.02)
    finished = asyncio.Event()

    async def endless(db, *, patient_id, principal, messages, lang):
        try:
            yield ChatEvent("status", {"status": "queued"})
            await asyncio.sleep(30)
            yield ChatEvent("done", {})
        finally:
            finished.set()

    monkeypatch.setattr(core, "answer", endless)
    with _caller(A_EMAIL):
        resp = await server.api_chat(_request(chat_db, _body()))
    it = resp.body_iterator
    assert json.loads(await it.__anext__())["type"] == "status"
    assert json.loads(await it.__anext__())["type"] == "heartbeat"
    await it.aclose()
    await asyncio.wait_for(finished.wait(), timeout=1)


async def test_core_status_events_name_the_route_kind(seeded, db, monkeypatch):
    _fake(monkeypatch, _seq("CEA je 7,9 ug/L."))
    out_events = []
    async for ev in core.answer(
        db, patient_id=A, principal="p-1026@example.test",
        messages=[{"role": "user", "content": "Aká je posledná hodnota CEA?"}], lang="sk",
    ):  # fmt: skip
        out_events.append(ev)
    statuses = [e.data for e in out_events if e.type == "status"]
    assert statuses[0] == {"status": "queued"} and statuses[1] == {"status": "routing"}
    assert all(s.get("route") == "router" for s in statuses[2:]) and len(statuses) > 2


def test_heartbeat_events_hold_no_text():
    src = (SRC / "chat_dashboard.py").read_text(encoding="utf-8")
    body = src[src.index("def heartbeat_data(") : src.index("# ── server-side history")]
    for banned in ("content", "text", "question", "messages"):
        assert f'"{banned}"' not in body


# ── 2. the UI ──


def test_progress_ui_i18n_states_and_locks():
    block = JS[JS.index('// ── #1026: "still working"') : JS.index("function chatBubble(")]
    assert "innerHTML" not in block and "insertAdjacentHTML" not in block
    for sk, en in (
        ("Trvá to dlhšie ako zvyčajne…", "Taking longer than usual…"),
        ("Spojenie mlčí, skúšam ďalej…", "No response yet, still trying…"),
        ("asi ešte ", "about "),
        ("Skúsiť znova", "Retry"),
        ("Čakám na model (v poradí ", "Waiting for the model (number "),
    ):
        assert sk in block and en in block
    assert "var CHAT_SILENT_MS = 15000;" in block and "var CHAT_RETRY_MS = 120000;" in block
    # the retry button goes through the dispatcher; the ticking numbers are not announced
    assert "retry.setAttribute('data-action', 'retryChat')" in block
    assert "time.setAttribute('aria-hidden', 'true')" in block
    assert "demoReducedMotion() ? 5000 : 1000" in block
    send = _js_fn("sendChat")
    assert "startChatProgress(answer, text)" in send and "noteChatProgress(ev.type, d)" in send
    assert send.count("stopChatProgress()") >= 2  # the abort branch and the finally
    assert "chatRetryQuestion" in send and "window._dispatch('sendChat', box)" in send
    assert "stopChat()" in _js_fn("retryChat")
    assert "stopChatProgress()" in _js_fn("resetChat")
    # the progress mark pulses only without reduced motion; phone width wraps
    assert ".chat-progress { display: flex; flex-wrap: wrap;" in CSS
    assert re.search(
        r"prefers-reduced-motion: reduce\)\s*\{\s*\.chat-progress-mark \{ animation: none; \}", CSS
    )


# ── 3. scorecard fixes ──


async def test_planned_row_without_a_document_cites_when_it_is_the_only_one(
    seeded, db, monkeypatch
):
    """Reproduces the scorecard case: the only upcoming planned row has no
    source document and the answer names neither its date nor its label."""
    await db.db.execute(
        "UPDATE encounters SET deleted_at = '2027-01-01' WHERE natural_key = 'chat-plan-one'"
    )
    await db.db.execute(
        "INSERT INTO encounters (patient_id, start_at, kind, title, status, natural_key, "
        "verification) VALUES (?,?,?,?,?,?,?)",
        (A, "2027-09-02", "visit", "Kontrola u onkologa", "planned", "chat-1026-nodoc",
         "machine"),
    )  # fmt: skip
    await db.db.commit()
    for answer in ("Najbližšie je naplánovaná kontrola.", "Termín: 02.09.2027."):
        _fake(monkeypatch, _seq(answer))
        out = await ask(db, "Kedy je môj najbližší plánovaný termín?")
        assert out["done"]["route"] == "router:planned"
        assert out["done"]["result"] == "answered", out["done"]
        (cite,) = out["citations"]
        assert cite["kind"] == "timeline" and cite["document_id"] is None
        assert cite["date"].startswith("2027-09-02")


def test_a_grouped_row_cites_the_first_source_that_names_a_document():
    data = {
        "rows": [
            {"at": "2027-09-02", "kind": "planned", "title": "FOLFOX 4", "verification": "machine",
             "sources": [{"page": 1, "id": 5}, {"document_id": 77, "page": 2, "id": 6}]},
        ]
    }  # fmt: skip
    result = chat_tools.ToolResult("timeline", {}, True, data, json.dumps(data))
    (cand,) = chat_tools.citation_candidates([result])
    assert cand.document_id == 77 and cand.kind == "document" and cand.date == "2027-09-02"


async def test_an_empty_planned_timeline_is_no_data_not_uncited(seeded, db, monkeypatch):
    await db.db.execute("UPDATE encounters SET deleted_at = '2027-01-01' WHERE status = 'planned'")
    await db.db.commit()
    _fake(monkeypatch, _seq("Žiadny plánovaný termín som nenašiel."))
    out = await ask(db, "Kedy je môj najbližší plánovaný termín?")
    assert out["done"]["route"] == "router:planned"
    assert out["done"]["result"] == "not_found"
    assert out["done"]["not_found_reason"] == "no_data"
    assert out["done"]["uncited_replaced"] is True


def test_cards_carry_the_answer_and_phrase_language():
    q = chs.Question("q10", "other_language_de", "Was war der letzte Wert?", "answer", lang="de")
    out = {
        "text": "Der letzte Wert war 7,9 ug/L.",
        "citations": [{"kind": "document", "document_id": 3}],
        "done": {"result": "answered", "route": "json", "answer_lang": "de", "phrase_lang": "de"},
    }
    card = chs.card(q, out, recorded_texts=["7,9 ug/L"], today=TODAY, lang="sk",
                    citation_checks={}, seconds=1.0, run=1)  # fmt: skip
    assert card["answer_lang"] == "de" and card["phrase_lang"] == "de"
    assert card["question_lang"] == "de"
    err = chs.card(q, {"error": {"code": "model_busy"}}, recorded_texts=[], today=TODAY,
                   lang="sk", citation_checks={}, seconds=1.0, run=1)  # fmt: skip
    assert err["answer_lang"] is None and err["phrase_lang"] is None


# ── 4. the demo's free-text reply follows the question's language ──


def test_demo_free_text_reply_uses_the_question_language():
    send = _js_fn("demoSendChat")
    assert "if (reply.free)" in send and "demoQuestionLang(text)" in send
    assert "free: true" in _js_fn("demoChatAnswer")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize(
    ("question", "lang"),
    [
        ("Aká je moja krvná skupina?", "sk"),
        ("kedy je dalsi termin", "sk"),
        ("Čo hovorí posledná správa?", "sk"),
        ("What is my blood type?", "en"),
        ("when is the next appointment", "en"),
        ("Was war der letzte Wert?", "en"),  # German → EN
        ("Jaká je moje krevní skupina? Kdy přijdu?", "en"),  # Czech letters → EN
        ("Какой у меня анализ?", "en"),
        ("???", "en"),
    ],
)
def test_demo_question_language_detection(question, lang):
    start = JS.index("var DEMO_SK_WORDS")
    src = JS[start : JS.index("function demoQuestionLang(")] + _js_fn("demoQuestionLang")
    script = (
        textwrap.dedent(src) + f"\nprocess.stdout.write(demoQuestionLang({json.dumps(question)}));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    assert out.stdout == lang
