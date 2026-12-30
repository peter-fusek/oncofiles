"""The extractors ask once more after a bare refusal of the model server.

The server's memory guard refuses for seconds at a time; the gateway passes it
on as an HTTP 400 without a reason. Fake model, invented page, no real pause.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm, llm_extract
from oncofiles.curated import llm_extract_call as xcall

PAGE = "Odber: 5.3.2031\nFaktor V 6,2 g/l"
BARE = llm.LocalLLMBareRefusalError("local LLM HTTP 400")


@pytest.fixture
def pauses(monkeypatch):
    seen: list[float] = []
    monkeypatch.setattr(xcall.time, "sleep", seen.append)
    return seen


def run(replies):
    """One page; every reply is an exception to raise or None for an empty answer."""
    calls = []

    def chat(system, user, info=None, **kw):
        calls.append((system, user, {k: v for k, v in kw.items()}))
        reply = replies[len(calls) - 1]
        info["finish_reason"] = "stop"
        if reply is not None:
            raise reply
        return json.dumps({"facts": []})

    with local_only("test"):
        res = llm_extract.extract_page(PAGE, page_number=1, chat=chat)
    return res, calls


def test_one_refusal_is_asked_again_with_the_same_request(pauses):
    res, calls = run([BARE, None])
    assert res.assessed and pauses == [xcall.REFUSAL_RETRY_DELAY_S]
    first, second = calls
    assert first == second
    assert res.diagnostics()["refusal_retries"] == len(pauses)


def test_a_second_refusal_ends_the_page(pauses):
    res, calls = run([BARE, BARE])
    assert not res.assessed and len(calls) == 2 and len(pauses) == 1
    assert res.error_kind == "http_status"


@pytest.mark.parametrize(
    "error",
    [
        llm.LocalLLMTransportError("local LLM HTTP 503"),
        llm.LocalLLMTransportError("local LLM HTTP 400"),
        llm.LocalLLMTransportError("local LLM unreachable: ReadTimeout"),
    ],
)
def test_no_other_error_is_asked_again(pauses, error):
    res, calls = run([error])
    assert not res.assessed and len(calls) == 1 and pauses == []
    assert "refusal_retries" not in res.diagnostics()


def test_a_page_without_a_refusal_reports_nothing_new(pauses):
    res, calls = run([None])
    assert res.assessed and len(calls) == 1 and pauses == []
    assert "refusal_retries" not in res.diagnostics()
