"""#1747: the chat answer shown sentence by sentence, each only after its check.

Synthetic data only (invented names, dates 2027+); the model is a scripted fake
that writes in small pieces.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time

import httpx
import pytest

from oncofiles import chat_dashboard, config
from oncofiles.chat import core, live
from oncofiles.curated import llm
from tests.test_1020_chat_core import PRINCIPAL, A, _chat_state, seeded  # noqa: F401
from tests.test_1020_chat_full_series import _FAKE_DOM, JS, _js_fn


def _pieces(text: str, size: int = 3):
    return [text[: i + size] for i in range(0, len(text), size)]


@pytest.fixture
def model(monkeypatch):
    """Scripted replies, written in pieces when the caller listens."""
    replies: list = []
    calls: list[dict] = []

    def chat(system, user, *, info=None, on_text=None, **kw):
        calls.append({"user": user, "live": on_text is not None})
        reply = replies.pop(0)
        text, finish = reply if isinstance(reply, tuple) else (reply, "stop")
        if on_text is not None:
            for written in _pieces(text):
                on_text(written)
        if info is not None:
            info["finish_reason"] = finish
        return text

    monkeypatch.setattr(llm, "chat", chat)
    return replies, calls


async def _ask(db, question, *, live=True):
    return [
        ev
        async for ev in core.answer(
            db, patient_id=A, principal=PRINCIPAL, lang="sk", live=live,
            messages=[{"role": "user", "content": question}],
        )
    ]  # fmt: skip


def _shown(events) -> str:
    return "".join(e.data["text"] for e in events if e.type == "partial")


def _final(events) -> str:
    return next(e.data["text"] for e in events if e.type == "delta")


def _done(events) -> dict:
    return next(e.data for e in events if e.type == "done")


LABS = "Ako sa menil hemoglobín?"
GOOD = (
    "Hemoglobín klesol.\n- 2. 3. 2027: 118 g/L\n- 4. 5. 2027: 109 g/L\nPosledná hodnota je 109 g/L."
)


async def test_checked_sentences_come_before_the_final_text(db, seeded, model):  # noqa: F811
    replies, calls = model
    replies.append(GOOD)
    events = await _ask(db, LABS)
    kinds = [e.type for e in events]
    assert calls[0]["live"] and kinds.index("partial") < kinds.index("delta")
    parts = [e.data["text"] for e in events if e.type == "partial"]
    assert len(parts) >= 2
    assert _final(events) == GOOD and GOOD.startswith(_shown(events).rstrip())
    done = _done(events)
    assert done["live_kept"] and done["live_chars"] == len(_shown(events))
    assert done["live_first_s"] is not None


async def test_an_unsupported_number_is_never_shown(db, seeded, model):  # noqa: F811
    replies, _calls = model
    bad = "Hemoglobín bol 118 g/L dňa 2. 3. 2027.\nPotom stúpol na 777 g/L.\nTeraz je 109 g/L."
    replies += [bad, "Hemoglobín je 109 g/L."]
    events = await _ask(db, LABS)
    everything = json.dumps([e.data for e in events if e.type in ("partial", "delta")])
    assert "777" not in everything
    assert "118" in _shown(events) and "109" not in _shown(events)  # it ends at the first bad unit


async def test_without_live_nothing_changes(db, seeded, model):  # noqa: F811
    replies, calls = model
    replies.append(GOOD)
    events = await _ask(db, LABS, live=False)
    assert not calls[0]["live"] and "partial" not in {e.type for e in events}
    assert _done(events)["live_chars"] == 0 and _done(events)["live_first_s"] is None


async def test_the_tool_loop_shows_its_answer_but_never_an_action(db, seeded, model):  # noqa: F811
    replies, calls = model
    replies += [
        '{"action": "tool", "name": "fact_series", "args": {"codes": ["HGB"]}}',
        json.dumps({"action": "answer", "text": "Nález:\n- 118 g/L\n- 109 g/L\n"}),
    ]
    events = await _ask(db, "Zhrň mi krvný obraz")
    assert [c["live"] for c in calls] == [False, True]  # nothing fetched yet = nothing to show
    assert "118 g/L" in _shown(events) and "action" not in _shown(events)
    assert _final(events).startswith("Nález:")


async def test_a_cut_answer_is_replaced_by_the_short_one(db, seeded, model):  # noqa: F811
    replies, calls = model
    replies += [("Hemoglobín bol 118 g/L.\nPotom", "length"), "Hemoglobín je 109 g/L."]
    events = await _ask(db, LABS)
    assert [c["live"] for c in calls] == [True, False]
    assert _final(events) == "Hemoglobín je 109 g/L." and not _done(events)["live_kept"]


# ── the pure part ──


def test_units_end_at_sentences_list_items_and_table_rows():
    text = "Prvá veta. Druhá 5. 3. 2027 a 4,5. Tretia"
    assert [text[:e] for e in live.boundaries(text)] == [
        "Prvá veta. ", "Prvá veta. Druhá 5. 3. 2027 a 4,5. ",
    ]  # fmt: skip
    assert live.boundaries("- prvá. Druhá") == []
    table = "| a | b |\n|---|---|\n"
    assert live.boundaries(table) == [] and live.boundaries("| a | b |\n") == []
    assert live.boundaries(table + "| x | y |\n") == [len(table) + 10]


def test_the_text_of_an_unfinished_json_answer():
    whole = json.dumps({"action": "answer", "text": 'Hodnota "A"\n\\ ďalej č. 5'})
    expected = json.loads(whole)["text"]
    for written in _pieces(whole, 1):
        assert expected.startswith(live.json_answer_text(written))
    assert live.json_answer_text(whole) == expected
    emoji = json.dumps({"action": "answer", "text": "a\U0001f600b"})
    for written in _pieces(emoji, 1):
        live.json_answer_text(written).encode()  # never half a character
    assert live.json_answer_text('{"action": "tool", "name": "x"') == ""
    assert live.json_answer_text("text") == ""


def test_text_without_a_source_waits():
    sent: list[str] = []
    answer = live.LiveAnswer(sent.append, ["hodnota 118"], lambda t: "118" in t)
    answer.feed("Pozrel som to. Ďalej")
    assert sent == []
    answer.feed("Pozrel som to. Ďalej je 118. Koniec")
    assert sent == ["Pozrel som to. Ďalej je 118. "]


# ── the streamed request ──


def _sse(*pieces, finish="stop", done=True) -> bytes:
    out = [{"choices": [{"delta": {"content": p}}]} for p in pieces]
    if finish:
        out.append({"choices": [{"delta": {}, "finish_reason": finish}]})
        out.append({"choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 12}})
    lines = [f"data: {json.dumps(o)}\n\n" for o in out] + (["data: [DONE]\n\n"] if done else [])
    return "".join(lines).encode()


def _call(handler, monkeypatch, **kw):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "synthetic-model")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return llm.chat("s", "u", client=client, caller="chat", **kw)


def test_a_streamed_call_returns_what_a_plain_one_would(monkeypatch):
    bodies: list[dict] = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse("Pr", "vá ", "veta.")
        )

    written: list[str] = []
    info: dict = {}
    assert _call(handler, monkeypatch, on_text=written.append, info=info) == "Prvá veta."
    assert written == ["Pr", "Prvá", "Prvá veta."]
    assert info["finish_reason"] == "stop" and info["completion_tokens"] == 12
    assert bodies[0]["stream"] is True and bodies[0]["stream_options"] == {"include_usage": True}


def test_the_plain_request_is_unchanged(monkeypatch):
    bodies: list[dict] = []

    def handler(request):
        bodies.append(json.loads(request.content))
        choice = {"message": {"content": "ok"}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice]})

    assert _call(handler, monkeypatch) == "ok"
    assert "stream" not in bodies[0] and "stream_options" not in bodies[0]
    # a server that answers a streamed request in one piece still works
    assert _call(handler, monkeypatch, on_text=lambda _t: None) == "ok"


@pytest.mark.parametrize(
    "content",
    [_sse("Prvá", finish=None, done=False), _sse("Prvá", finish=None), b"data: {broken\n\n"],
)
def test_an_answer_that_breaks_off_is_an_error(monkeypatch, content):
    def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)

    with pytest.raises(llm.LocalLLMTransportError):
        _call(handler, monkeypatch, on_text=lambda _t: None)


def test_an_error_inside_the_stream_and_a_slow_one(monkeypatch):
    def refused(_request):
        body = b'data: {"error": {"code": "503", "message": "synthetic"}}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    with pytest.raises(llm.LocalLLMTransportError, match="HTTP 503"):
        _call(refused, monkeypatch, on_text=lambda _t: None)

    def slow(_request):
        def pieces():
            yield _sse("a", finish=None, done=False)
            time.sleep(0.1)
            yield _sse("b")

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=pieces())

    with pytest.raises(llm.LocalLLMTransportError, match="Timeout"):
        _call(slow, monkeypatch, on_text=lambda _t: None, timeout=0.05)


# ── the switch ──


@pytest.mark.parametrize(("value", "on"), [("", False), ("1", False), ("true", True)])
async def test_the_dashboard_asks_for_it_only_when_switched_on(monkeypatch, value, on):
    monkeypatch.setenv("CHAT_LIVE_ANSWER", value)
    asked: list[dict] = []

    async def answer(_db, **kw):
        asked.append(kw)
        yield core.ChatEvent("partial", {"text": "Prvá. "})
        yield core.ChatEvent("delta", {"text": "Prvá. Druhá."})
        yield core.ChatEvent("done", {"route": "json", "seconds": 1.0})

    monkeypatch.setattr(core, "answer", answer)
    kw = {"patient_id": A, "principal": PRINCIPAL, "lang": "sk"}
    lines = [
        json.loads(b)
        async for b in chat_dashboard.stream(
            None, messages=[{"role": "user", "content": "?"}], **kw
        )
    ]
    assert asked[0].get("live", False) is on
    assert [x["type"] for x in lines] == ["partial", "delta", "done"]


# ── the page: the real line handler and the real drawing code ──


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_draws_the_parts_and_keeps_them_until_the_final_text():
    start = JS.index("          var handle = function (line) {")
    handle = JS[start : JS.index("\n          };\n", start) + len("\n          };\n")]
    drawing = JS[JS.index("var CHAT_TABLE_ROW") : JS.index("function openChatCitation(")]
    lines = [
        ("partial", {"text": "Nález [doc 9, 2027-05-04]:\n"}),
        ("partial", {"text": "- prvá\n"}),
        ("partial", {"text": "- druhá\n"}),
        ("delta", {"text": "Nález [doc 9]:\n- prvá\n- druhá"}),
        ("done", {"disclaimer": "", "doc_ids": [9]}),
    ]
    parts = [kind for kind, _data in lines if kind == "partial"]
    final = next(data["text"] for kind, data in lines if kind == "delta")
    script = (
        _FAKE_DOM
        + "document.getElementById = function () { return null; };"
        + "var raw = '', shownLive = '', citations = [], answerDocIds = [], disclaimer = '';"
        + "var errorCode = null, traceId = null, done = false, newConversation = null;"
        + "function noteChatProgress() {} var answer = { body: new El('div') }, steps = [];"
        + drawing
        + handle
        + f"\n{json.dumps([json.dumps({'type': t, 'data': d}) for t, d in lines])}"
        + ".forEach(function (l) { handle(l); steps.push(dump(answer.body)); });"
        + "process.stdout.write(JSON.stringify({steps: steps, busy: answer.body.attrs, raw: raw}));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    shown = [[c["tag"] for c in s["children"]] for s in got["steps"]]
    assert shown[0] == ["DIV"] and shown[2] == ["DIV", "UL"]
    assert got["steps"][0]["children"][0]["text"] == "Nález:"  # the link comes with the sources
    text_part, list_part = got["steps"][len(parts) - 1]["children"]
    assert [li["text"] for li in list_part["children"]] == ["prvá", "druhá"]
    assert text_part["text"] == "Nález:"
    # no flash of raw text before the final drawing
    assert got["steps"][-1] == got["steps"][len(parts) - 1]
    assert got["busy"] == {"aria-busy": "true"} and got["raw"] == final


def test_the_page_ends_the_busy_state_on_every_way_out():
    send = _js_fn("sendChat")
    assert (
        send.count("answer.body.removeAttribute('aria-busy')") == 2
    )  # stopped; finished or failed
