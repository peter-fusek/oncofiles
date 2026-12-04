"""``llm.chat(system_role=False)``: no system message (specialised OCR models
whose chat template rejects the system role). Default stays byte for byte.
Fake LM Studio = ``httpx.MockTransport`` (no socket)."""

from __future__ import annotations

import json

import httpx
import pytest

from oncofiles import config
from oncofiles.curated import llm


@pytest.fixture
def fake(monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        })  # fmt: skip

    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://127.0.0.1:1234/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "synthetic-model")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return bodies, client


def test_default_sends_system_then_user(fake):
    bodies, client = fake
    llm.chat("sys", "hello", max_tokens=600, client=client, caller="other")
    assert [m["role"] for m in bodies[0]["messages"]] == ["system", "user"]


def test_system_role_false_sends_only_the_user_turn(fake):
    bodies, client = fake
    llm.chat("", "hello", max_tokens=600, client=client, caller="other",
             system_role=False, thinking=False, reasoning_marker=True)  # fmt: skip
    assert [m["role"] for m in bodies[0]["messages"]] == ["user"]
    assert llm.REASONING_OFF_MARKER not in json.dumps(bodies[0])


def test_system_role_false_refuses_system_text_before_sending(fake):
    bodies, client = fake
    with pytest.raises(ValueError):
        llm.chat("sys", "hello", max_tokens=600, client=client, caller="other",
                 system_role=False)  # fmt: skip
    assert bodies == []
