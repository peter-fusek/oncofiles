"""#1137: caller and lane tags in the LiteLLM ``metadata`` of every request.

With ``LOCAL_LLM_SEND_CALLER_TAGS`` the request body gets exactly one extra
key, ``metadata`` = ``{"tags": ["caller:<code>", "lane:<lane>"]}``, codes only
(``llm.CALLERS``, ``llm_lanes.LANES``). Off (the default), the body is
byte-identical to before. Fake server = ``httpx.MockTransport``; synthetic data.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import httpx
import pytest

from oncofiles import cloud_guard, config
from oncofiles.curated import llm, llm_lanes

URL = "http://127.0.0.1:1234/v1"
MODEL = "synthetic-model-2027"
BASE_KEYS = {"model", "temperature", "max_tokens", "reasoning_effort", "messages"}
_RealClient = httpx.Client


class _Server:
    def __init__(self):
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2},
        })  # fmt: skip

    def client(self, **_kw) -> httpx.Client:
        return _RealClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def server(monkeypatch):
    fake = _Server()
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", URL)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", MODEL)
    monkeypatch.setattr(config, "LLM_REASONING_MARKER", False)
    monkeypatch.setattr(llm.httpx, "Client", fake.client)
    # A private arbiter: an interactive call here must not leave the process-wide
    # one "interactive active" (hold window) for later tests.
    monkeypatch.setattr(llm_lanes, "_ARBITER", llm_lanes.Arbiter())
    return fake


def _tags_on(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(config, "LOCAL_LLM_SEND_CALLER_TAGS", on)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("true", True), (" TRUE ", True), ("1", False), ("yes", False)],
)
def test_off_by_default_in_config(value, expected):
    env = {k: v for k, v in os.environ.items() if k != "LOCAL_LLM_SEND_CALLER_TAGS"}
    if value is not None:
        env["LOCAL_LLM_SEND_CALLER_TAGS"] = value
    out = subprocess.run(
        [sys.executable, "-c",
         "from oncofiles import config; print(config.LOCAL_LLM_SEND_CALLER_TAGS)"],
        env=env, capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert out.stdout.strip() == str(expected)


def test_absent_when_the_env_is_off(server, monkeypatch):
    _tags_on(monkeypatch, False)
    llm.chat("Synthetic system.", "Synthetic question 2027.", caller="classify")
    llm.chat("Synthetic system.", "Synthetic question 2027.", lane="interactive", caller="chat")
    for body in server.bodies:
        assert set(body) == BASE_KEYS
        assert "metadata" not in body and "caller" not in json.dumps(body)


def test_tags_present_when_on_and_nothing_else_changes(server, monkeypatch):
    _tags_on(monkeypatch, False)
    llm.chat("Synthetic system.", "Synthetic question 2027.", caller="classify")
    _tags_on(monkeypatch, True)
    llm.chat("Synthetic system.", "Synthetic question 2027.", caller="classify")
    off, on = server.bodies
    assert set(on) == BASE_KEYS | {"metadata"}
    assert on["metadata"] == {"tags": ["caller:classify", "lane:background"]}
    assert {k: v for k, v in on.items() if k != "metadata"} == off


def test_interactive_lane_tag(server, monkeypatch):
    _tags_on(monkeypatch, True)
    llm.chat("S.", "U.", lane="interactive", caller="chat")
    assert server.bodies[0]["metadata"] == {"tags": ["caller:chat", "lane:interactive"]}


@pytest.mark.parametrize("bad", ["nonsense", "", "OCR_INGEST", "patient 1234", "x" * 300])
def test_an_unknown_caller_is_tagged_other(server, monkeypatch, bad):
    _tags_on(monkeypatch, True)
    llm.chat("S.", "U.", caller=bad)
    assert server.bodies[0]["metadata"] == {"tags": ["caller:other", "lane:background"]}


def test_the_resolved_zone_caller_is_tagged(server, monkeypatch):
    _tags_on(monkeypatch, True)
    with cloud_guard.local_only("holding_extract"):
        llm.chat("S.", "U.")
    with cloud_guard.local_only("chat"), llm.scorecard_call_overrides():
        llm.chat("S.", "U.", lane="interactive")  # the scorecard forces background
    first, second = (b["metadata"]["tags"] for b in server.bodies)
    assert first == ["caller:holding_extract", "lane:background"]
    assert second == ["caller:chat_scorecard", "lane:background"]


def test_metadata_carries_only_allowlisted_codes():
    allowed = {f"caller:{c}" for c in llm.CALLERS} | {f"lane:{lane}" for lane in llm_lanes.LANES}
    for code in [*llm.CALLERS, "unknown", "", "a@b.c"]:
        for lane in llm_lanes.LANES:
            meta = llm.caller_tags_metadata(code, lane)
            assert set(meta) == {"tags"}
            assert len(meta["tags"]) == 2 and set(meta["tags"]) <= allowed
    with pytest.raises(ValueError):
        llm.caller_tags_metadata("chat", "urgent")


ROUTED = "invented/routed-reader-2027"


def test_a_routed_call_and_its_fallback_carry_the_same_tags(server, monkeypatch):
    """#1162: the tags name the caller code and the lane class, never the model:
    a routed request, its one fallback on the production model and a call in
    the fallback cooldown all carry the same two tags; only ``model`` differs."""
    monkeypatch.setattr(llm, "_ROUTES", {})
    monkeypatch.setattr(llm, "_fallback_logged_at", {})
    monkeypatch.setattr(llm, "_fallback_cooldown_until", {})
    monkeypatch.setattr(llm_lanes, "_MODEL_ARBITERS", {})
    monkeypatch.setattr(llm_lanes, "_FALLBACKS", {})
    monkeypatch.setattr(llm_lanes, "_COOLDOWNS", {})
    monkeypatch.setattr(llm_lanes, "_slots_cache", {})
    llm.install_routes({"classify": ROUTED})
    tags = {"tags": ["caller:classify", "lane:background"]}

    _tags_on(monkeypatch, True)
    llm.chat("S.", "U.", caller="classify")
    assert server.bodies[-1]["model"] == ROUTED and server.bodies[-1]["metadata"] == tags

    def missing(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        server.bodies.append(body)
        if body["model"] == ROUTED:
            return httpx.Response(404, json={"error": {"message": "Model not found"}})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 2},
        })  # fmt: skip

    monkeypatch.setattr(server, "handler", missing)
    del server.bodies[:]
    info: dict = {}
    assert llm.chat("S.", "U.", caller="classify", info=info) == "ok"
    first, second = server.bodies
    assert (first["model"], second["model"]) == (ROUTED, MODEL)
    assert info["routed_fallback"] is True
    assert first["metadata"] == second["metadata"] == tags
    assert {**first, "model": MODEL} == second  # the same request otherwise

    llm.chat("S.", "U.", caller="classify")  # inside the cooldown: production only
    assert server.bodies[-1]["model"] == MODEL and server.bodies[-1]["metadata"] == tags

    _tags_on(monkeypatch, False)  # off: a routed fallback sends no metadata either
    monkeypatch.setattr(llm, "_fallback_cooldown_until", {})
    del server.bodies[:]
    llm.chat("S.", "U.", caller="classify")
    assert [b["model"] for b in server.bodies] == [ROUTED, MODEL]
    assert all(set(b) == BASE_KEYS for b in server.bodies)
