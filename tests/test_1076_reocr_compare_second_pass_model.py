"""#1076 / #1137: the dry re-OCR compare's per-job ``second_pass_model``.

The two-pass guard (#883) reads every page twice; with the same model both
times the agreement is not independent. ``second_pass_model`` sends pass 2
(the halves, or the whole page with ``REOCR_SECOND_PASS_TILES=1``) to another
model with the plain prompt and no system message; pass 1, the orientation
question, its probe readings and the near-empty retry stay with the pass-1
model. Validated like ``model`` before anything starts, threaded explicitly,
echoed in ``settings``, never taken by a write path or production caller.
Without it every request body is unchanged.

Fake LM Studio = ``httpx.MockTransport`` (no socket). Synthetic data only
(invented ids and model names, dates 2031+).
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
from oncofiles.curated import llm, orientation, reocr, reocr_child
from oncofiles.curated import reocr_compare as rc
from oncofiles.curated.reocr import Reread
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_reocr_compare import SIDECAR, _Drive, _row, _seed, env  # noqa: F401
from tests.test_reocr_compare_model_override import (  # noqa: F401
    BENCH_MODEL,
    PROD_MODEL,
    UNLOADED,
    _inked_pdf,
    bench,
    lmstudio,
    vocab,
)

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
SECOND = BENCH_MODEL  # in the fake model list: a loaded second reader
NAME = "20310611_Synth_601.pdf"


def _read(**kw) -> Reread:
    return reocr.reread(NAME, _inked_pdf(), "application/pdf", passes=2, doc_ref=601,
                        purpose="reocr", **kw)  # fmt: skip


def _roles(body: dict) -> list[str]:
    return [m["role"] for m in body["messages"]]


def _lead(body: dict) -> str:
    return body["messages"][-1]["content"][0]["text"]


def _canon(bodies: list[dict]) -> list[str]:
    return [json.dumps(b, sort_keys=True) for b in bodies]


def _untimed(records: list[dict]) -> list[dict]:
    """The usage records without ``seconds``: it is wall-clock time (rounded to
    a tenth), so two reads differ under CPU load (#1572), never by what was
    sent or recorded."""
    assert all(isinstance(r.get("seconds"), float) for r in records)
    return [{k: v for k, v in r.items() if k != "seconds"} for r in records]


# ── the read ────────────────────────────────────────────────────────────


def test_without_it_every_request_body_is_byte_for_byte_unchanged(lmstudio):  # noqa: F811
    """No keyword and an explicit None send exactly the same bytes, and the
    usage records carry nothing new."""
    base = _read()
    base_bodies, lmstudio.bodies = lmstudio.bodies, []
    same = _read(second_pass_model=None)
    assert _canon(lmstudio.bodies) == _canon(base_bodies)
    assert _untimed(same.llm_passes) == _untimed(base.llm_passes)
    for body in base_bodies:
        assert body["model"] == PROD_MODEL
        assert _roles(body) == ["system", "user"]
        assert reocr.PLAIN_OCR_PROMPT not in json.dumps(body)
    assert all("second_pass" not in r and "model" not in r for r in base.llm_passes)


def test_pass_two_goes_to_the_second_model_and_nothing_else_changes(lmstudio):  # noqa: F811
    base = _read()
    base_bodies, lmstudio.bodies = lmstudio.bodies, []
    rr = _read(second_pass_model=SECOND)
    bodies = lmstudio.bodies
    # orientation, pass 1, two pass-2 halves (production: no retry)
    assert len(bodies) == len(base_bodies) == 4
    # the orientation question and pass 1: byte for byte the production request
    assert _canon(bodies[:2]) == _canon(base_bodies[:2])
    assert bodies[0]["messages"][0]["content"].startswith(orientation.ORIENTATION_PROMPT[:40])
    for body in bodies[2:]:  # the halves
        assert body["model"] == SECOND
        assert _roles(body) == ["user"]  # no system message at all
        assert _lead(body) == reocr.PLAIN_OCR_PROMPT
        assert reocr.REOCR_SYSTEM_PROMPT[:40] not in json.dumps(body)
    assert config.LOCAL_LLM_MODEL == PROD_MODEL  # nothing global changed
    assert rr.engine == PROD_MODEL  # the engine is the pass-1 reader
    second = [r for r in rr.llm_passes if r.get("second_pass")]
    assert second and len(second) == second[0]["tiles"] == reocr.second_pass_tiles()
    assert sorted(r["tile"] for r in second) == list(range(1, len(second) + 1))
    assert all(r["model"] == SECOND and r["ocr_prompt"] == "plain" for r in second)
    assert all(r["pass"] == 2 for r in second)
    first = [r for r in rr.llm_passes if not r.get("second_pass")]
    assert first and all("model" not in r for r in first)
    assert rr.error is None and rr.method == "vision2"
    assert rr.pages == base.pages  # the fake reads the same page either way


def test_with_whole_page_second_pass_the_page_goes_to_the_second_model(lmstudio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "REOCR_SECOND_PASS_TILES", 1)
    rr = _read(second_pass_model=SECOND)
    assert [b["model"] for b in lmstudio.bodies] == [PROD_MODEL, PROD_MODEL, SECOND]
    assert _roles(lmstudio.bodies[-1]) == ["user"]
    second = [r for r in rr.llm_passes if r.get("second_pass")]
    assert len(second) == 1 and "tile" not in second[0]


def test_the_job_model_stays_on_pass_one_and_the_orientation(lmstudio):  # noqa: F811
    first_model = "invented/pass-one-reader"
    rr = _read(model=first_model, second_pass_model=SECOND)
    assert [b["model"] for b in lmstudio.bodies] == [first_model, first_model, SECOND, SECOND]
    assert rr.engine == first_model
    assert {r["model"] for r in rr.llm_passes if not r.get("second_pass")} == {first_model}


def test_the_near_empty_retry_stays_with_the_pass_one_model(lmstudio, monkeypatch):  # noqa: F811
    """With the rollback env the passes think and answer near-empty, so each
    is retried with thinking off: the retry of a pass-2 half is the pass-1
    model with the pass-1 request, never the second reader."""
    monkeypatch.setattr(config, "OCR_REASONING_MARKER", False)
    rr = _read(second_pass_model=SECOND)
    retries = [r for r in rr.llm_passes if r.get("retry")]
    assert retries and all("model" not in r and not r.get("second_pass") for r in retries)
    assert any(r["pass"] == 2 for r in retries)
    for body in lmstudio.bodies:
        if body["model"] == SECOND:
            assert _roles(body) == ["user"] and _lead(body) == reocr.PLAIN_OCR_PROMPT
        else:
            assert _roles(body) == ["system", "user"]
    assert len(lmstudio.bodies) == len(rr.llm_passes)


def test_a_probe_reading_stays_with_the_pass_one_model(lmstudio, monkeypatch):  # noqa: F811
    monkeypatch.setattr(orientation, "parse_orientation",
                        lambda answer: orientation.Guess(None, False))  # fmt: skip
    rr = _read(second_pass_model=SECOND)
    probes = [r for r in rr.llm_passes if r.get("orientation_probe")]
    assert probes and all("model" not in r for r in probes)
    assert sum(b["model"] == SECOND for b in lmstudio.bodies) == 2  # the two halves only


def test_chat_refuses_system_text_without_the_system_role():
    with pytest.raises(ValueError, match="system_role=False"):
        llm.chat("a system text", "hello", system_role=False)


# ── the child process ───────────────────────────────────────────────────


def test_the_child_header_carries_it_only_when_given(monkeypatch):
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
    reocr.reread_isolated("a.pdf", b"%PDF-x", passes=2, doc_ref=1, second_pass_model=SECOND)
    default, second = (json.loads(s.split(b"\n", 1)[0]) for s in sent)
    assert "second_pass_model" not in default
    assert second["second_pass_model"] == SECOND
    assert {k: v for k, v in second.items() if k != "second_pass_model"} == default


@pytest.mark.parametrize(("value", "passed"), [(None, False), (SECOND, True),
                                               ("has space", False), (7, False),
                                               ("", False)])  # fmt: skip
def test_the_child_passes_only_a_valid_model_id(monkeypatch, capsys, value, passed):
    seen: dict = {}

    def fake_reread(name, content, mime="", **kw):
        seen.update(kw)
        return Reread(["x"], "vision2", "e")

    monkeypatch.setattr(reocr, "reread", fake_reread)
    header = {"name": "a.pdf", "mime": "", "passes": 2, "purpose": "reocr"}
    if value is not None:
        header["second_pass_model"] = value
    stdin = type("S", (), {"buffer": io.BytesIO(json.dumps(header).encode() + b"\n%PDF")})()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "argv", ["reocr_child"])
    assert reocr_child.main() == 0
    assert ("second_pass_model" in seen) is passed
    if passed:
        assert seen["second_pass_model"] == SECOND
    capsys.readouterr()


def test_compare_one_passes_it_to_the_reader_only_when_given(vocab):  # noqa: F811
    seen: list[dict] = []

    def reader(name, content, mime="", **kw):
        seen.append(kw)
        return Reread(["Hemoglobin 140"], "vision2", "qwen-local")

    drive = _Drive({"side": SIDECAR.encode(), "src": b"%PDF-synthetic"})
    rc.compare_one(drive, _row(), vocab, reader=reader)
    rc.compare_one(drive, _row(), vocab, reader=reader, second_pass_model=SECOND)
    assert "second_pass_model" not in seen[0]
    assert seen[1]["second_pass_model"] == SECOND


# ── the job ─────────────────────────────────────────────────────────────


async def _start(db, **kw):
    return await tool.start_reocr_compare(db, PRIMARY_TEST_UUID, [501], **kw)


@pytest.mark.parametrize("bad", ["", "has space", "x" * 201, 7, "a;b"])
async def test_an_invalid_id_is_refused_before_anything(db, bench, lmstudio, bad):  # noqa: F811
    await _seed(db)
    out = await _start(db, second_pass_model=bad)
    assert out == {"error": "invalid_value", "param": "second_pass_model"}
    assert tool._reocr_jobs == {} and bench == []
    assert lmstudio.model_requests == 0


async def test_a_model_not_in_the_list_is_refused_before_any_lookup(
    db,
    bench,  # noqa: F811
    lmstudio,  # noqa: F811
    monkeypatch,
):
    await _seed(db)

    async def no_targets(*a, **k):
        raise AssertionError("no document is looked up before the model check")

    monkeypatch.setattr(tool, "_compare_targets", no_targets)
    out = await _start(db, second_pass_model=UNLOADED)
    assert out["error"] == "model_not_allowed" and out["model"] == UNLOADED
    assert out["field"] == "second_pass_model"
    assert tool._reocr_jobs == {} and bench == [] and lmstudio.bodies == []


async def test_it_is_threaded_and_echoed(db, bench):  # noqa: F811
    await _seed(db)
    out = await _start(db, second_pass_model=SECOND)
    assert out.get("kind") == "reocr_compare", out
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    assert job["report"]["settings"] == {
        "model": PROD_MODEL, "reasoning_marker": "on", "ocr_prompt": "production",
        "second_pass_model": SECOND, "overrides": {"second_pass_model": SECOND},
    }  # fmt: skip
    assert job["second_pass_model"] == SECOND
    assert [c["second_pass_model"] for c in bench] == [SECOND]
    assert "model" not in bench[0]


async def test_without_it_the_job_settings_are_unchanged(db, bench, lmstudio):  # noqa: F811
    await _seed(db)
    await _start(db)
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    assert "second_pass_model" not in job["report"]["settings"]
    assert ["second_pass_model" in c for c in bench] == [False]
    assert lmstudio.model_requests == 0


async def test_the_mcp_tool_takes_it(db, bench):  # noqa: F811
    from tests.test_reocr_compare import _as_caller, _Ctx, _primary_slug

    await _seed(db)
    slug = await _primary_slug(db)
    with _as_caller(admin=True, pid=""):
        refused = json.loads(await tool.curated_reocr_compare(
            _Ctx(db), [501], patient_slug=slug, second_pass_model=UNLOADED))  # fmt: skip
        assert refused["error"] == "model_not_allowed"
        out = json.loads(await tool.curated_reocr_compare(
            _Ctx(db), [501], patient_slug=slug, second_pass_model=SECOND))  # fmt: skip
    assert out["kind"] == "reocr_compare"
    await asyncio.wait_for(tool._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    assert [c["second_pass_model"] for c in bench] == [SECOND]


# ── locks ───────────────────────────────────────────────────────────────


def _fn(mod: str, name: str):
    tree = ast.parse((SRC / mod).read_text())
    funcs = (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))
    return next(n for n in funcs if n.name == name)


def _params(fn) -> set[str]:
    return {a.arg for a in [*fn.args.args, *fn.args.kwonlyargs]}


def test_write_and_production_entry_points_take_no_second_pass_model():
    for name in ("curated_reocr", "start_reocr", "_reocr_job", "curated_reread_verify",
                 "start_reread", "_reread_job", "curated_folder_run",
                 "curated_restore_sidecar", "curated_promote_candidates",
                 "curated_classify_scorecard", "curated_extraction_scorecard"):  # fmt: skip
        assert "second_pass_model" not in _params(_fn("tools/curated.py", name)), name
    assert "second_pass_model" in _params(_fn("tools/curated.py", "curated_reocr_compare"))
    assert tool.COMPARE_KIND in tool._NO_WRITE_KINDS


def test_production_callers_never_pass_second_pass_model():
    targets = {"reread_isolated", "reread", "_vision_passes", "compare_one", "chat"}
    for path in (SRC / "curated" / "extract.py", SRC / "curated" / "runner.py",
                 SRC / "holding_extract.py", SRC / "curated" / "reread_verify.py",
                 SRC / "curated" / "orientation.py"):  # fmt: skip
        if not path.exists():
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name in targets:
                    kws = {k.arg for k in node.keywords}
                    assert "second_pass_model" not in kws, (path.name, name)
    # in the tools module only the compare job threads it into the read
    tools_tree = ast.parse((SRC / "tools" / "curated.py").read_text())
    name_of_job = "_reocr_compare_job"
    job = next(n for n in ast.walk(tools_tree)
               if isinstance(n, ast.AsyncFunctionDef) and n.name == name_of_job)  # fmt: skip
    inside = {id(n) for n in ast.walk(job)}  # incl. its nested worker function
    found = []
    for node in ast.walk(tools_tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if name not in targets - {"chat"}:
            continue
        kws = {k.arg for k in node.keywords}
        spread = any("second_pass_model" in ast.unparse(k.value)
                     for k in node.keywords if k.arg is None)  # fmt: skip
        if "second_pass_model" in kws or spread:
            assert id(node) in inside, (name, node.lineno)
            found.append(name)
    assert found == ["compare_one"]
    # every module that names it is part of the compare path
    users = sorted(p.relative_to(SRC).as_posix() for p in SRC.rglob("*.py")
                   if "second_pass_model" in p.read_text())  # fmt: skip
    assert users == ["curated/reocr.py", "curated/reocr_child.py",
                     "curated/reocr_compare.py", "tools/curated.py"]  # fmt: skip
