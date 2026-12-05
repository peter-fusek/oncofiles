"""#1162 follow-ups (review of PR #1166), only relevant once a route is set.

a) The routed fallback's retry waits at most what is left of ``slot_timeout``.
b) Only a 404 / 400 whose body names a missing or unloaded model falls back;
   a bare 404 (wrong base URL) fails like any other HTTP error.
c) A one-slot routed model never caps background at 0.
d) After a fallback the task goes straight to LOCAL_LLM_MODEL for
   ``ROUTED_FALLBACK_COOLDOWN_S``, counted as ``routed_cooldowns``.

Fake model server = ``httpx.MockTransport`` (no socket). Synthetic ids only.
"""

from __future__ import annotations

import json
import logging
import threading
import time

import httpx
import pytest

from oncofiles.curated import llm, llm_lanes
from oncofiles.curated.llm_lanes import BACKGROUND, INTERACTIVE
from tests.test_1162_model_routing import (  # noqa: F401
    MOE,
    PROD,
    _call,
    _missing,
    _route,
    fresh_routing,
    server,
)

# ── a) the retry gets the remaining slot budget ─────────────────────────────


def test_the_fallback_retry_waits_only_for_the_remaining_slot_budget(server, monkeypatch):  # noqa: F811
    _route(monkeypatch, chat=MOE)
    server.replies[MOE] = _missing()
    routed = llm_lanes.arbiter(MOE).acquire(BACKGROUND)  # the routed slot is busy...
    prod = [llm_lanes.arbiter().acquire(BACKGROUND) for _ in range(4)]  # ...and production full
    threading.Thread(target=lambda: (time.sleep(0.6), routed.release()), daemon=True).start()
    info: dict = {}
    t0 = time.monotonic()
    try:
        with pytest.raises(llm.LocalLLMLaneBusyError):
            _call("chat", lane="interactive", slot_timeout=1.0, info=info)
    finally:
        for lease in prod:
            lease.release()
    elapsed = time.monotonic() - t0
    # ~0.6 s for the routed slot + ~0.4 s left for production; a fresh bound
    # would have waited ~1.6 s in all
    assert 0.9 <= elapsed < 1.35
    assert info["routed_fallback"] is True and info["lane_timeout"] is True
    assert info["lane_wait_s"] < 1.35
    assert [b["model"] for b in server.bodies] == [MOE]


def test_a_spent_budget_still_takes_a_free_production_slot(server, monkeypatch):  # noqa: F811
    _route(monkeypatch, chat=MOE)
    server.replies[MOE] = _missing()
    routed = llm_lanes.arbiter(MOE).acquire(BACKGROUND)
    threading.Thread(target=lambda: (time.sleep(0.3), routed.release()), daemon=True).start()
    info: dict = {}
    # the whole bound goes on the routed slot: the retry has none left, but
    # the production slot is free, so it is taken without waiting
    assert _call("chat", lane="interactive", slot_timeout=0.35, info=info) == "ok"
    assert [b["model"] for b in server.bodies] == [MOE, PROD]


# ── b) only a body naming the model falls back ──────────────────────────────


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(404),
        httpx.Response(404, text="Not Found"),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(404, json={"error": "no route for POST /v2/chat/completions"}),
    ],
)
def test_a_bare_404_is_no_fallback(server, monkeypatch, caplog, reply):  # noqa: F811
    caplog.set_level(logging.WARNING, logger="oncofiles.curated.llm")
    _route(monkeypatch, classify=MOE)
    server.replies[MOE] = reply
    with pytest.raises(llm.LocalLLMTransportError, match="HTTP 404"):
        _call("classify")
    assert [b["model"] for b in server.bodies] == [MOE]
    assert llm_lanes.status()["routed_fallbacks"] == 0
    assert not any("routed fallback" in r.getMessage() for r in caplog.records)
    assert llm._fallback_cooldown_until == {}  # no cooldown started


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "Model 'invented/fast-moe-a3b' not found"}},
        {"error": {"code": "model_not_found", "message": "unknown"}},
        {"error": "model invented/fast-moe-a3b is not loaded"},
    ],
)
def test_a_404_naming_the_model_falls_back(server, monkeypatch, body):  # noqa: F811
    _route(monkeypatch, classify=MOE)
    server.replies[MOE] = httpx.Response(404, json=body)
    assert _call("classify") == "ok"
    assert [b["model"] for b in server.bodies] == [MOE, PROD]


# ── c) a one-slot routed model keeps one background slot ────────────────────


def _bg_cap(monkeypatch, slots, env_cap):
    monkeypatch.setenv("LLM_MODEL_SLOTS", json.dumps({MOE: slots}))
    monkeypatch.setenv("LLM_BACKGROUND_MAX_WHILE_INTERACTIVE", str(env_cap))
    return llm_lanes.model_settings(MOE)["background_max_while_interactive"]


def test_the_background_cap_of_a_routed_model(monkeypatch):
    # a one-slot model: never zero, whatever the env cap says
    for env_cap in range(5):
        assert _bg_cap(monkeypatch, slots=1, env_cap=env_cap) == 1
    # two or more slots: unchanged (slots minus one, at most the env cap)
    for slots in range(2, 6):
        for env_cap in range(5):
            assert _bg_cap(monkeypatch, slots=slots, env_cap=env_cap) == min(env_cap, slots - 1)


def test_a_one_slot_model_runs_background_when_no_chat_waits(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_SLOTS", json.dumps({MOE: 1}))
    monkeypatch.setenv("LLM_BACKGROUND_MAX_WHILE_INTERACTIVE", "0")
    arb = llm_lanes.arbiter(MOE)
    arb.acquire(INTERACTIVE).release()  # a chat just ended: inside the hold window
    lease = arb.acquire(BACKGROUND, timeout=0.3)  # cap 0 would block for the whole hold
    lease.release()
    # a waiting chat still goes first
    chat = arb.acquire(INTERACTIVE)
    waiter = threading.Thread(target=lambda: arb.acquire(INTERACTIVE).release(), daemon=True)
    waiter.start()
    deadline = time.monotonic() + 2
    while not arb.interactive_waiting() and time.monotonic() < deadline:
        time.sleep(0.01)
    chat.release()
    waiter.join(2)
    assert arb.status()["admitted"][INTERACTIVE] == 3


def test_the_production_cap_is_unchanged(monkeypatch):
    monkeypatch.setenv("LLM_BACKGROUND_MAX_WHILE_INTERACTIVE", "0")
    assert llm_lanes._settings()["background_max_while_interactive"] == 0


# ── d) the negative cache ───────────────────────────────────────────────────


def test_after_a_fallback_the_task_goes_straight_to_production(server, monkeypatch):  # noqa: F811
    assert llm.ROUTED_FALLBACK_COOLDOWN_S == 60.0
    _route(monkeypatch, classify=MOE, chat=MOE)
    server.replies[MOE] = _missing()
    assert _call("classify") == "ok"
    info: dict = {}
    assert _call("classify", info=info) == "ok"  # in the cooldown: no MOE request
    assert [b["model"] for b in server.bodies] == [MOE, PROD, PROD]
    assert info["model_used"] == PROD
    assert info["routed_fallback"] is True and info["routed_cooldown"] is True
    st = llm_lanes.status()
    assert st["models"][MOE]["routed_fallbacks"] == 1
    assert st["models"][MOE]["routed_cooldowns"] == 1 and st["routed_cooldowns"] == 1
    # another task on the same alias has its own cooldown
    _call("chat")
    assert [b["model"] for b in server.bodies][3:] == [MOE, PROD]
    # once the cooldown is over the route is tried again
    llm._fallback_cooldown_until["classify"] = time.monotonic() - 1
    server.replies.pop(MOE)
    info2: dict = {}
    assert _call("classify", info=info2) == "ok"
    assert server.bodies[-1]["model"] == MOE
    assert info2["model_used"] == MOE and "routed_cooldown" not in info2


def test_no_cooldown_without_a_route(server):  # noqa: F811
    info: dict = {}
    assert _call("classify", info=info) == "ok"
    assert info.get("routed_cooldown") is None and "model_used" not in info
    st = llm_lanes.status()
    assert st["routed_cooldowns"] == 0 and llm._fallback_cooldown_until == {}
