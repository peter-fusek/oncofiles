"""#1618: the health-facts preview and save share the local model fairly: one
assisted tool call at a time per record and a daily number of model calls."""

from __future__ import annotations

import asyncio
import threading

import pytest

from oncofiles import chat_split
from oncofiles.curated import llm
from oncofiles.tools import health_facts as tools
from tests.test_1582_composite_readings import FakeModel, bp_item
from tests.test_health_facts_tools import _env, hdb, oauth, preview, save  # noqa: F401 - fixture

OWNER = "owner-1560@example.test"


@pytest.fixture(autouse=True)
def assist(monkeypatch):
    monkeypatch.setenv(chat_split.SWITCH_ENV, "true")
    chat_split.reset_assist()
    yield
    chat_split.reset_assist()


@pytest.fixture
def model(monkeypatch) -> FakeModel:
    fake = FakeModel()
    monkeypatch.setattr(llm, "chat", fake)
    return fake


async def test_over_the_daily_limit_the_person_is_asked(hdb, model, monkeypatch):  # noqa: F811
    monkeypatch.setattr(chat_split, "MAX_CALLS_PER_DAY", 1)
    with oauth(OWNER):
        first = await preview(hdb, [bp_item()])
        second = await preview(hdb, [bp_item()])
        third = await save(hdb, [bp_item()])
    assert len(first["data"]["items"]) == 2
    for out in (second, third):
        (item,) = out["data"]["items"]
        assert item["outcome"] == "needs_info"
    assert len(model.calls) == 1


async def test_one_assisted_call_at_a_time_per_record():
    with chat_split.assist_turn("a") as first:
        with chat_split.assist_turn("a") as again, chat_split.assist_turn("b") as other:
            assert first.take() and other.take()
            assert not again.take()
        # the refused turn did not free the running one's place
        with chat_split.assist_turn("a") as still:
            assert not still.take()
    with chat_split.assist_turn("a") as later:
        assert later.take()


async def test_a_failed_or_cancelled_turn_gives_its_place_back_and_still_counts(monkeypatch):
    monkeypatch.setattr(chat_split, "MAX_CALLS_PER_DAY", 1)
    with pytest.raises(asyncio.CancelledError), chat_split.assist_turn("a") as turn:
        assert turn.take()
        raise asyncio.CancelledError
    with chat_split.assist_turn("a") as after:
        assert not after.take()
    monkeypatch.setattr(chat_split, "_used_day", "1999-12-31")  # never today
    with chat_split.assist_turn("a") as tomorrow:
        assert tomorrow.take()


async def test_a_cancelled_call_keeps_its_record_busy_until_the_model_is_done(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(*_args, **_kw):
        started.set()
        release.wait(5)
        return "{}"

    monkeypatch.setattr(llm, "chat", slow)

    async def request():
        with chat_split.assist_turn("a") as turn:
            assert turn.take()
            await chat_split._ask("s", "u")

    task = asyncio.create_task(request())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with chat_split.assist_turn("a") as again, chat_split.assist_turn("b") as other:
            assert not again.take() and other.take()
    finally:
        release.set()
    await asyncio.gather(*chat_split._running)
    await asyncio.sleep(0)
    with chat_split.assist_turn("a") as later:
        assert later.take()


def test_one_tool_call_keeps_its_own_limit():
    with chat_split.assist_turn("a") as turn:
        assert sum(turn.take() for _ in range(chat_split.MAX_CALLS_PER_REQUEST + 2)) == (
            chat_split.MAX_CALLS_PER_REQUEST
        )
    assert tools.chat_split is chat_split
