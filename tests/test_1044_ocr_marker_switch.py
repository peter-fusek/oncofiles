"""#1044 switch: production OCR runs with thinking off through the #770
reasoning marker, per call.

* every OCR caller (ocr_ingest, holding_extract, ocr_retry, orientation,
  orientation_probe, reocr_pass, reocr_tile, reocr_retry) sends
  ``thinking=False`` and a system message ending with
  ``llm.REASONING_OFF_MARKER``, no ``/no_think`` anywhere, while the global
  ``LLM_REASONING_MARKER`` stays off;
* the rollback env ``LOCAL_LLM_OCR_REASONING_MARKER=false`` restores the
  pre-switch requests of every OCR caller;
* classification (v1 and v2), the LLM extractors and the chat do not depend on
  the switch;
* the re-OCR child inherits the rollback env.

Fake LM Studio = ``httpx.MockTransport`` (no socket). Synthetic data only.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from oncofiles import cloud_guard, config
from oncofiles.curated import (
    classify,
    extract,
    llm,
    llm_extract,
    llm_extract_call,
    ocr_mode,
    orientation,
    reocr,
    reocr_child,
)
from oncofiles.curated import llm_extract_clinical as lxc
from oncofiles.curated.contract import parse_contract

URL = "http://llm.test/v1"
MARKER = llm.REASONING_OFF_MARKER
PAGE_TEXT = "Hemoglobín 131 g/l 03.04.2027\nLeukocyty 6,4 G/l 03.04.2027\nSynteticky text 2027"
CONTRACT = parse_contract(
    (Path(__file__).parent / "fixtures" / "curated" / "README_oncology.md").read_text()
)
OCR_CALLERS = {"ocr_ingest", "ocr_retry", "orientation", "orientation_probe",
               "reocr_pass", "reocr_tile", "reocr_retry"}  # fmt: skip
_RealClient = httpx.Client


class _Server:
    """``/chat/completions``: the orientation question gets an UNSURE answer
    (so the page is also read both ways); a transcription body seen for the
    first time gets a near-empty answer that spent its tokens on reasoning
    (so the near-empty retry fires), the same body again gets the page. Since
    the switch the retry's body equals the first call's body."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.seen: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        system = body["messages"][0]["content"]
        if system.startswith(orientation.ORIENTATION_PROMPT[:40]):
            content = '{"orientation": "upright", "confident": false}'
            usage = {"prompt_tokens": 50, "completion_tokens": 9}
        else:
            digest = hashlib.sha256(request.content).hexdigest()
            if digest in self.seen:
                content, usage = PAGE_TEXT, {"prompt_tokens": 900, "completion_tokens": 300}
            else:
                self.seen.add(digest)
                content = "ok"
                usage = {"prompt_tokens": 900, "completion_tokens": 400,
                         "completion_tokens_details": {"reasoning_tokens": 398}}  # fmt: skip
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": usage,
        })  # fmt: skip

    def client(self, **_kw) -> httpx.Client:
        return _RealClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def server(monkeypatch):
    fake = _Server()
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", URL)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", "")
    monkeypatch.setattr(config, "LLM_NO_THINK_SOFT_SWITCH", True)
    monkeypatch.setattr(config, "LLM_REASONING_MARKER", False)  # the global env stays off
    monkeypatch.setattr(config, "OCR_ORIENTATION", "always")  # every page asks
    monkeypatch.setattr(config, "REOCR_THINKING", "auto")
    monkeypatch.setattr(llm.httpx, "Client", fake.client)
    return fake


@pytest.fixture
def calls(server, monkeypatch):
    """(caller code, request body) per model call, in order (sequential)."""
    real = llm.chat
    out: list[tuple[str, dict]] = []

    def spy(*a, caller=None, **kw):
        before = len(server.bodies)
        try:
            return real(*a, caller=caller, **kw)
        finally:
            for body in server.bodies[before:]:
                out.append((caller, body))

    monkeypatch.setattr(llm, "chat", spy)
    return out


def _png() -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=200, height=280)
    black = (0.0,) * 3
    page.draw_rect(page.rect * 0.5, color=black, fill=black)
    png = page.get_pixmap(dpi=36).tobytes("png")
    doc.close()
    return png


def _inked_pdf() -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    black = (0.0,) * 3
    page.draw_rect(page.rect * 0.5, color=black, fill=black)
    data = doc.tobytes()
    doc.close()
    return data


def _ocr_everything(holding: bool = False) -> None:
    if holding:
        with cloud_guard.local_only("holding_extract"):
            extract._vision_pages([_png()])
    else:
        extract._vision_pages([_png()])
    reocr.reread("20270403_Synth_1044.pdf", _inked_pdf(), "application/pdf", passes=2,
                 doc_ref=1044, purpose="reocr")  # fmt: skip


def _is_marker_request(body: dict) -> bool:
    system = body["messages"][0]["content"]
    return (
        system.endswith("\n" + MARKER)
        and system.count(MARKER) == 1
        and llm.NO_THINK not in json.dumps(body["messages"])
        and body.get("chat_template_kwargs") == {"enable_thinking": False}
    )


def test_every_ocr_caller_sends_thinking_off_and_the_marker(calls):
    _ocr_everything()
    assert {c for c, _ in calls} == OCR_CALLERS  # every caller was exercised
    for caller, body in calls:
        assert _is_marker_request(body), caller
        assert MARKER not in json.dumps(body["messages"][1])  # user turn untouched
    assert config.LLM_REASONING_MARKER is False  # per call, nothing global


def test_the_holding_reader_matches_ingest(calls):
    _ocr_everything(holding=True)
    ingest = [b for c, b in calls if c == "holding_extract"]
    assert ingest and all(_is_marker_request(b) for b in ingest)
    assert "ocr_ingest" not in {c for c, _ in calls}


def test_the_retry_request_now_equals_the_first_request(calls):
    extract._vision_pages([_png()])
    firsts = [b for c, b in calls if c == "ocr_ingest"]
    retries = [b for c, b in calls if c == "ocr_retry"]
    assert retries and all(r in firsts for r in retries)


def test_the_caller_and_marker_stay_on_the_log_line(calls, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="oncofiles.curated.llm")
    _ocr_everything()
    lines = [r.getMessage() for r in caplog.records if "local llm call:" in r.getMessage()]
    assert len(lines) == len(calls)
    for (caller, _), line in zip(calls, lines, strict=True):
        assert line.endswith(f"caller={caller} marker=on")


def test_the_rollback_env_restores_the_old_requests(calls, monkeypatch):
    monkeypatch.setattr(config, "OCR_REASONING_MARKER", False)
    _ocr_everything()
    assert {c for c, _ in calls} == OCR_CALLERS
    for caller, body in calls:
        system = body["messages"][0]["content"]
        kwargs = body.get("chat_template_kwargs")
        if caller in ("ocr_retry", "reocr_retry"):  # the retry kept its marker before
            assert _is_marker_request(body), caller
        elif caller == "orientation":  # thinking off, the /no_think soft switch
            assert kwargs == {"enable_thinking": False}
            assert system.endswith("\n" + llm.NO_THINK) and MARKER not in system
        else:  # transcription: the model's default thinking
            assert kwargs is None, caller
            assert system.endswith("\n" + llm.NO_THINK) and MARKER not in system


def test_the_mode_helpers():
    assert ocr_mode.MARKER_MODE == extract.RETRY_MODE == {
        "thinking": False, "reasoning_marker": True}  # fmt: skip
    assert ocr_mode.mode({"thinking": None}, True) == ocr_mode.MARKER_MODE
    assert ocr_mode.mode({"thinking": None}, False) == {"thinking": None,
                                                        "reasoning_marker": False}  # fmt: skip


@pytest.mark.parametrize("variant", ["v1", "v2"])
def test_classification_does_not_depend_on_the_switch(server, monkeypatch, variant):
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", variant)
    text = classify.EXAMPLES[0][0]

    def propose():  # the fake's answer is no proposal; only the request matters
        with contextlib.suppress(llm.LocalLLMError):
            classify.propose(CONTRACT, text)

    propose()
    monkeypatch.setattr(config, "OCR_REASONING_MARKER", False)
    propose()
    on, off = server.bodies[0], server.bodies[len(server.bodies) // 2]
    assert len(server.bodies) % 2 == 0
    assert on == off
    assert MARKER not in json.dumps(on)


@pytest.mark.parametrize("module", [llm_extract, lxc], ids=["lab", "clinical"])
def test_the_extractors_do_not_depend_on_the_switch(server, monkeypatch, module):
    kw = {"known": frozenset()} if module is llm_extract else {}
    with cloud_guard.local_only("test"):
        module.extract_page(PAGE_TEXT, page_number=1, cfg=llm_extract_call.settings(), **kw)
        monkeypatch.setattr(config, "OCR_REASONING_MARKER", False)
        module.extract_page(PAGE_TEXT, page_number=1, cfg=llm_extract_call.settings(), **kw)
    on, off = server.bodies
    assert on == off
    assert on["messages"][0]["content"].endswith("\n" + MARKER)  # their own marker, as before


def test_only_the_ocr_modules_use_the_switch():
    """Classification, the extractors and the chat never read it."""
    src = Path(__file__).parent.parent / "src" / "oncofiles"
    users, readers = set(), set()
    for path in src.rglob("*.py"):
        text = path.read_text()
        rel = path.relative_to(src).as_posix()
        if "ocr_mode." in text and rel not in ("curated/ocr_mode.py", "config.py"):
            users.add(rel)
        if "config.OCR_REASONING_MARKER" in text:
            readers.add(rel)
    # curated/video.py: the keyframe descriptions of an inbox video (#1332), a vision
    # call of the ingest path that follows the ingest OCR mode
    assert users == {"curated/extract.py", "curated/orientation.py", "curated/reocr.py",
                     "curated/video.py"}  # fmt: skip
    assert readers == {"curated/ocr_mode.py"}


def test_the_reocr_child_inherits_the_rollback_env():
    env = {"LOCAL_LLM_OCR_REASONING_MARKER": "false", "REOCR_THINKING": "on",
           "MCP_BEARER_TOKEN": "invented"}  # fmt: skip
    kept = reocr_child.child_env(env)
    assert kept == {
        "LOCAL_LLM_OCR_REASONING_MARKER": "false",
        "REOCR_THINKING": "on",
        **reocr_child.NO_DOTENV,
    }


@pytest.mark.parametrize(("value", "expected"), [(None, True), ("true", True), ("TRUE", True),
                                                 ("false", False), (" False ", False)])  # fmt: skip
def test_the_rollback_env_parsing(monkeypatch, value, expected):
    import importlib

    if value is None:
        monkeypatch.delenv("LOCAL_LLM_OCR_REASONING_MARKER", raising=False)
    else:
        monkeypatch.setenv("LOCAL_LLM_OCR_REASONING_MARKER", value)
    try:
        importlib.reload(config)
        assert config.OCR_REASONING_MARKER is expected
    finally:
        monkeypatch.undo()
        importlib.reload(config)
