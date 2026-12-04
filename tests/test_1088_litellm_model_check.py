"""#1088: the scorecards' per-job ``model`` override check behind LiteLLM.

``LOCAL_LLM_BASE_URL`` is the LiteLLM proxy, and the app cannot reach LM
Studio itself (firewalled, loopback only, no token). ``llm.model_refusal``
therefore reads LiteLLM's OpenAI-compatible ``GET {base}/models`` with
``LOCAL_LLM_API_KEY``: exactly the aliases this key may use, the
infra-owned allowlist that keeps an override from JIT-loading a large model.
In the list → allowed; not in it → ``model_not_allowed``; list unavailable or
malformed → ``model_state_unknown``. Never a completion, never LiteLLM's
``/health`` (it calls every model), never LM Studio's native list.

A fake LiteLLM HTTP server on 127.0.0.1 (the network guard allows loopback
only). Invented model ids only.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from oncofiles import config
from oncofiles.curated import llm

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
KEY = "sk-litellm-invented-1088"
ALLOWED = ["prod", "bench-vision", "qwen/qwen3.9-vl-30b-mlx"]  # invented aliases


class FakeLiteLLM:
    """A tiny JSON server on 127.0.0.1: ``routes[path] = (status, body)``;
    every request is recorded as ``(method, path, headers, body)``."""

    def __init__(self):
        self.routes: dict[str, tuple[int, object]] = {}
        self.requests: list[tuple[str, str, dict, bytes]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                fake.requests.append((self.command, self.path, dict(self.headers), body))
                status, payload = fake.routes.get(self.path, (404, {"error": "not found"}))
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802 (http.server's method name)
                self._answer()

            def do_POST(self):  # noqa: N802
                self._answer()

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def paths(self) -> list[str]:
        return [p for _m, p, _h, _b in self.requests]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def litellm(monkeypatch):
    fake = FakeLiteLLM()
    fake.routes["/v1/models"] = (200, {"object": "list", "data": [
        {"id": m, "object": "model", "owned_by": "openai"} for m in ALLOWED]})  # fmt: skip
    fake.routes["/v1/chat/completions"] = (200, {
        "choices": [{"message": {"content": "{\"ok\": true}"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    })  # fmt: skip
    fake.routes["/health"] = (200, {"healthy_endpoints": []})
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", f"{fake.url}/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", KEY)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "prod")
    monkeypatch.setattr(config, "LLM_REASONING_MARKER", False)
    yield fake
    fake.close()


def _only_the_list_was_asked(fake):
    assert fake.paths() == ["/v1/models"]  # never /health, a completion or /api/v0


@pytest.mark.parametrize("model", ["bench-vision", "qwen/qwen3.9-vl-30b-mlx"])
def test_an_allowlisted_alias_passes(litellm, model):
    assert llm.model_refusal(model) is None
    _only_the_list_was_asked(litellm)
    (_m, _p, headers, _b) = litellm.requests[0]
    assert headers.get("Authorization") == f"Bearer {KEY}"


@pytest.mark.parametrize("model", ["big-unlisted", "Bench-Vision", "qwen/qwen3.9-vl-72b-mlx"])
def test_an_alias_outside_the_list_is_not_allowed(litellm, model):
    assert llm.model_refusal(model) == "model_not_allowed"  # exact id match only
    _only_the_list_was_asked(litellm)


def test_an_empty_list_allows_nothing(litellm):
    litellm.routes["/v1/models"] = (200, {"object": "list", "data": []})
    assert llm.model_refusal("prod") == "model_not_allowed"


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
def test_list_unavailable_fails_closed(litellm, status):
    litellm.routes["/v1/models"] = (status, {"error": "x"})
    assert llm.model_refusal("bench-vision") == "model_state_unknown"
    _only_the_list_was_asked(litellm)


@pytest.mark.parametrize(
    "body",
    [
        {"data": "nope"},
        {"nodata": []},
        ["bench-vision"],
        {"data": ["bench-vision"]},
        {"data": [{"id": "bench-vision"}, {"name": "x"}]},  # one malformed entry
        {"data": [{"id": ""}]},
        {"data": [{"id": 5}]},
        b"not json",
    ],
)
def test_malformed_list_fails_closed(litellm, body):
    litellm.routes["/v1/models"] = (200, body)
    assert llm.model_refusal("bench-vision") == "model_state_unknown"


def test_unreachable_proxy_fails_closed(litellm, monkeypatch):
    url = litellm.url
    litellm.close()
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", f"{url}/v1")
    assert llm.model_refusal("bench-vision") == "model_state_unknown"


def test_a_public_base_url_is_refused_before_any_request(litellm, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "https://api.example.com/v1")
    assert llm.model_refusal("bench-vision") == "model_state_unknown"
    assert litellm.requests == []


def test_the_key_is_never_logged(litellm, caplog):
    litellm.routes["/v1/models"] = (401, {"error": f"bad key {KEY}"})
    with caplog.at_level(logging.DEBUG):
        assert llm.model_refusal("bench-vision") == "model_state_unknown"
    assert KEY not in caplog.text
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("oncofiles"))
    assert "model_state_unknown" in ours
    assert "127.0.0.1" not in ours  # our lines carry codes only, no URL


def test_production_request_body_is_unchanged(litellm):
    llm.chat("SYS", "USER")
    ((_m, path, headers, body),) = litellm.requests
    assert path == "/v1/chat/completions"
    assert headers.get("Authorization") == f"Bearer {KEY}"
    assert json.loads(body) == {
        "model": "prod",
        "temperature": 0.0,
        "max_tokens": llm.REASONING_BUDGET,
        "reasoning_effort": "low",
        "messages": [
            {"role": "system", "content": "SYS\n" + llm.NO_THINK},
            {"role": "user", "content": "USER"},
        ],
    }


def test_no_lm_studio_native_call_and_no_litellm_health_in_the_source():
    """The model check never asks LM Studio's native list (unreachable from the
    app) nor LiteLLM's /health (it sends a call to every model)."""
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "/api/v0/" not in text, path
    llm_src = (SRC / "curated" / "llm.py").read_text(encoding="utf-8")
    assert '"/health' not in llm_src and "'/health" not in llm_src
    assert "NATIVE_BASE_URL" not in (SRC / "config.py").read_text(encoding="utf-8")
