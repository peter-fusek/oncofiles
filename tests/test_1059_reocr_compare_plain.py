"""#1059: the dry re-OCR compare's per-job ``ocr_prompt="plain"`` and its
effective ``reasoning_marker`` in the report.

1. ``ocr_prompt="plain"`` sends ``reocr.PLAIN_OCR_PROMPT`` on every
   transcription call of the read (both passes, the second-pass halves, the
   near-empty retry) and skips the orientation question
   (``rotation_source`` ``skipped_plain``); null keeps the production
   structured request. Validated before any job; echoed in ``settings``;
   no write path or production caller takes it.
2. ``settings.reasoning_marker`` is always the effective "on" / "off"
   (never missing), ``settings.overrides`` says whether the job set it.

Fake LM Studio = ``httpx.MockTransport`` (no socket). Synthetic data only.
"""

from __future__ import annotations

import ast
import asyncio
import io
import json
import sys
from pathlib import Path

import pytest

from oncofiles import config
from oncofiles.curated import orientation, reocr, reocr_child
from oncofiles.curated import reocr_compare as rc
from oncofiles.curated.reocr import Reread
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_reocr_compare import SIDECAR, _Drive, _row, _seed, env  # noqa: F401
from tests.test_reocr_compare_model_override import (  # noqa: F401
    PROD_MODEL,
    _inked_pdf,
    bench,
    lmstudio,
    vocab,
)

SRC = Path(__file__).parent.parent / "src" / "oncofiles"


def _read(**kw) -> Reread:
    return reocr.reread("20270521_Synth_501.pdf", _inked_pdf(), "application/pdf",
                        passes=2, doc_ref=501, purpose="reocr", **kw)  # fmt: skip


def _system(body: dict) -> str:
    return body["messages"][0]["content"]


def _lead(body: dict) -> str:
    return body["messages"][-1]["content"][0]["text"]


def _roles(body: dict) -> list[str]:
    return [m["role"] for m in body["messages"]]


# ── 1. the read ─────────────────────────────────────────────────────────


def test_without_ocr_prompt_the_production_request_is_sent(lmstudio):  # noqa: F811
    rr = _read()
    systems = [_system(b) for b in lmstudio.bodies]
    assert systems[0].startswith(orientation.ORIENTATION_PROMPT[:40])
    assert all(s.startswith(reocr.REOCR_SYSTEM_PROMPT) for s in systems[1:])
    assert reocr.PLAIN_OCR_PROMPT not in json.dumps(lmstudio.bodies)
    assert all("ocr_prompt" not in r for r in rr.llm_passes)
    assert rr.rotation_source != [orientation.SOURCE_SKIPPED_PLAIN]


def test_plain_reaches_every_vision_call_and_skips_orientation(lmstudio):  # noqa: F811
    rr = _read(ocr_prompt="plain")
    # pass 1 + the two pass-2 halves; no orientation question at all
    assert len(lmstudio.bodies) == 3
    for body in lmstudio.bodies:
        # no system message at all: some OCR models' templates reject the role
        assert _roles(body) == ["user"]
        assert reocr.REOCR_SYSTEM_PROMPT[:40] not in json.dumps(body)
        assert orientation.ORIENTATION_PROMPT[:40] not in json.dumps(body)
        assert _lead(body) == reocr.PLAIN_OCR_PROMPT
        assert body["model"] == PROD_MODEL
    assert rr.rotation_source == [orientation.SOURCE_SKIPPED_PLAIN]
    assert rr.rotation == [0]
    assert rr.orientation["model_calls"] == 0
    assert rr.orientation["by_source"] == {orientation.SOURCE_SKIPPED_PLAIN: 1}
    assert {r["ocr_prompt"] for r in rr.llm_passes} == {"plain"}
    assert not any(r.get("kind") == "orientation" for r in rr.llm_passes)
    assert any(r.get("tile") == 2 for r in rr.llm_passes)
    assert rr.error is None and rr.method == "vision2"
    assert orientation.SOURCE_SKIPPED_PLAIN not in orientation.UNSURE_SOURCES  # never review


def test_plain_reaches_the_near_empty_retry(lmstudio):  # noqa: F811
    """With the marker off the passes think, answer near-empty and are
    retried once with thinking off: the retry carries the plain prompt too."""
    rr = _read(ocr_prompt="plain", reasoning_marker=False)
    retries = [r for r in rr.llm_passes if r.get("retry")]
    assert retries and all(r["ocr_prompt"] == "plain" for r in retries)
    assert len(lmstudio.bodies) == len(rr.llm_passes)
    assert all(_lead(b) == reocr.PLAIN_OCR_PROMPT for b in lmstudio.bodies)
    assert all(_roles(b) == ["user"] for b in lmstudio.bodies)


def test_the_child_header_carries_ocr_prompt_only_when_given(monkeypatch):
    sent: list[bytes] = []

    class _Proc:
        returncode = 0
        stderr = b""
        stdout = json.dumps({"pages": ["x"], "method": "vision2", "engine": "e"}).encode()

    def run(cmd, *, input, **kw):
        sent.append(input)
        return _Proc()

    monkeypatch.setattr("subprocess.run", run)
    reocr.reread_isolated("a.pdf", b"%PDF-x", passes=2, doc_ref=1)
    reocr.reread_isolated("a.pdf", b"%PDF-x", passes=2, doc_ref=1, ocr_prompt="plain")
    default, plain = (json.loads(s.split(b"\n", 1)[0]) for s in sent)
    assert "ocr_prompt" not in default
    assert plain["ocr_prompt"] == "plain"
    assert {k: v for k, v in plain.items() if k != "ocr_prompt"} == default


@pytest.mark.parametrize(("value", "passed"), [(None, False), ("plain", True),
                                               ("fancy", False), (1, False)])  # fmt: skip
def test_the_child_passes_only_a_known_prompt_to_the_read(monkeypatch, capsys, value, passed):
    seen: dict = {}

    def fake_reread(name, content, mime="", **kw):
        seen.update(kw)
        return Reread(["x"], "vision2", "e")

    monkeypatch.setattr(reocr, "reread", fake_reread)
    header = {"name": "a.pdf", "mime": "", "passes": 2, "purpose": "reocr"}
    if value is not None:
        header["ocr_prompt"] = value
    stdin = type("S", (), {"buffer": io.BytesIO(json.dumps(header).encode() + b"\n%PDF")})()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["reocr_child"])
    assert reocr_child.main() == 0
    assert ("ocr_prompt" in seen) is passed
    if passed:
        assert seen["ocr_prompt"] == "plain"
    capsys.readouterr()


def test_compare_one_passes_ocr_prompt_to_the_reader_only_when_given(vocab):  # noqa: F811
    seen: list[dict] = []

    def reader(name, content, mime="", **kw):
        seen.append(kw)
        return Reread(["Hemoglobin 140"], "vision2", "qwen-local")

    drive = _Drive({"side": SIDECAR.encode(), "src": b"%PDF-synthetic"})
    rc.compare_one(drive, _row(), vocab, reader=reader)
    rc.compare_one(drive, _row(), vocab, reader=reader, ocr_prompt="plain")
    assert "ocr_prompt" not in seen[0]
    assert seen[1]["ocr_prompt"] == "plain"


# ── the job ─────────────────────────────────────────────────────────────


async def _start(db, **kw):
    return await tool.start_reocr_compare(db, PRIMARY_TEST_UUID, [501], **kw)


async def _done(db, **kw) -> dict:
    out = await _start(db, **kw)
    assert out.get("kind") == "reocr_compare", out
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    return job


@pytest.mark.parametrize("bad", ["PLAIN", "markdown", "", 1, True])
async def test_an_invalid_ocr_prompt_is_refused_before_anything(db, bench, bad):  # noqa: F811
    await _seed(db)
    out = await _start(db, ocr_prompt=bad)
    assert (out["error"], out["param"]) == ("invalid_value", "ocr_prompt")
    assert tool._reocr_jobs == {} and bench == []


async def test_plain_is_threaded_and_echoed(db, bench):  # noqa: F811
    await _seed(db)
    job = await _done(db, ocr_prompt="plain")
    settings = job["report"]["settings"]
    assert settings["ocr_prompt"] == "plain"
    assert settings["overrides"] == {"ocr_prompt": "plain"}
    assert [c["ocr_prompt"] for c in bench] == ["plain"]
    assert "reasoning_marker" not in bench[0] and "model" not in bench[0]


async def test_the_effective_marker_is_recorded_without_an_override(db, bench, monkeypatch):  # noqa: F811
    await _seed(db)
    job = await _done(db)
    assert job["report"]["settings"]["reasoning_marker"] == "on"  # production: the marker
    assert job["report"]["settings"]["overrides"] == {}
    assert job["report"]["settings"]["ocr_prompt"] == "production"
    assert ["ocr_prompt" in c for c in bench] == [False]
    tool._reocr_jobs.clear()
    monkeypatch.setattr(config, "OCR_REASONING_MARKER", False)  # the rollback env
    job = await _done(db)
    assert job["report"]["settings"]["reasoning_marker"] == "off"
    assert job["report"]["settings"]["overrides"] == {}
    tool._reocr_jobs.clear()
    job = await _done(db, reasoning_marker="on")
    assert job["report"]["settings"]["reasoning_marker"] == "on"
    assert job["report"]["settings"]["overrides"] == {"reasoning_marker": "on"}


async def test_the_mcp_tool_takes_ocr_prompt(db, bench):  # noqa: F811
    from tests.test_reocr_compare import _as_caller, _Ctx, _primary_slug

    await _seed(db)
    slug = await _primary_slug(db)
    with _as_caller(admin=True, pid=""):
        refused = json.loads(await tool.curated_reocr_compare(
            _Ctx(db), [501], patient_slug=slug, ocr_prompt="fancy"))  # fmt: skip
        assert (refused["error"], refused["param"]) == ("invalid_value", "ocr_prompt")
        out = json.loads(await tool.curated_reocr_compare(
            _Ctx(db), [501], patient_slug=slug, ocr_prompt="plain"))  # fmt: skip
    assert out["kind"] == "reocr_compare"
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    assert [c["ocr_prompt"] for c in bench] == ["plain"]


# ── locks ───────────────────────────────────────────────────────────────


def _fn(mod: str, name: str):
    tree = ast.parse((SRC / mod).read_text())
    funcs = (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))
    return next(n for n in funcs if n.name == name)


def _params(fn) -> set[str]:
    return {a.arg for a in [*fn.args.args, *fn.args.kwonlyargs]}


def test_write_and_production_entry_points_take_no_ocr_prompt():
    for name in ("curated_reocr", "start_reocr", "_reocr_job", "curated_reread_verify",
                 "start_reread", "_reread_job", "curated_folder_run",
                 "curated_restore_sidecar", "curated_promote_candidates",
                 "curated_classify_scorecard", "curated_extraction_scorecard"):  # fmt: skip
        assert "ocr_prompt" not in _params(_fn("tools/curated.py", name)), name
    assert "ocr_prompt" in _params(_fn("tools/curated.py", "curated_reocr_compare"))
    assert tool.COMPARE_KIND in tool._NO_WRITE_KINDS


def test_production_callers_never_pass_ocr_prompt_to_the_read():
    targets = {"reread_isolated", "reread", "_vision_passes", "compare_one"}
    for path in (SRC / "curated" / "extract.py", SRC / "curated" / "runner.py",
                 SRC / "holding_extract.py", SRC / "curated" / "reread_verify.py"):  # fmt: skip
        if not path.exists():
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name in targets:
                    assert "ocr_prompt" not in {k.arg for k in node.keywords}, (path.name, name)
    # in the tools module only the compare job threads it
    tools_tree = ast.parse((SRC / "tools" / "curated.py").read_text())
    for fn in ast.walk(tools_tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                passes = "ocr_prompt" in {k.arg for k in node.keywords}
                if name in targets and passes and fn.name != "_reocr_compare_job":
                    raise AssertionError((fn.name, name))
    # the literal lives in one place
    users = [p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py")
             if "PLAIN_OCR_PROMPT" in p.read_text()]  # fmt: skip
    assert users == ["curated/reocr.py"]
