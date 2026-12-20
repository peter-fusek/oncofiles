"""#1203: startup check of the configured model ids against the gateway model
list, and gateway refusal counters per caller code.

Fake gateway = ``httpx.MockTransport`` (no socket; the network guard stays
on). Synthetic data only: invented model ids and keys, no document content.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest

from oncofiles import config
from oncofiles.curated import llm, llm_config, llm_lanes
from tests.test_one_scheduler_per_process import OPERATOR_TOKEN, _request

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
URL = "http://127.0.0.1:1/v1"
PROD = "invented/production-alias"
OCR = "invented/ocr-alias"
SLOT_MODEL = "invented/slot-alias"
KEY = "sk-synthetic-gateway-key-1203"
_RealClient = httpx.Client


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    llm_config._reset_for_tests()
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", URL)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", KEY)
    monkeypatch.setattr(config, "LOCAL_LLM_ALLOWED_HOSTS", "")
    for env in llm.TASK_ENV.values():
        monkeypatch.setattr(config, env, "", raising=False)
    monkeypatch.delenv(llm_lanes.MODEL_SLOTS_ENV, raising=False)
    monkeypatch.setattr(llm, "_refusals_logged", set())
    yield
    llm_config._reset_for_tests()


class Gateway:
    """Records requests; answers ``/models`` with ``ids`` (or ``models_resp``)
    and completions with ``chat_status``."""

    def __init__(self, ids=(), *, models_resp=None, chat_status=200, chat_body=None):
        self.ids = list(ids)
        self.models_resp = models_resp
        self.chat_status = chat_status
        self.chat_body = chat_body
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/models"):
            if self.models_resp is not None:
                return self.models_resp
            return httpx.Response(200, json={"data": [{"id": i} for i in self.ids]})
        if self.chat_status != 200:
            return httpx.Response(self.chat_status, json=self.chat_body or {"error": "denied"})
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        )

    def client(self) -> httpx.Client:
        return _RealClient(transport=httpx.MockTransport(self))


# ── the check ───────────────────────────────────────────────────────────────


def test_ok_when_every_configured_id_is_listed(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_OCR", OCR)
    monkeypatch.setenv(llm_lanes.MODEL_SLOTS_ENV, json.dumps({SLOT_MODEL: 2}))
    gw = Gateway([PROD, OCR, SLOT_MODEL, "invented/unused"])
    out = llm_config.check(client=gw.client())
    assert out["state"] == "ok" and out["configured"] == 3
    assert llm_config.status()["state"] == "ok"
    assert len(gw.requests) == 1
    req = gw.requests[0]
    assert req.method == "GET" and str(req.url) == f"{URL}/models"
    assert req.headers["authorization"] == f"Bearer {KEY}"


def test_missing_ids_are_reported_by_env_name_with_one_error(monkeypatch, caplog):
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_OCR_CHECK", OCR)
    monkeypatch.setenv(llm_lanes.MODEL_SLOTS_ENV, json.dumps({SLOT_MODEL: 1}))
    gw = Gateway([OCR])  # LOCAL_LLM_MODEL and the slots alias are not listed
    with caplog.at_level(logging.INFO, logger="oncofiles.curated.llm_config"):
        out = llm_config.check(client=gw.client())
    assert out["state"] == "model_unknown"
    assert out["missing"] == ["LOCAL_LLM_MODEL", f"LLM_MODEL_SLOTS[{SLOT_MODEL}]"]
    assert out["missing_ids"] == [PROD, SLOT_MODEL]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    msg = errors[0].getMessage()
    assert "LOCAL_LLM_MODEL" in msg and "model_unknown" in msg
    assert KEY not in caplog.text and URL not in caplog.text


@pytest.mark.parametrize(
    ("resp", "code"),
    [
        (httpx.Response(403, json={"error": "no"}), "http_403"),
        (httpx.Response(500, text="boom"), "http_500"),
        (httpx.Response(200, text="not json"), "bad_payload"),
        (httpx.Response(200, json={"data": [{"name": "x"}]}), "bad_payload"),
    ],
)
def test_unreadable_list_is_unchecked_with_a_code(resp, code):
    out = llm_config.check(client=Gateway(models_resp=resp).client())
    assert out == {**out, "state": "unchecked", "code": code}
    assert "missing" not in out


def test_unreachable_gateway_is_unchecked_and_not_retried():
    calls = []

    def boom(request):
        calls.append(request)
        raise httpx.ConnectError("refused")

    out = llm_config.check(client=_RealClient(transport=httpx.MockTransport(boom)))
    assert out["state"] == "unchecked" and out["code"] == "unreachable"
    assert len(calls) == 1  # no retry


def test_public_host_is_refused_before_any_call(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "https://api.example.com/v1")
    gw = Gateway([PROD])
    out = llm_config.check(client=gw.client())
    assert out["state"] == "unchecked" and out["code"] == "host_refused"
    assert gw.requests == []


def test_nothing_configured_sends_nothing(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "")
    gw = Gateway([PROD])
    assert llm_config.check(client=gw.client())["code"] == "not_configured"
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", PROD)
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "")
    assert llm_config.check(client=gw.client())["code"] == "not_configured"
    assert gw.requests == []


def test_check_never_raises(monkeypatch):
    def broken():
        raise RuntimeError("synthetic")

    monkeypatch.setattr(llm_config, "configured_ids", broken)
    assert llm_config.check()["code"] == "error"


def test_startup_check_runs_once_in_a_thread(monkeypatch):
    seen = []
    monkeypatch.setattr(llm_config, "check", lambda: seen.append(1) or {"state": "ok"})
    assert asyncio.run(llm_config.check_at_startup(delay=0)) == {"state": "ok", "attempts": 1}
    assert seen == [1]


NO_WAIT = (0.0,)


def _scripted(monkeypatch, results):
    calls = []

    def fake():
        calls.append(1)
        return llm_config._record(results[min(len(calls), len(results)) - 1])

    monkeypatch.setattr(llm_config, "check", fake)
    return calls


def test_unreachable_gateway_is_checked_again_until_ok(monkeypatch):
    """#1535: a gateway restarting during startup recovers without a restart."""
    calls = _scripted(
        monkeypatch,
        [
            {"state": "unchecked", "code": "unreachable"},
            {"state": "unchecked", "code": "http_503"},
            {"state": "ok", "configured": 1},
        ],
    )
    result = asyncio.run(
        llm_config.check_at_startup(delay=0, recheck_delays=NO_WAIT * 2, recheck_interval=0.0)
    )
    assert result["state"] == "ok" and result["attempts"] == 3
    assert len(calls) == 3
    status = llm_config.status()
    assert status["state"] == "ok" and status["attempts"] == 3


def test_recheck_falls_back_to_the_interval(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(llm_config.asyncio, "sleep", fake_sleep)
    _scripted(monkeypatch, [{"state": "unchecked", "code": "error"}] * 4 + [{"state": "ok"}])
    first, backoff, interval = 1.5, (2.5, 3.5), 9.5
    asyncio.run(
        llm_config.check_at_startup(delay=first, recheck_delays=backoff, recheck_interval=interval)
    )
    assert sleeps == [first, *backoff, interval, interval]


@pytest.mark.parametrize(
    "final",
    [
        {"state": "model_unknown", "missing": ["LOCAL_LLM_MODEL"]},
        {"state": "unchecked", "code": "not_configured"},
        {"state": "unchecked", "code": "host_refused"},
    ],
)
def test_final_results_are_not_rechecked(monkeypatch, final):
    calls = _scripted(monkeypatch, [final, {"state": "ok"}])
    result = asyncio.run(
        llm_config.check_at_startup(delay=0, recheck_delays=NO_WAIT, recheck_interval=0.0)
    )
    assert result["state"] == final["state"] and len(calls) == 1


def test_status_is_pending_before_a_check():
    assert llm_config.status()["state"] == "pending"


def test_lifespan_starts_the_check_local_only_without_waiting():
    src = (SRC / "server.py").read_text(encoding="utf-8")
    life = src[src.index("async def lifespan") :]
    block = life[life.index("# #1203") : life.index("# #1032: chat over Signal")]
    assert 'local_only_task("llm_config_check", llm_config.check_at_startup)()' in block
    assert "asyncio.create_task(" in block and "await" not in block


# ── refusal counters ───────────────────────────────────────────────────────


@pytest.mark.parametrize("status", [401, 403, 404])
def test_gateway_refusals_are_counted_per_caller(status):
    gw = Gateway(chat_status=status)
    for _ in range(2):
        with pytest.raises(llm.LocalLLMTransportError):
            llm.chat("sys", "hi", client=gw.client(), caller="classify")
    with pytest.raises(llm.LocalLLMTransportError):
        llm.chat("sys", "hi", client=gw.client(), caller="not-a-code")
    out = llm_config.gateway_refusals()
    assert out == {
        "total": 3,
        "by_caller": {"classify": {str(status): 2}, "other": {str(status): 1}},
    }


def test_context_overflow_400_and_5xx_are_not_refusals():
    over = Gateway(chat_status=400, chat_body={"error": "context length exceeded"})
    with pytest.raises(llm.LocalLLMAnswerError):
        llm.chat("sys", "hi", client=over.client(), caller="chat")
    with pytest.raises(llm.LocalLLMTransportError):
        llm.chat("sys", "hi", client=Gateway(chat_status=503).client(), caller="chat")
    llm.chat("sys", "hi", client=Gateway().client(), caller="chat")
    assert llm_config.gateway_refusals() == {"total": 0, "by_caller": {}}
    bad = Gateway(chat_status=400, chat_body={"error": "invalid model name"})
    with pytest.raises(llm.LocalLLMTransportError):
        llm.chat("sys", "hi", client=bad.client(), caller="chat")
    assert llm_config.gateway_refusals()["by_caller"] == {"chat": {"400": 1}}


def test_counting_never_changes_the_request_body():
    ok, refused = Gateway(), Gateway(chat_status=403)
    llm.chat("sys", "hi", client=ok.client(), caller="extract_lab")
    with pytest.raises(llm.LocalLLMTransportError):
        llm.chat("sys", "hi", client=refused.client(), caller="extract_lab")
    assert ok.requests[0].content == refused.requests[0].content


# ── operator /readiness (static bearer, as a postdeploy script calls it) ──


async def test_readiness_serves_both_blocks_to_the_static_bearer(monkeypatch):
    import oncofiles.server as server

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL_OCR", OCR)
    llm_config.check(client=Gateway([OCR]).client())
    llm_config.note_gateway_refusal("chat", 403)

    request, _ = _request(operator=True)
    body = json.loads((await server.readiness(request)).body)
    assert body["llm_config"]["state"] == "model_unknown"
    assert body["llm_config"]["missing"] == ["LOCAL_LLM_MODEL"]
    assert body["llm_gateway_refusals"] == {"total": 1, "by_caller": {"chat": {"403": 1}}}
    assert KEY not in json.dumps(body) and URL not in json.dumps(body)

    public, _ = _request(operator=False)
    pub = json.loads((await server.readiness(public)).body)
    assert "llm_config" not in pub and "llm_gateway_refusals" not in pub


def test_health_does_not_serve_the_blocks():
    src = (SRC / "server.py").read_text(encoding="utf-8")
    start = src.index('@mcp.custom_route("/health"')
    end = src.index("@mcp.custom_route", start + 10)
    health = src[start:end]
    assert "llm_config" not in health and "gateway_refusals" not in health
