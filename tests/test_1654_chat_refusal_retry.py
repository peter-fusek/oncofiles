"""#1654: one short retry of an interactive chat turn when the model gateway
refuses with a bare HTTP 400 that names no reason.

Only that refusal (the error message ends right after ``Error code: 400``,
leaving out LiteLLM's own fallback note),
at most once per turn, never for the background scorecard, with no arbiter
slot held during the pause and within the call's own limits. The log gets the
status and code-like ``type`` / ``code`` only, never the message or the body.

Fake model server = ``httpx.MockTransport`` under the real ``llm.chat``; the
pause is patched. Synthetic data only (invented patient, dates 2027+).
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from oncofiles.chat import core
from oncofiles.chat import scorecard as chs
from oncofiles.curated import llm, llm_lanes
from tests import test_1020_chat_core as _base
from tests import test_1162_model_routing as _routing
from tests.test_1020_chat_core import TODAY, A, _fake, act, ask
from tests.test_1021_llm_lanes import _settings
from tests.test_1162_model_routing import MOE, PROD, _route

seeded = _base.seeded  # fixtures of the chat core and routing tests
_chat_state = _base._chat_state
fresh_routing = _routing.fresh_routing
server = _routing.server

QUESTION = "Aká je posledná hodnota CEA?"
ANSWER = "CEA je 7,9 ug/L."
SECRET = "invented-body-marker"
BARE = "litellm.BadRequestError: OpenAIException - Error code: 400"


def _bad(message=BARE, status: int = 400, **error) -> httpx.Response:
    body = {"message": message, "type": None, "param": None, "code": "400", **error}
    return httpx.Response(status, json={"error": body})


def _ok(text: str = ANSWER) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 2},
    })  # fmt: skip


@pytest.fixture
def replies(server):
    """Queue of server answers, one per completion request, whatever the model."""
    queue: list = []

    class Next(dict):
        def get(self, _model, _default=None):
            return queue.pop(0)

    server.replies = Next()
    return queue


def _patch_sleep(monkeypatch, sleep) -> None:
    """Replace only the chat core's ``asyncio.sleep``."""

    class FakeAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

    fake = FakeAsyncio()
    fake.sleep = sleep
    monkeypatch.setattr(core, "asyncio", fake)


@pytest.fixture
def pauses(monkeypatch):
    """Record the pauses instead of waiting."""
    seen: list[float] = []

    async def sleep(seconds):
        seen.append(seconds)

    _patch_sleep(monkeypatch, sleep)
    return seen


@pytest.fixture
def held_pause(monkeypatch):
    """A pause that lasts until the test releases it: (started, release)."""
    started, release = asyncio.Event(), asyncio.Event()

    async def sleep(_seconds):
        started.set()
        await release.wait()

    _patch_sleep(monkeypatch, sleep)
    return started, release


async def _audit_row(db) -> dict:
    async with db.db.execute(
        "SELECT output_summary FROM activity_log WHERE tool_name = 'chat_turn' "
        "ORDER BY id DESC LIMIT 1"
    ) as cur:
        return json.loads((await cur.fetchone())[0])


def _card(out) -> dict:
    q = chs.Question("q01", "labs_latest", "Aká?", "answer")
    return chs.card(q, out, recorded_texts=[], today=TODAY, lang="sk", citation_checks={},
                    seconds=1.0, run=1)  # fmt: skip


# ── the retry ──


async def test_retry_succeeds_with_the_same_request(seeded, db, server, replies, pauses):
    replies += [_bad(), _ok()]
    out = await ask(db, QUESTION)
    done = out["done"]
    assert out["error"] is None and done["result"] == "answered"
    assert done["retried_bare_refusal"] is True and done["bare_refusals"] == 1
    assert done["model_calls"] == 2
    assert len(pauses) == 1 and 2.0 <= pauses[0] <= 3.0
    assert server.raw[0] == server.raw[1]  # byte for byte
    row = await _audit_row(db)
    assert row["retried_bare_refusal"] is True and row["bare_refusals"] == 1


async def test_retry_adds_no_status(seeded, db, replies, pauses):
    replies += [_ok()]
    plain = await ask(db, QUESTION)
    replies += [_bad(), _ok()]
    retried = await ask(db, QUESTION)
    assert retried["statuses"] == plain["statuses"]
    assert plain["done"]["bare_refusals"] == 0 and not plain["done"]["retried_bare_refusal"]


async def test_second_refusal_is_model_unavailable(seeded, db, server, replies, pauses):
    replies += [_bad(), _bad()]
    out = await ask(db, QUESTION)
    assert out["done"] is None and out["error"]["code"] == "model_unavailable"
    assert out["error"]["bare_refusals"] == 2 and out["error"]["retried_bare_refusal"] is True
    assert len(server.bodies) == 2 and len(pauses) == 1
    row = await _audit_row(db)
    assert row["error"] == "model_unavailable" and row["bare_refusals"] == 2
    card = _card(out)
    assert card["bare_refusals"] == 2 and card["retried_bare_refusal"] is True
    model = chs.totals([card, card])["model"]
    assert model["bare_refusals"] == 4 and model["retried_bare_refusal"] == 2


async def test_at_most_one_retry_across_the_turns_calls(seeded, db, server, replies, pauses):
    tool = act("tool", name="fact_series", args={"codes": ["PLT"]})
    replies += [_bad(), _ok(tool), _bad(), _ok()]
    out = await ask(db, "Ako na tom bola krv?")
    assert out["error"]["code"] == "model_unavailable"
    assert len(server.bodies) == 3 and len(pauses) == 1


# ── never retried ──


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (httpx.ReadTimeout("t"), "model_busy"),
        (httpx.ConnectError("c"), "model_unavailable"),
        (_bad("Invalid model name passed in model=x"), "model_unavailable"),
        (_bad("Model 'x' not found. " + BARE), "model_unavailable"),
        (_bad(BARE + " - {'error': 'invalid parameter'}"), "model_unavailable"),
        (_bad(BARE + "\nanything else"), "model_unavailable"),
        (_bad(BARE + "1"), "model_unavailable"),
        (_bad(""), "model_unavailable"),
        (_bad(None), "model_unavailable"),
        (_bad(status=500), "model_unavailable"),
        (_bad(status=503), "model_busy"),
        (httpx.Response(400, text=BARE), "model_unavailable"),  # not the API's JSON
        (httpx.Response(400, json=[BARE]), "model_unavailable"),
        (httpx.Response(400, json={"error": BARE}), "model_unavailable"),
    ],
)
async def test_other_transport_errors_are_not_retried(
    seeded, db, server, replies, pauses, reply, code
):
    replies += [reply]
    out = await ask(db, QUESTION)
    assert out["error"]["code"] == code
    assert out["error"]["bare_refusals"] == 0 and out["error"]["retried_bare_refusal"] is False
    assert len(server.bodies) == 1 and pauses == []


async def test_context_overflow_is_not_retried(seeded, db, server, replies, pauses):
    replies += [_bad("prompt exceeds the context length. " + BARE)]
    out = await ask(db, QUESTION)
    assert out["done"]["result"] == "not_found"
    assert out["done"]["bare_refusals"] == 0 and len(server.bodies) == 1 and pauses == []


@pytest.mark.parametrize(
    "exc",
    [
        llm.LocalLLMLaneBusyError("local LLM lane busy: no slot (Timeout)"),
        llm.LocalLLMAnswerError("bad answer"),
        llm.LocalLLMHostRefusedError("refused"),
    ],
)
async def test_lane_answer_and_host_errors_are_not_retried(seeded, db, monkeypatch, pauses, exc):
    fake = _fake(monkeypatch, lambda *_a: exc)
    await ask(db, QUESTION)
    assert len(fake.calls) == 1 and pauses == []


async def test_background_scorecard_shows_the_refusal(seeded, db, server, replies, pauses):
    replies += [_bad()]
    with llm.scorecard_call_overrides():
        out = await ask(db, QUESTION)
    assert out["error"]["code"] == "model_unavailable"
    assert pauses == [] and len(server.bodies) == 1
    card = _card(out)
    assert card["bare_refusals"] == 1 and card["retried_bare_refusal"] is False
    assert chs.totals([card])["model"]["bare_refusals"] == 1


# ── limits, slot, cancellation ──


def test_retry_only_within_the_calls_own_limits():
    stats = core.Stats()
    wait, call = core.INTERACTIVE_LANE_WAIT_S, core.CALL_TIMEOUT_S
    left = core._refusal_retry_limits(stats, {"lane_wait_s": 20.0}, 25.0, 2.0)
    assert left == (wait - 20.0, call - 5.0 - 2.0)
    late = call - core.REFUSAL_RETRY_MIN_CALL_S
    assert core._refusal_retry_limits(stats, {}, late, 2.0) is None  # no room for an answer
    assert core._refusal_retry_limits(stats, {"lane_wait_s": wait}, wait, 2.0) is None
    stats.retried_bare_refusal = True
    assert core._refusal_retry_limits(stats, {}, 0.0, 2.0) is None


async def test_no_time_left_means_no_retry(seeded, db, server, replies, pauses, monkeypatch):
    monkeypatch.setattr(core, "CALL_TIMEOUT_S", core.REFUSAL_RETRY_MIN_CALL_S)
    replies += [_bad()]
    out = await ask(db, QUESTION)
    assert out["error"]["bare_refusals"] == 1 and out["error"]["retried_bare_refusal"] is False
    assert len(server.bodies) == 1 and pauses == []


async def test_the_retry_gets_only_what_is_left(seeded, db, monkeypatch, pauses):
    def script(_system, _user, n):
        return llm.LocalLLMBareRefusalError("local LLM HTTP 400") if n == 1 else ANSWER

    fake = _fake(monkeypatch, script)
    out = await ask(db, QUESTION)
    assert out["done"]["result"] == "answered"
    first, second = (c["kw"] for c in fake.calls)
    assert first["timeout"] == core.CALL_TIMEOUT_S
    assert second["timeout"] <= core.CALL_TIMEOUT_S - pauses[0]
    assert second["slot_timeout"] <= first["slot_timeout"]


async def test_no_slot_is_held_during_the_pause(seeded, db, replies, monkeypatch, held_pause):
    arb = llm_lanes.Arbiter(settings=_settings(total=1))
    monkeypatch.setattr(llm_lanes, "_ARBITER", arb)
    started, release = held_pause
    replies += [_bad(), _ok()]
    task = asyncio.create_task(ask(db, QUESTION))
    await asyncio.wait_for(started.wait(), 5)
    arb.acquire("interactive", timeout=0.1).release()  # the only slot is free
    release.set()
    out = await asyncio.wait_for(task, 5)
    assert out["done"]["result"] == "answered"
    assert arb.status()["admitted"]["interactive"] == 3  # both attempts + this test


async def test_cancelled_during_the_pause_sends_nothing_more(
    seeded, db, server, replies, held_pause
):
    started, _release = held_pause
    replies += [_bad(), _ok()]
    task = asyncio.create_task(ask(db, QUESTION))
    await asyncio.wait_for(started.wait(), 5)
    turns = [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_turn"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait(turns, timeout=5)
    assert len(turns) == 1 and turns[0].cancelled()
    assert len(server.bodies) == 1
    assert not core.is_busy(_base.PRINCIPAL, patient_id=A)


# ── routed model ──


async def test_a_routed_model_is_retried_on_its_own_alias(
    seeded, db, server, replies, pauses, monkeypatch
):
    assert _route(monkeypatch, chat=MOE)
    replies += [_bad(), _ok()]
    out = await ask(db, QUESTION)
    assert out["done"]["result"] == "answered" and len(pauses) == 1
    assert [b["model"] for b in server.bodies] == [MOE, MOE]


async def test_a_refusal_after_the_routed_fallback_is_retried(
    seeded, db, server, replies, pauses, monkeypatch
):
    assert _route(monkeypatch, chat=MOE)
    replies += [_bad("Model 'x' not found"), _bad(), _ok()]
    out = await ask(db, QUESTION)
    assert out["done"]["result"] == "answered" and len(pauses) == 1
    assert [b["model"] for b in server.bodies] == [MOE, PROD, PROD]


# ── codes only ──


async def test_the_body_is_never_logged_or_returned(seeded, db, replies, pauses, caplog):
    bare = f"{SECRET} {BARE}"
    replies += [_bad(bare, type="invalid_request_error"), _bad(bare)]
    with caplog.at_level(logging.DEBUG):
        out = await ask(db, QUESTION)
    row = json.dumps(await _audit_row(db))
    for text in (caplog.text, json.dumps(out), row):
        assert SECRET not in text and "OpenAIException" not in text
    assert "local llm refused: status=400 type=invalid_request_error code=400" in caplog.text


@pytest.mark.parametrize(
    "value", [f"{SECRET} with spaces", "x" * 41, "12345", {"k": SECRET}, "a\nb", "a@b", ""]
)
def test_only_code_like_values_are_logged(server, replies, caplog, value):
    replies += [_bad("some reason", type=value, code=value)]
    with caplog.at_level(logging.DEBUG), pytest.raises(llm.LocalLLMTransportError):
        llm.chat("s", "u")
    assert "local llm refused: status=400 type=- code=-" in caplog.text
    assert SECRET not in caplog.text and "some reason" not in caplog.text


# what LiteLLM 1.108.33 appends for a client (router_utils/common_utils.py)
NO_GROUP = (
    "\n\nLiteLLM: model group 'alias-x' failed with the error above and no fallback model "
    "group was found for it, so the request was not retried on another model. No fallbacks are "
    "configured. Add a fallbacks entry for that model group (Router fallbacks or proxy "
    "router_settings.fallbacks) to retry on another model."
)
NOT_ATTEMPTED = (
    "\n\nLiteLLM: model group 'alias-x' failed with the error above. No fallback was attempted."
)


@pytest.mark.parametrize("note", [NO_GROUP, NOT_ATTEMPTED])
def test_the_gateways_own_note_is_no_reason(server, replies, note):
    replies += [_bad(BARE + note), _bad(BARE + " - {'error': 'invalid parameter'}" + note)]
    with pytest.raises(llm.LocalLLMBareRefusalError):
        llm.chat("s", "u")
    with pytest.raises(llm.LocalLLMTransportError) as err:
        llm.chat("s", "u")
    assert not isinstance(err.value, llm.LocalLLMBareRefusalError)


def test_other_callers_see_an_ordinary_http_400(server, replies):
    replies += [_bad(f"  {BARE}\n")]  # trimmed
    with pytest.raises(llm.LocalLLMBareRefusalError) as err:
        llm.chat("s", "u")
    assert isinstance(err.value, llm.LocalLLMTransportError)
    assert str(err.value) == "local LLM HTTP 400"
    assert len(server.bodies) == 1  # llm.chat itself never retries
