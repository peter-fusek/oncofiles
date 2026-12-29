"""#1162: per-task local model routing with per-model lanes.

* ``LOCAL_LLM_MODEL_<TASK>`` (runtime env, empty = ``LOCAL_LLM_MODEL``) routes a
  task to another LiteLLM alias; ``llm.model_for(caller)`` is the one resolver,
  keyed on the ``llm.CALLERS`` codes; an explicit / job ``model`` still wins.
* A route is used only after its alias was found in the LiteLLM model list
  (``validate_routes``: a GET of ``/models``, never a completion); an unknown
  alias logs one ERROR and the task keeps ``LOCAL_LLM_MODEL``.
* With every routing env unset every request body is byte for byte unchanged.
* Lanes per model: the production model keeps the env budget; a routed alias
  gets ``LLM_MODEL_SLOTS`` (JSON, default 1); interactive first within a model.
* Infra fallback: a routed call answered 404 / 400 "model not found / not
  loaded" is sent once more on ``LOCAL_LLM_MODEL`` (production lane, one
  WARNING per task and minute, counted per model); never on 5xx / timeout.
* ``LOCAL_LLM_MODEL_OCR_CHECK``: re-OCR / re-read pass 2 goes to that model
  with the plain user-only prompt (the #1076 second-reader branch).

Fake model server = ``httpx.MockTransport`` (no socket; the network guard
stays on). Synthetic data only: invented model ids, no document content.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path

import httpx
import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, llm_lanes, orientation, reocr, reocr_child
from oncofiles.curated.llm_lanes import BACKGROUND, INTERACTIVE
from tests.test_reocr_compare_model_override import (  # noqa: F401
    BENCH_MODEL,
    PROD_MODEL,
    _inked_pdf,
    lmstudio,
)

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
URL = "http://127.0.0.1:1/v1"
PROD = "invented/production-dense"
MOE = "invented/fast-moe-a3b"
OCR_VLM = "invented/ocr-vlm"
_RealClient = httpx.Client


def _missing() -> httpx.Response:
    """A 404 whose body names the missing model (LM Studio / LiteLLM shape)."""
    return httpx.Response(404, json={"error": {"message": "Model 'invented/x' not found"}})


NO_WAIT = (0.0,)  # one retry delay of no seconds (tests never sleep)
REPRESENTATIVE_CALLERS = (
    "ocr_ingest", "ocr_retry", "orientation", "orientation_probe", "reocr_pass", "reocr_tile",
    "reocr_retry", "classify", "extract_lab", "extract_clinical", "chat", "holding_extract",
    "other", None,
)  # fmt: skip


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def fresh_routing(monkeypatch):
    """Every test starts with nothing routed, fresh per-model arbiters and an
    empty production arbiter; module state is restored afterwards."""
    monkeypatch.setattr(llm, "_ROUTES", {})
    monkeypatch.setattr(llm_lanes, "_ROUTING", {"state": "unconfigured", "routes": {},
                                                 "refused": {}})  # fmt: skip
    monkeypatch.setattr(llm, "_route_errors_logged", set())
    monkeypatch.setattr(llm, "_fallback_logged_at", {})
    monkeypatch.setattr(llm, "_fallback_cooldown_until", {})
    monkeypatch.setattr(llm_lanes, "_ARBITER", llm_lanes.Arbiter())
    monkeypatch.setattr(llm_lanes, "_MODEL_ARBITERS", {})
    monkeypatch.setattr(llm_lanes, "_FALLBACKS", {})
    monkeypatch.setattr(llm_lanes, "_COOLDOWNS", {})
    monkeypatch.setattr(llm_lanes, "_slots_cache", {})
    monkeypatch.setattr(llm_lanes, "_slots_warned", set())
    for name in llm.TASK_ENV.values():
        monkeypatch.setattr(config, name, "")
    monkeypatch.delenv("LLM_MODEL_SLOTS", raising=False)
    monkeypatch.delenv("LLM_INTERACTIVE_HOLD_S", raising=False)


class Server:
    """``GET /models`` (the LiteLLM allowlist) and ``POST /chat/completions``
    (records method, body bytes and parsed body; answers per ``replies``)."""

    def __init__(self, listed=(PROD, MOE, OCR_VLM)):
        self.listed = list(listed)
        self.requests: list[tuple[str, str]] = []
        self.raw: list[bytes] = []
        self.bodies: list[dict] = []
        self.replies: dict[str, httpx.Response | Exception] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in self.listed]})
        self.raw.append(request.content)
        body = json.loads(request.content)
        self.bodies.append(body)
        reply = self.replies.get(body["model"])
        if isinstance(reply, Exception):
            raise reply
        if reply is not None:
            return reply
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 2},
        })  # fmt: skip

    def client(self, **_kw) -> httpx.Client:
        return _RealClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", URL)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", "")
    monkeypatch.setattr(config, "LLM_REASONING_MARKER", False)
    monkeypatch.setattr(llm.httpx, "Client", fake.client)
    return fake


def _route(monkeypatch, **tasks: str) -> dict:
    """Set routing env and validate it against the fake model list."""
    for task, alias in tasks.items():
        monkeypatch.setattr(config, llm.TASK_ENV[task], alias)
    return llm.validate_routes()


def _usage_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "local llm call:" in r.getMessage()]


def _call(caller, **kw):
    return llm.chat("Synthetic system.", "Synthetic question.", caller=caller, **kw)


# ── the resolver ────────────────────────────────────────────────────────────


def test_every_caller_code_belongs_to_one_task_and_every_task_has_its_env():
    assert set(llm.CALLER_TASKS) == set(llm.CALLERS)
    assert {t for t in llm.CALLER_TASKS.values() if t} == set(llm.TASKS)
    assert llm.CALLER_TASKS["other"] is None
    for task, env in llm.TASK_ENV.items():
        assert env == f"LOCAL_LLM_MODEL_{task.upper()}"
        assert hasattr(config, env)  # one runtime env per task
    assert llm.TASK_ENV == {
        "ocr": "LOCAL_LLM_MODEL_OCR",
        "ocr_check": "LOCAL_LLM_MODEL_OCR_CHECK",
        "orientation": "LOCAL_LLM_MODEL_ORIENTATION",
        "classify": "LOCAL_LLM_MODEL_CLASSIFY",
        "extract_lab": "LOCAL_LLM_MODEL_EXTRACT_LAB",
        "extract_clinical": "LOCAL_LLM_MODEL_EXTRACT_CLINICAL",
        "chat": "LOCAL_LLM_MODEL_CHAT",
        "asr": "LOCAL_LLM_MODEL_ASR",  # #1353: speech-to-text, no fallback (curated/asr.py)
    }
    assert {"asr"} == llm.NO_FALLBACK_TASKS


def test_the_routing_env_defaults_to_empty():
    """Each task env is read once from the runtime env with an empty default
    (= LOCAL_LLM_MODEL): the unset-env default is the production configuration."""
    src = (SRC / "config.py").read_text(encoding="utf-8")
    for env in llm.TASK_ENV.values():
        assert f'{env}: str = os.environ.get("{env}", "")' in src


def test_with_nothing_set_every_caller_resolves_to_the_production_model(server):
    assert llm.configured_routes() == {}
    assert llm.validate_routes() == {}
    assert server.requests == []  # nothing configured: not even the model list
    for code in [*llm.CALLERS, None]:
        assert llm.model_for(code) == PROD
        assert llm.lane_model_for(code) is None


def test_a_configured_but_unchecked_route_is_not_used(server, monkeypatch):
    """Fail closed: until the model list confirmed the alias, the production model."""
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", MOE)
    assert llm.configured_routes() == {"chat": MOE}
    assert llm.model_for("chat") == PROD
    _call("chat")
    assert server.bodies[0]["model"] == PROD


def test_a_checked_route_is_used_for_its_callers_only(server, monkeypatch):
    assert _route(monkeypatch, chat=MOE, ocr=OCR_VLM) == {"chat": MOE, "ocr": OCR_VLM}
    assert server.requests == [("GET", "/v1/models")]  # one GET, never a completion
    assert llm.model_for("chat") == llm.model_for("chat_scorecard") == MOE
    for code in ("ocr_ingest", "ocr_retry", "holding_extract", "reocr_pass", "reocr_tile",
                 "reocr_retry", "orientation_probe"):  # fmt: skip
        assert llm.model_for(code) == OCR_VLM, code
    for code in ("orientation", "classify", "extract_lab", "extract_clinical", "other"):
        assert llm.model_for(code) == PROD, code
    assert llm.routing_status() == {
        "state": "validated",
        "routes": {"chat": MOE, "ocr": OCR_VLM},
        "refused": {},
    }


def test_the_zone_decides_like_the_log_line(server, monkeypatch):
    from oncofiles import cloud_guard

    _route(monkeypatch, chat=MOE)
    with cloud_guard.local_only("chat"):
        assert llm.model_for(None) == MOE
        _call(None)
    assert server.bodies[-1]["model"] == MOE


def test_an_alias_not_in_the_model_list_logs_one_error_and_keeps_production(
    server, monkeypatch, caplog
):
    caplog.set_level(logging.ERROR, logger="oncofiles.curated.llm")
    assert _route(monkeypatch, classify="invented/not-listed") == {}
    llm.validate_routes()  # a second check never logs the same refusal again
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "task=classify" in errors[0] and "invented/not-listed" in errors[0]
    assert llm.model_for("classify") == PROD
    assert llm.routing_status()["refused"] == {"classify": "not_in_model_list"}


@pytest.mark.parametrize("bad", ["has space", "a;b", "x" * 201])
def test_an_invalid_alias_is_never_a_route(server, monkeypatch, caplog, bad):
    caplog.set_level(logging.ERROR, logger="oncofiles.curated.llm")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", bad)
    assert llm.configured_routes() == {}
    assert any("LOCAL_LLM_MODEL_CHAT" in r.getMessage() for r in caplog.records)
    assert bad not in caplog.text  # the env name, never the raw value


def test_the_production_alias_is_not_a_route(server, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", PROD)
    assert llm.configured_routes() == {}


def test_nothing_is_routed_without_a_production_model(server, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", MOE)
    assert llm.configured_routes() == {}


def test_install_routes_keeps_known_tasks_and_valid_ids_only(server):
    got = llm.install_routes({"chat": MOE, "nonsense": MOE, "ocr": "bad id", "classify": PROD,
                              "ocr_check": 7})  # fmt: skip
    assert got == {"chat": MOE} == llm.routes()
    assert llm.install_routes(None) == {} == llm.routes()


def test_startup_check_retries_an_unreadable_list_and_never_posts(server, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", MOE)
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        server.requests.append((request.method, request.url.path))
        if calls["n"] < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": [{"id": MOE}]})

    monkeypatch.setattr(llm.httpx, "Client",
                        lambda **kw: _RealClient(transport=httpx.MockTransport(flaky)))  # fmt: skip
    asyncio.run(llm.validate_routes_at_startup(delays=NO_WAIT * 4))
    assert server.requests == [("GET", "/v1/models")] * 3  # GETs only: no warm-up
    assert llm.routes() == {"chat": MOE}
    assert llm.routing_status()["state"] == "validated"


def test_startup_check_gives_up_with_one_error_and_keeps_production(server, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", MOE)
    server.listed = None  # the model list is never readable

    def down(request):
        server.requests.append((request.method, request.url.path))
        raise httpx.ConnectError("down")

    monkeypatch.setattr(llm.httpx, "Client",
                        lambda **kw: _RealClient(transport=httpx.MockTransport(down)))  # fmt: skip
    asyncio.run(llm.validate_routes_at_startup(delays=NO_WAIT * 2))
    assert server.requests == [("GET", "/v1/models")] * 2
    assert llm.routes() == {} and llm.model_for("chat") == PROD
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1 and "never readable" in errors[0].getMessage()


def test_startup_check_sends_nothing_without_a_configured_route(server):
    asyncio.run(llm.validate_routes_at_startup(delays=NO_WAIT))
    assert server.requests == []


def test_the_lifespan_starts_the_check_local_only_and_only_when_configured():
    src = (SRC / "server.py").read_text(encoding="utf-8")
    block = src[
        src.index("# #1162: per-task model routing") : src.index("# #1032: chat over Signal")
    ]
    assert "if llm_route_check.configured():" in block
    assert 'local_only_task("llm_route_validation", llm_route_check.run)()' in block
    assert "await" not in block  # never blocks startup
    # the server never imports the model client itself (#815 page-text lock)
    assert "from oncofiles.curated import llm\n" not in src
    assert "from oncofiles.curated import llm as" not in src


def test_the_route_check_wrapper(server, monkeypatch):
    from oncofiles.curated import llm_route_check

    assert llm_route_check.configured() is False
    asyncio.run(llm_route_check.run())
    assert server.requests == []  # nothing configured: nothing sent
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_CHAT", MOE)
    assert llm_route_check.configured() is True
    asyncio.run(llm_route_check.run())
    assert server.requests == [("GET", "/v1/models")]
    assert llm.routes() == {"chat": MOE}
    assert llm_lanes.status()["routing"] == {"state": "validated", "routes": {"chat": MOE},
                                             "refused": {}}  # fmt: skip


# ── byte-for-byte lock: unset env = today's request ────────────────────────


def _expected_bytes(**payload) -> bytes:
    """What httpx itself sends for this payload (the bytes ``chat`` posted
    before #1162 for the same call)."""
    return httpx.Request("POST", f"{URL}/chat/completions", json=payload).content


@pytest.mark.parametrize("caller", REPRESENTATIVE_CALLERS)
def test_unset_env_request_bytes_are_unchanged(server, caller):
    _call(caller)
    _call(caller, thinking=False, reasoning_marker=True, max_tokens=2000,
          **llm.sampling_profile("qwen_non_thinking"))  # fmt: skip
    plain = _expected_bytes(
        model=PROD, temperature=0.0, max_tokens=llm.REASONING_BUDGET, reasoning_effort="low",
        messages=[{"role": "system", "content": "Synthetic system.\n/no_think"},
                  {"role": "user", "content": "Synthetic question."}],
    )  # fmt: skip
    marked = _expected_bytes(
        model=PROD, temperature=0.7, max_tokens=2000, reasoning_effort="low",
        messages=[{"role": "system", "content": "Synthetic system.\n" + llm.REASONING_OFF_MARKER},
                  {"role": "user", "content": "Synthetic question."}],
        top_p=0.8, top_k=20, presence_penalty=1.5,
        chat_template_kwargs={"enable_thinking": False},
    )  # fmt: skip
    assert server.raw == [plain, marked]


@pytest.mark.parametrize("caller", REPRESENTATIVE_CALLERS)
def test_routing_another_task_leaves_this_callers_bytes_unchanged(server, monkeypatch, caller):
    _call(caller)
    before = list(server.raw)
    other = "ocr_check" if llm.task_for(caller) != "ocr_check" else "chat"
    _route(monkeypatch, **{other: MOE})
    server.raw.clear()
    _call(caller)
    assert server.raw == before


def test_a_configured_but_unchecked_env_changes_no_byte(server, monkeypatch):
    for code in REPRESENTATIVE_CALLERS:
        _call(code)
    before = list(server.raw)
    for env in llm.TASK_ENV.values():
        monkeypatch.setattr(config, env, MOE)
    server.raw.clear()
    for code in REPRESENTATIVE_CALLERS:
        _call(code)
    assert server.raw == before


def test_a_routed_call_differs_only_in_the_model(server, monkeypatch):
    _call("classify", thinking=False, reasoning_marker=True)
    _route(monkeypatch, classify=MOE)
    _call("classify", thinking=False, reasoning_marker=True)
    base, routed = server.bodies[0], server.bodies[-1]
    assert routed["model"] == MOE and base["model"] == PROD
    assert {**routed, "model": PROD} == base


def test_an_explicit_or_job_model_wins_over_the_route(server, monkeypatch):
    _route(monkeypatch, chat=MOE)
    _call("chat", model=BENCH_MODEL)
    with llm.scorecard_call_overrides(model=OCR_VLM):
        _call("chat")
    with llm.scorecard_call_overrides():  # no job model: the route
        _call("chat")
    assert [b["model"] for b in server.bodies] == [BENCH_MODEL, OCR_VLM, MOE]


def test_the_usage_line_names_the_sent_model(server, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="oncofiles.curated.llm")
    _call("classify")
    _route(monkeypatch, classify=MOE)
    _call("classify", thinking=False, reasoning_marker=True)
    first, second = _usage_lines(caplog)
    assert f"model={PROD} caller=classify marker=off" in first
    assert first.endswith("caller=classify marker=off")  # #1044 lines keep their end
    assert second.endswith(f"model={MOE} caller=classify marker=on")
    assert "Synthetic" not in first + second


def test_an_unrouted_call_adds_no_info_keys(server):
    info: dict = {}
    _call("classify", info=info)
    assert "model_used" not in info and "routed_fallback" not in info
    info2: dict = {}
    _call("classify", info=info2, model=BENCH_MODEL)  # an override is not routed either
    assert "model_used" not in info2


def test_a_routed_call_reports_the_model_that_answered(server, monkeypatch):
    _route(monkeypatch, classify=MOE)
    info: dict = {}
    _call("classify", info=info)
    assert info["model_used"] == MOE and "routed_fallback" not in info


# ── lanes per model ─────────────────────────────────────────────────────────


def test_a_routed_call_holds_a_slot_of_its_own_model(server, monkeypatch):
    _route(monkeypatch, classify=MOE)
    prod = llm_lanes.arbiter()
    held = [prod.acquire(BACKGROUND) for _ in range(4)]  # production budget full
    try:
        _call("classify")  # never waits for a production slot
    finally:
        for lease in held:
            lease.release()
    assert llm_lanes.status(model=MOE)["admitted"] == {INTERACTIVE: 0, BACKGROUND: 1}
    assert prod.status()["admitted"] == {INTERACTIVE: 0, BACKGROUND: 4}


def test_a_routed_model_defaults_to_one_slot(server, monkeypatch):
    _route(monkeypatch, chat=MOE)
    lease = llm_lanes.arbiter(MOE).acquire(BACKGROUND)
    try:
        info: dict = {}
        with pytest.raises(llm.LocalLLMLaneBusyError):
            _call("chat", lane="interactive", slot_timeout=0.05, info=info)
        assert info["lane_timeout"] is True
    finally:
        lease.release()
    assert server.bodies == []  # nothing sent without a slot
    assert llm_lanes.status(model=MOE)["slots_total"] == 1


def test_llm_model_slots_sets_a_routed_budget_and_never_the_production_one(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_SLOTS", json.dumps({MOE: 3, PROD: 9}))
    assert llm_lanes.model_settings(MOE)["slots_total"] == 3
    assert llm_lanes.model_settings(MOE)["background_max_while_interactive"] == 2
    assert llm_lanes.model_settings(OCR_VLM)["slots_total"] == 1  # not listed: default
    assert llm_lanes.model_settings(OCR_VLM)["background_max_while_interactive"] == 1
    assert llm_lanes.arbiter(None).status()["slots_total"] == 4  # production: LLM_SLOTS_TOTAL


@pytest.mark.parametrize("raw", ["{not json", "[]", "seven", '"x"'])
def test_invalid_llm_model_slots_warns_once_and_uses_the_defaults(monkeypatch, caplog, raw):
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm_lanes")
    monkeypatch.setenv("LLM_MODEL_SLOTS", raw)
    assert llm_lanes.model_slots() == {}
    assert llm_lanes.model_settings(MOE)["slots_total"] == 1
    llm_lanes.model_slots()
    assert sum("LLM_MODEL_SLOTS" in r.getMessage() for r in caplog.records) == 1


def test_a_bad_llm_model_slots_entry_is_skipped(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm_lanes")
    entries = {MOE: 0, "x": "two", "y": True}  # zero, a string, a bool: skipped
    entries[OCR_VLM] = 3
    monkeypatch.setenv("LLM_MODEL_SLOTS", json.dumps(entries))
    assert llm_lanes.model_slots() == {OCR_VLM: 3}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3


def test_interactive_first_within_a_routed_model(monkeypatch):
    monkeypatch.setenv("LLM_INTERACTIVE_HOLD_S", "0")
    arb = llm_lanes.arbiter(MOE)
    first = arb.acquire(BACKGROUND)
    order: list[str] = []

    def take(lane, name):
        with llm_lanes.slot(lane, model=MOE):
            order.append(name)

    bg = threading.Thread(target=take, args=(BACKGROUND, "bg"), daemon=True)
    bg.start()
    assert _until(lambda: arb.status()["waiting"][BACKGROUND] == 1)
    chat = threading.Thread(target=take, args=(INTERACTIVE, "chat"), daemon=True)
    chat.start()
    assert _until(arb.interactive_waiting)
    first.release()
    bg.join(3)
    chat.join(3)
    assert order == ["chat", "bg"]
    assert llm_lanes.arbiter().status()["admitted"] == {INTERACTIVE: 0, BACKGROUND: 0}


def test_a_routed_model_never_exceeds_its_budget_under_load(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_SLOTS", json.dumps({MOE: 2}))
    monkeypatch.setenv("LLM_BACKGROUND_MAX_WAIT_S", "0.05")
    now = {"n": 0, "peak": 0}
    lock = threading.Lock()

    def work(lane):
        with llm_lanes.slot(lane, model=MOE):
            with lock:
                now["n"] += 1
                now["peak"] = max(now["peak"], now["n"])
            time.sleep(0.01)
            with lock:
                now["n"] -= 1

    threads = [threading.Thread(target=work, args=(INTERACTIVE if i % 3 == 0 else BACKGROUND,),
                                daemon=True) for i in range(18)]  # fmt: skip
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert 1 <= now["peak"] <= 2


def test_a_bench_override_holds_no_slot_but_a_routed_alias_override_does(server, monkeypatch):
    _route(monkeypatch, chat=MOE)
    _call("classify", model=BENCH_MODEL)  # a bench model no task is routed to
    assert BENCH_MODEL not in llm_lanes._MODEL_ARBITERS
    assert BENCH_MODEL not in llm_lanes.status()["models"]
    assert llm_lanes.arbiter().status()["admitted"] == {INTERACTIVE: 0, BACKGROUND: 0}
    _call("classify", model=MOE)  # names a production-routed model: its lane
    assert llm_lanes.status(model=MOE)["admitted"][BACKGROUND] == 1
    assert llm_lanes.arbiter().status()["admitted"] == {INTERACTIVE: 0, BACKGROUND: 0}


def test_status_reports_every_routed_model_and_creates_nothing(server, monkeypatch):
    _route(monkeypatch, chat=MOE)
    _call("chat", lane="interactive")
    st = llm_lanes.status()
    assert set(st["models"]) == {MOE}
    assert st["models"][MOE]["admitted"][INTERACTIVE] == 1
    assert st["models"][MOE]["routed_fallbacks"] == 0 and st["routed_fallbacks"] == 0
    assert st["admitted"] == {INTERACTIVE: 0, BACKGROUND: 0}  # production keys as before
    assert llm_lanes.status(model="invented/never-used")["admitted"][BACKGROUND] == 0
    assert "invented/never-used" not in llm_lanes._MODEL_ARBITERS
    assert llm.lane_status_for("chat")["admitted"][INTERACTIVE] == 1


def test_slots_on_holds_every_model_and_releases_them(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_SLOTS", json.dumps({MOE: 2}))
    with llm_lanes.slots_on([MOE, None, MOE], BACKGROUND, slots=2):
        assert llm_lanes.arbiter().status()["active"][BACKGROUND] == 2
        assert llm_lanes.arbiter(MOE).status()["active"][BACKGROUND] == 2
    assert llm_lanes.arbiter().status()["active"][BACKGROUND] == 0
    assert llm_lanes.arbiter(MOE).status()["active"][BACKGROUND] == 0


def test_checkpoints_look_at_every_model(monkeypatch):
    from oncofiles import holding_extract

    lease = llm_lanes.arbiter(MOE).acquire(BACKGROUND)
    assert llm_lanes.yield_to_interactive(1.0) < 0.05  # nobody waits: at once
    chat = threading.Thread(target=lambda: llm_lanes.slot(INTERACTIVE, model=MOE).__enter__(),
                            daemon=True)  # fmt: skip
    chat.start()
    assert _until(llm_lanes.interactive_waiting)
    assert llm_lanes.interactive_active()
    assert holding_extract.lm_busy(now_mono=0.0) == "interactive_chat"
    threading.Thread(target=lambda: (time.sleep(0.15), lease.release()), daemon=True).start()
    waited = llm_lanes.yield_to_interactive(2.0)
    chat.join(3)
    assert 0.1 <= waited < 2.0


# ── the routed fallback (infra condition) ───────────────────────────────────


def test_a_404_is_retried_once_on_the_production_model(server, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm")
    _route(monkeypatch, classify=MOE)
    server.replies[MOE] = _missing()
    info: dict = {}
    assert _call("classify", info=info, thinking=False, reasoning_marker=True) == "ok"
    first, second = server.bodies
    assert first["model"] == MOE and second["model"] == PROD
    assert {**first, "model": PROD} == second  # the same request otherwise
    assert info["routed_fallback"] is True and info["model_used"] == PROD
    assert "routed_cooldown" not in info
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "task=classify" in warnings[0] and f"alias={MOE}" in warnings[0]
    assert "status=404" in warnings[0] and "Synthetic" not in warnings[0]
    st = llm_lanes.status()
    assert st["models"][MOE]["routed_fallbacks"] == 1 and st["routed_fallbacks"] == 1
    # the retry held a production slot, the first send the routed model's
    assert st["admitted"][BACKGROUND] == 1 and st["models"][MOE]["admitted"][BACKGROUND] == 1


def test_the_fallback_warning_is_per_task_and_minute(server, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm")
    _route(monkeypatch, classify=MOE, chat=MOE)
    monkeypatch.setattr(llm, "ROUTED_FALLBACK_COOLDOWN_S", 0.0)  # every call tries MOE
    server.replies[MOE] = _missing()
    _call("classify")
    _call("chat")
    _call("chat")
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2
    monkeypatch.setattr(llm, "FALLBACK_LOG_INTERVAL_S", 0.0)
    _call("chat")
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3


@pytest.mark.parametrize("message", [
    "Invalid model name passed in model=invented/fast-moe-a3b. Call `/v1/models`",
    "Model 'invented/fast-moe-a3b' not found",
    "model invented/fast-moe-a3b is not loaded",
    "No models loaded. Please load a model in the developer page",
    "model_not_found",
])  # fmt: skip
def test_a_400_saying_the_model_is_missing_falls_back(server, monkeypatch, message):
    _route(monkeypatch, classify=MOE)
    server.replies[MOE] = httpx.Response(400, json={"error": {"message": message}})
    assert _call("classify") == "ok"
    assert [b["model"] for b in server.bodies] == [MOE, PROD]


@pytest.mark.parametrize(("reply", "error"), [
    (httpx.Response(400, json={"error": "context length exceeded: n_ctx 32768"}),
     llm.LocalLLMAnswerError),
    (httpx.Response(400, json={"error": "bad request: temperature out of range"}),
     llm.LocalLLMTransportError),
    (httpx.Response(500, json={"error": "model crashed"}), llm.LocalLLMTransportError),
    (httpx.Response(503, json={"error": "model not loaded yet"}), llm.LocalLLMTransportError),
    (httpx.ReadTimeout("slow"), llm.LocalLLMTransportError),
    (httpx.ConnectError("down"), llm.LocalLLMTransportError),
])  # fmt: skip
def test_no_fallback_on_an_overflow_another_400_a_5xx_or_a_timeout(
    server, monkeypatch, reply, error
):
    _route(monkeypatch, classify=MOE)
    server.replies[MOE] = reply
    with pytest.raises(error):
        _call("classify")
    assert [b["model"] for b in server.bodies] == [MOE]  # sent once, never retried
    assert llm_lanes.status()["routed_fallbacks"] == 0


def test_an_explicit_model_never_falls_back(server, monkeypatch):
    _route(monkeypatch, classify=MOE)
    server.replies[MOE] = _missing()
    server.replies[BENCH_MODEL] = _missing()
    for explicit in (MOE, BENCH_MODEL):  # a routed alias or a bench model, named per call
        with pytest.raises(llm.LocalLLMTransportError):
            _call("classify", model=explicit)
    assert [b["model"] for b in server.bodies] == [MOE, BENCH_MODEL]
    assert llm_lanes.status()["routed_fallbacks"] == 0


def test_a_production_404_is_not_retried(server):
    server.replies[PROD] = httpx.Response(404)
    with pytest.raises(llm.LocalLLMTransportError):
        _call("classify")
    assert len(server.bodies) == 1


def test_the_fallback_waits_for_a_production_slot(server, monkeypatch):
    _route(monkeypatch, chat=MOE)
    server.replies[MOE] = _missing()
    prod = llm_lanes.arbiter()
    held = [prod.acquire(BACKGROUND) for _ in range(4)]
    try:
        info: dict = {}
        with pytest.raises(llm.LocalLLMLaneBusyError):
            _call("chat", lane="interactive", slot_timeout=0.05, info=info)
        assert info["routed_fallback"] is True and info["lane_timeout"] is True
    finally:
        for lease in held:
            lease.release()
    assert [b["model"] for b in server.bodies] == [MOE]


# ── re-OCR: the production second reader (LOCAL_LLM_MODEL_OCR_CHECK) ────────

NAME = "20310611_Synth_611.pdf"


def _read(**kw) -> reocr.Reread:
    return reocr.reread(NAME, _inked_pdf(), "application/pdf", passes=2, doc_ref=611,
                        purpose="reocr", **kw)  # fmt: skip


def _canon(bodies: list[dict]) -> list[str]:
    return [json.dumps(b, sort_keys=True) for b in bodies]


def _roles(body: dict) -> list[str]:
    return [m["role"] for m in body["messages"]]


def test_ocr_check_sends_pass_two_to_its_model_with_the_plain_prompt(lmstudio, caplog):  # noqa: F811
    caplog.set_level(logging.INFO, logger="oncofiles.curated.llm")
    base = _read()
    base_bodies, lmstudio.bodies = lmstudio.bodies, []
    caplog.clear()
    llm.install_routes({"ocr_check": BENCH_MODEL})
    rr = _read()
    bodies = lmstudio.bodies
    assert len(bodies) == len(base_bodies) == 4  # orientation, pass 1, two halves
    assert _canon(bodies[:2]) == _canon(base_bodies[:2])  # untouched
    for body in bodies[2:]:
        assert body["model"] == BENCH_MODEL
        assert _roles(body) == ["user"]
        assert body["messages"][-1]["content"][0]["text"] == reocr.PLAIN_OCR_PROMPT
    second = [r for r in rr.llm_passes if r.get("second_pass")]
    assert len(second) == reocr.second_pass_tiles()
    assert all(r["model"] == BENCH_MODEL and r["ocr_prompt"] == "plain" for r in second)
    assert all("model" not in r for r in rr.llm_passes if not r.get("second_pass"))
    assert rr.engine == PROD_MODEL == base.engine  # pass 1 is the engine
    lines = _usage_lines(caplog)
    assert sum("caller=reocr_check" in line for line in lines) == 2


def test_ocr_check_falls_back_to_production_with_the_plain_prompt(lmstudio, monkeypatch):  # noqa: F811
    llm.install_routes({"ocr_check": BENCH_MODEL})
    real = lmstudio.handler

    def handler(request):
        if request.method == "POST" and json.loads(request.content)["model"] == BENCH_MODEL:
            lmstudio.bodies.append(json.loads(request.content))
            return _missing()
        return real(request)

    monkeypatch.setattr(lmstudio, "handler", handler)
    rr = _read()
    assert rr.error is None
    second = [r for r in rr.llm_passes if r.get("second_pass")]
    assert second and all(r["model"] == PROD_MODEL and r["routed_fallback"] for r in second)
    retried = [b for b in lmstudio.bodies if b["model"] == PROD_MODEL and _roles(b) == ["user"]]
    assert len(retried) == len(second)  # each half once more, still plain, no system


def test_ocr_check_with_whole_page_second_pass(lmstudio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "REOCR_SECOND_PASS_TILES", 1)
    llm.install_routes({"ocr_check": BENCH_MODEL})
    _read()
    assert [b["model"] for b in lmstudio.bodies] == [PROD_MODEL, PROD_MODEL, BENCH_MODEL]


def test_a_compare_second_pass_model_still_wins_over_the_env(lmstudio):  # noqa: F811
    llm.install_routes({"ocr_check": "invented/env-reader"})
    _read(second_pass_model=BENCH_MODEL)
    assert [b["model"] for b in lmstudio.bodies[2:]] == [BENCH_MODEL, BENCH_MODEL]


def test_a_routed_pass_one_names_its_engine_as_local(lmstudio):  # noqa: F811
    llm.install_routes({"ocr": BENCH_MODEL})
    rr = _read()
    models = [b["model"] for b in lmstudio.bodies]
    assert models[0] == PROD_MODEL  # the orientation question: not routed
    assert set(models[1:]) == {BENCH_MODEL}  # pass 1 and the halves: the OCR model
    assert rr.engine == f"local:{BENCH_MODEL}"
    assert reocr.is_local_engine(rr.engine)
    assert all(r["model"] == BENCH_MODEL for r in rr.llm_passes if r.get("pass") == 1)


def test_child_lane_models():
    assert reocr.child_lane_models(2) == {None}
    llm.install_routes({"ocr": OCR_VLM, "ocr_check": MOE})
    assert reocr.child_lane_models(2) == {None, OCR_VLM, MOE}
    assert reocr.child_lane_models(1) == {None, OCR_VLM}  # one pass: no check model
    # a dry-run bench override on pass 1 holds no routed OCR lane
    assert reocr.child_lane_models(1, model=BENCH_MODEL) == {None}
    assert reocr.child_lane_models(2, model=BENCH_MODEL, second_pass_model=BENCH_MODEL) == {None}


def test_the_child_header_carries_routes_only_when_routed(monkeypatch):
    sent: list[bytes] = []
    held: list[set] = []

    class _Proc:
        returncode = 0
        stderr = b""
        stdout = json.dumps({"pages": ["x"], "method": "vision2", "engine": "e"}).encode()

    def run(cmd, *, input, **kw):
        sent.append(input)
        held.append({k for k, a in [(None, llm_lanes.arbiter()),
                                    *llm_lanes._MODEL_ARBITERS.items()]
                     if a.status()["active"][BACKGROUND]})  # fmt: skip
        return _Proc()

    monkeypatch.setattr("subprocess.run", run)
    reocr.reread_isolated("a.pdf", b"%PDF-x", passes=2, doc_ref=1)
    llm.install_routes({"ocr_check": MOE})
    reocr.reread_isolated("a.pdf", b"%PDF-x", passes=2, doc_ref=1)
    default, routed = (json.loads(s.split(b"\n", 1)[0]) for s in sent)
    assert "routes" not in default
    assert routed["routes"] == {"ocr_check": MOE}
    assert {k: v for k, v in routed.items() if k != "routes"} == default
    assert held == [{None}, {None, MOE}]  # the parent held the check model's lane too


def test_the_child_installs_the_header_routes(monkeypatch, capsys):
    import io
    import sys

    seen: dict = {}

    def fake_reread(name, content, mime="", **kw):
        seen["routes"] = llm.routes()
        return reocr.Reread(["x"], "vision2", "e")

    monkeypatch.setattr(reocr, "reread", fake_reread)
    header = {"name": "a.pdf", "mime": "", "passes": 2, "purpose": "reocr",
              "routes": {"ocr_check": MOE, "bogus": MOE}}  # fmt: skip
    stdin = type("S", (), {"buffer": io.BytesIO(json.dumps(header).encode() + b"\n%PDF")})()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["reocr_child"])
    assert reocr_child.main() == 0
    assert seen["routes"] == {"ocr_check": MOE}
    capsys.readouterr()


def test_the_child_inherits_the_per_model_budgets_but_no_secret():
    env = reocr_child.child_env({"LLM_MODEL_SLOTS": "{}", "LOCAL_LLM_MODEL_OCR": OCR_VLM,
                                 "MCP_BEARER_TOKEN": "x", "LLM_SLOTS_TOTAL": "2"})  # fmt: skip
    assert env == {
        "LLM_MODEL_SLOTS": "{}",
        "LOCAL_LLM_MODEL_OCR": OCR_VLM,
        **reocr_child.NO_DOTENV,
    }


def test_compare_settings_show_the_env_second_reader_but_not_as_an_override(server):
    from oncofiles.tools import curated as tool

    assert "second_pass_model" not in tool._compare_settings(None)
    llm.install_routes({"ocr_check": MOE})
    out = tool._compare_settings(None)
    assert out["second_pass_model"] == MOE and out["overrides"] == {}
    job = tool._compare_settings(None, second_pass_model=BENCH_MODEL)
    assert job["second_pass_model"] == job["overrides"]["second_pass_model"] == BENCH_MODEL


# ── provenance ─────────────────────────────────────────────────────────────


def test_engine_name():
    assert llm.engine_name(llm.model_id()) == llm.model_id()
    assert llm.engine_name("glm-like") == "local:glm-like"
    assert llm.engine_name("local:glm-like") == "local:glm-like"


def test_ingest_cache_key_is_unchanged_until_routed(server):
    before = extract.ingest_config()
    assert before["model"] == PROD and "orientation_model" not in before
    assert list(before) == ["ocr_version", "ingest_mode", "retry_mode", "orientation",
                            "model", "dpi"]  # fmt: skip
    llm.install_routes({"ocr": OCR_VLM})
    routed = extract.ingest_config()
    assert routed["model"] == OCR_VLM and routed["orientation_model"] == PROD
    llm.install_routes({"ocr": OCR_VLM, "orientation": OCR_VLM})
    assert "orientation_model" not in extract.ingest_config()


def test_ingest_engine(server):
    assert extract.vision_engine({}) == PROD
    assert extract.vision_engine({OCR_VLM: 3, PROD: 1}) == f"local:{OCR_VLM}"
    assert extract.vision_engine({OCR_VLM: 1, PROD: 1}) == PROD  # a tie: production


def test_ingest_counts_routed_transcriptions(server, monkeypatch):
    llm.install_routes({"ocr": OCR_VLM})
    monkeypatch.setattr(config, "OCR_ORIENTATION", "off")
    page = httpx.Response(200, json={
        "choices": [{"message": {"content": "Synthetic page text " * 20},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 50},
    })  # fmt: skip
    server.replies[OCR_VLM] = page
    v = extract._vision_pages([_png()])
    assert v.routed_models == {OCR_VLM: 1}
    assert {b["model"] for b in server.bodies} == {OCR_VLM}


def test_scorecards_record_a_routed_model_as_their_definition(server):
    from oncofiles.curated import classify_scorecard as csc
    from oncofiles.tools import curated as tool

    assert csc.versions(sampling="greedy")["model"] == PROD
    assert tool._extract_route_label() is None
    llm.install_routes({"classify": MOE, "extract_lab": MOE})
    assert csc.versions(sampling="greedy")["model"] == MOE
    assert tool._extract_route_label() == f"extract_lab={MOE};extract_clinical={PROD}"
    llm.install_routes({"extract_lab": MOE, "extract_clinical": MOE})
    assert tool._extract_route_label() == MOE


def test_orientation_record_names_a_routed_model(server):
    llm.install_routes({"orientation": MOE})
    server.replies[MOE] = httpx.Response(200, json={
        "choices": [{"message": {"content": '{"orientation": "upright", "confident": true}'},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3},
    })  # fmt: skip
    record: dict = {}
    orientation.ask_rotation(_png(), record=record)
    assert record["model"] == MOE and "routed_fallback" not in record
    unrouted: dict = {}
    llm.install_routes({})
    server.replies.pop(MOE)
    orientation.ask_rotation(_png(), record=unrouted)
    assert "model" not in unrouted


# ── helpers ────────────────────────────────────────────────────────────────


def _png() -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=200, height=280)
    black = (0.0,) * 3
    page.draw_rect(page.rect * 0.5, color=black, fill=black)
    png = page.get_pixmap(dpi=36).tobytes("png")
    doc.close()
    return png


def _until(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False
