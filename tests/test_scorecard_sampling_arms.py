"""Dry-run sampling arms of the two scorecards.

Classification scorecard: a per-job ``sampling`` with EITHER prompt variant
(``greedy`` | ``thinking`` | the scorecard-only ``non_thinking`` = the
model-card non-thinking profile), threaded ``curated_classify_scorecard`` →
``classify_scorecard.run_once`` → ``classify.propose``.

Extraction scorecard: a per-job ``answer_budget`` (bounded int, the
thinking-off ``max_tokens``) and the dry-only sampling profile ``qwen_pp0``
(the non-thinking profile with presence_penalty 0), carried by the job's
``CallSettings``.

Neither value is a valid production env value, no write path takes them, and
with nothing set every request body is the production one.

Fake LM Studio = ``httpx.MockTransport`` (no socket). Synthetic data only.
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path

import pytest

from oncofiles import config
from oncofiles.curated import classify, llm, llm_extract_call
from oncofiles.curated import classify_scorecard as csc
from oncofiles.curated import scorecard as sc
from oncofiles.tools import curated as tool
from tests import test_926_classify_scorecard as t926
from tests import test_extraction_scorecard as tex
from tests.helpers import PATIENT_A_UUID
from tests.test_scorecard_model_override import (  # noqa: F401
    _classify,
    _rows,
    classify_env,
    lmstudio,
    seeded_926,
    seeded_ex,
    t926_scorecard_env,
)

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
SAMPLING_KEYS = ("temperature", "top_p", "top_k", "presence_penalty")
NON_THINKING = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "presence_penalty": 1.5}
THINKING = {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
PP0 = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "presence_penalty": 0.0}


def _propose(lmstudio, variant, **kw):  # noqa: F811
    classify.propose(t926.CONTRACT, "Synthetic text 2027.", variant=variant, **kw)
    body = lmstudio.bodies.pop()
    assert lmstudio.bodies == []
    return body


def _sampling(body: dict) -> dict:
    return {k: body[k] for k in SAMPLING_KEYS if k in body}


def _without_sampling(body: dict) -> dict:
    return {k: v for k, v in body.items() if k not in SAMPLING_KEYS}


# ── classification: request bodies ──────────────────────────────────────


def test_profiles_are_the_model_card_values():
    assert llm.SAMPLING_PROFILES["qwen_non_thinking"] == NON_THINKING
    assert llm.SAMPLING_PROFILES["qwen_thinking"] == THINKING
    assert llm.SAMPLING_PROFILES["qwen_pp0"] == PP0
    assert llm.SAMPLING_PROFILES["greedy"] == {"temperature": 0.0}


def test_v1_without_sampling_and_with_greedy_is_the_production_body(lmstudio):  # noqa: F811
    default = _propose(lmstudio, "v1")
    assert _propose(lmstudio, "v1", sampling=None) == default
    assert _propose(lmstudio, "v1", sampling="greedy") == default
    assert _sampling(default) == {"temperature": 0.0}
    assert "chat_template_kwargs" not in default


@pytest.mark.parametrize(("mode", "params"), [("non_thinking", NON_THINKING),
                                              ("thinking", THINKING)])  # fmt: skip
def test_v1_with_a_profile_changes_only_the_sampling_parameters(lmstudio, mode, params):  # noqa: F811
    default = _propose(lmstudio, "v1")
    arm = _propose(lmstudio, "v1", sampling=mode)
    assert _sampling(arm) == params
    assert _without_sampling(arm) == _without_sampling(default)


def test_the_arm_v1_marker_on_non_thinking_profile(lmstudio):  # noqa: F811
    marker_only = _propose(lmstudio, "v1", reasoning_marker="on")
    arm = _propose(lmstudio, "v1", reasoning_marker="on", sampling="non_thinking")
    assert _sampling(arm) == NON_THINKING
    assert arm["chat_template_kwargs"] == {"enable_thinking": False}
    assert arm["messages"][0]["content"].endswith(llm.REASONING_OFF_MARKER)
    assert _without_sampling(arm) == _without_sampling(marker_only)


def test_v2_takes_the_non_thinking_profile_too_and_its_env_default_is_unchanged(lmstudio):  # noqa: F811
    default = _propose(lmstudio, "v2")
    assert _sampling(default) == THINKING
    assert _propose(lmstudio, "v2", sampling="thinking") == default
    arm = _propose(lmstudio, "v2", sampling="non_thinking")
    assert _sampling(arm) == NON_THINKING
    assert _without_sampling(arm) == _without_sampling(default)
    assert _sampling(_propose(lmstudio, "v2", sampling="greedy")) == {"temperature": 0.0}


def test_propose_refuses_an_unknown_scorecard_mode_under_v1():
    with pytest.raises(ValueError):
        classify.sampling_request("v1", "hot")


def test_stats_name_the_mode(lmstudio):  # noqa: F811
    for kw, mode in (({}, "legacy"), ({"sampling": "greedy"}, "legacy"),
                     ({"sampling": "non_thinking"}, "non_thinking")):  # fmt: skip
        stats: dict = {}
        classify.propose(t926.CONTRACT, "Synthetic text 2027.", variant="v1", stats=stats, **kw)
        assert stats["sampling"] == mode
    lmstudio.bodies.clear()


# ── classification: the env cannot select the scorecard-only value ──────


def test_the_env_cannot_select_non_thinking(monkeypatch, lmstudio):  # noqa: F811
    assert "non_thinking" not in classify.SAMPLING_MODES
    assert set(classify.SAMPLING_MODES) == {"thinking", "greedy"}
    assert classify.SCORECARD_SAMPLING_MODES["non_thinking"] == "qwen_non_thinking"
    monkeypatch.setattr(config, "CURATED_CLASSIFY_SAMPLING", "non_thinking")
    assert classify.sampling_mode() == "thinking"  # unknown env value: the default
    assert classify.sampling_mode("non_thinking") == "non_thinking"  # a job's override
    assert _sampling(_propose(lmstudio, "v2")) == THINKING
    # under v1 the env is never read at all
    assert _sampling(_propose(lmstudio, "v1")) == {"temperature": 0.0}
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", "v2")
    assert classify.cache_version().endswith(":thinking")


# ── classification: settings, versions, comparison ──────────────────────


def test_request_settings_and_sampling_params():
    assert csc.request_settings(None, "v1") == {
        "prompt_variant": "v1", "sampling": "legacy", "thinking": "default"}  # fmt: skip
    assert csc.request_settings("greedy", "v1")["sampling"] == "legacy"
    assert csc.request_settings("non_thinking", "v1", "on") == {
        "prompt_variant": "v1", "sampling": "non_thinking", "thinking": "off",
        "reasoning_marker": "on"}  # fmt: skip
    assert csc.request_settings("non_thinking", "v2")["thinking"] == "on"
    none = dict.fromkeys(SAMPLING_KEYS)
    assert csc.sampling_params(None, "v1") == {**none, "temperature": 0.0}
    assert csc.sampling_params("greedy", "v1") == {**none, "temperature": 0.0}
    assert csc.sampling_params("non_thinking", "v1") == NON_THINKING
    assert csc.sampling_params("thinking", "v1") == {**none, **THINKING}
    assert csc.sampling_params(None, "v2") == {**none, **THINKING}


def test_classification_compare_lists_sampling_and_keeps_the_delta():
    assert "sampling" in csc.INFO_FIELDS and "sampling" not in csc.DEFINITION_FIELDS
    base = csc.versions(sampling="legacy", prompt_variant="v1")
    arm = csc.versions(sampling="non_thinking", prompt_variant="v1")
    out = csc.compare({"versions": base, "totals": {}, "per_document": []}, arm, {}, [])
    assert out["baseline_comparable"] is True
    assert out["definition_changed"] == {"sampling": ["legacy", "non_thinking"]}
    assert out["per_document_delta"] is not None


async def test_classify_scorecard_refuses_a_bad_sampling_before_anything(
    seeded_926,  # noqa: F811
    classify_env,  # noqa: F811
):
    for bad in ("hot", "qwen_non_thinking", "qwen_pp0", "legacy", ""):
        out = await _classify(seeded_926, sampling=bad)
        assert (out["error"], out["param"]) == ("invalid_value", "sampling"), bad
    assert tool._reocr_jobs == {} and await _rows(seeded_926) == []
    assert classify_env.bodies == []


async def test_classify_scorecard_runs_the_arm_and_echoes_it(
    seeded_926,  # noqa: F811
    classify_env,  # noqa: F811
):
    db = seeded_926
    await _classify(db, label="base")
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    assert t926.SEEN_KWARGS and all(kw == {} for kw in t926.SEEN_KWARGS)
    base = json.loads(await tool.curated_reocr_status(t926._ctx(db)))["report"]
    assert base["settings"]["sampling"] == "legacy"
    assert base["settings"]["sampling_params"] == {
        "temperature": 0.0, "top_p": None, "top_k": None, "presence_penalty": None}  # fmt: skip
    assert "sampling" not in base["settings"]["overrides"]
    t926.SEEN_KWARGS.clear()
    started = await _classify(db, label="arm", prompt_variant="v1", sampling="non_thinking",
                              reasoning_marker="on")  # fmt: skip
    assert started["kind"] == "classify_scorecard", started
    assert started["sampling"] == "non_thinking"
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    assert t926.SEEN_KWARGS and all(
        kw == {**NON_THINKING, "thinking": False, "reasoning_marker": True}
        for kw in t926.SEEN_KWARGS
    )
    report = json.loads(await tool.curated_reocr_status(t926._ctx(db)))["report"]
    settings = report["settings"]
    assert settings["prompt_variant"] == "v1" and settings["sampling"] == "non_thinking"
    assert settings["sampling_params"] == NON_THINKING
    assert settings["thinking"] == "off" and settings["reasoning_marker"] == "on"
    assert settings["overrides"] == {
        "prompt_variant": "v1", "sampling": "non_thinking", "reasoning_marker": "on"}  # fmt: skip
    assert report["versions"]["sampling"] == "non_thinking"
    assert report["definition_changed"]["sampling"] == ["legacy", "non_thinking"]
    assert report["per_document_delta"] is not None
    stored = json.loads((await _rows(db))[-1]["report_json"])
    assert stored["versions"]["sampling"] == "non_thinking"
    assert stored["settings"]["sampling_params"] == NON_THINKING


async def test_classify_scorecard_sampling_alone_keeps_the_delta(
    seeded_926,  # noqa: F811
    classify_env,  # noqa: F811
):
    db = seeded_926
    await _classify(db, label="base")
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    t926.SEEN_KWARGS.clear()
    await _classify(db, label="greedy", sampling="greedy")
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    assert t926.SEEN_KWARGS and all(kw == {} for kw in t926.SEEN_KWARGS)  # production request
    report = json.loads(await tool.curated_reocr_status(t926._ctx(db)))["report"]
    assert report["settings"]["sampling"] == "legacy"
    assert report["settings"]["overrides"] == {"sampling": "greedy"}
    assert report["baseline_comparable"] is True and report["definition_changed"] == {}
    t926.SEEN_KWARGS.clear()
    await _classify(db, label="thinking", sampling="thinking")
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    assert t926.SEEN_KWARGS and all(kw == THINKING for kw in t926.SEEN_KWARGS)
    report = json.loads(await tool.curated_reocr_status(t926._ctx(db)))["report"]
    assert report["baseline_comparable"] is True and report["delta"] is not None
    assert report["definition_changed"] == {"sampling": ["legacy", "thinking"]}


# ── extraction: CallSettings ────────────────────────────────────────────


def _call_kwargs(cfg) -> dict:
    calls = []

    def fake(system, user, info=None, **kw):
        calls.append(kw)
        return "{}"

    res = llm_extract_call.PageResult(page_number=1)
    llm_extract_call.call_and_parse(
        res, system="S", user="U", response_format=None, parse_content=json.loads,
        parse_reasoning=json.loads, cfg=cfg, chat=fake,
    )  # fmt: skip
    (kw,) = calls
    return kw


def test_unset_overrides_leave_the_extraction_call_unchanged(monkeypatch):
    for name, value in (("LLM_EXTRACT_THINKING", "off"), ("LLM_EXTRACT_SAMPLING", "qwen"),
                        ("LLM_EXTRACT_ANSWER_BUDGET", 4000)):  # fmt: skip
        monkeypatch.setattr(config, name, value)
    plain = llm_extract_call.settings()
    assert plain == llm_extract_call.settings(sampling=None, answer_budget=None)
    assert plain.max_tokens == 4000 and plain.sampling == "qwen"
    assert plain.params == NON_THINKING
    kw = _call_kwargs(plain)
    assert kw["max_tokens"] == 4000 and {k: kw[k] for k in SAMPLING_KEYS} == NON_THINKING
    assert "answer_budget" not in plain.report() and "answer_budget" not in kw


def test_qwen_pp0_and_answer_budget_reach_the_call(monkeypatch):
    monkeypatch.setattr(config, "LLM_EXTRACT_THINKING", "off")
    monkeypatch.setattr(config, "LLM_EXTRACT_ANSWER_BUDGET", 4000)
    cfg = llm_extract_call.settings(sampling="qwen_pp0", answer_budget=6000)
    assert cfg.sampling == "qwen_pp0" and cfg.max_tokens == 6000 and cfg.params == PP0
    kw = _call_kwargs(cfg)
    assert kw["max_tokens"] == 6000 and {k: kw[k] for k in SAMPLING_KEYS} == PP0
    report = cfg.report()
    assert report["sampling"] == "qwen_pp0" and report["max_tokens"] == 6000
    assert {k: report[k] for k in SAMPLING_KEYS} == PP0
    # the profile is the same whatever the thinking mode
    assert llm_extract_call.sampling_params("qwen_pp0", True) == PP0
    # the old modes are untouched
    assert llm_extract_call.sampling_params("qwen", False) == NON_THINKING
    assert llm_extract_call.sampling_params("qwen", True) == THINKING
    assert llm_extract_call.sampling_params("greedy", False) == {"temperature": 0.0}


def test_the_env_cannot_select_qwen_pp0(monkeypatch):
    assert llm_extract_call.SAMPLING_MODES == ("greedy", "qwen")
    assert "qwen_pp0" in llm_extract_call.OVERRIDE_SAMPLING_MODES
    monkeypatch.setattr(config, "LLM_EXTRACT_THINKING", "off")
    monkeypatch.setattr(config, "LLM_EXTRACT_SAMPLING", "qwen_pp0")
    cfg = llm_extract_call.settings()
    assert cfg.sampling == "qwen" and cfg.params == NON_THINKING


@pytest.mark.parametrize("bad", [999, 8001, 0, -1, True, "4000", 4000.0])
def test_answer_budget_bounds(bad):
    with pytest.raises(ValueError, match="answer_budget"):
        llm_extract_call.validate_overrides(answer_budget=bad)
    with pytest.raises(ValueError, match="answer_budget"):
        llm_extract_call.settings(answer_budget=bad)


def test_answer_budget_limits_and_the_context_guard():
    from oncofiles.curated import llm_extract_clinical as lx

    low, high = llm_extract_call.ANSWER_BUDGET_MIN, llm_extract_call.ANSWER_BUDGET_MAX
    assert (low, high) == (1000, 8000)
    llm_extract_call.validate_overrides(answer_budget=low)
    llm_extract_call.validate_overrides(answer_budget=high)
    # the largest system prompt + a full page + the largest budget fit the window
    prompt_tokens = lx.MAX_SYSTEM_PROMPT_CHARS / lx.CHARS_PER_TOKEN
    assert prompt_tokens + lx.PAGE_TOKEN_ALLOWANCE + high < lx.CONTEXT_TOKENS


def test_answer_budget_is_refused_with_thinking_on(monkeypatch):
    with pytest.raises(ValueError, match="thinking off"):
        llm_extract_call.settings(thinking="on", answer_budget=3000)
    monkeypatch.setattr(config, "LLM_EXTRACT_THINKING", "on")
    with pytest.raises(ValueError, match="thinking off"):
        llm_extract_call.settings(answer_budget=3000)
    assert llm_extract_call.settings(thinking="off", answer_budget=3000).max_tokens == 3000


def test_unknown_sampling_is_refused():
    for bad in ("qwen_non_thinking", "non_thinking", "pp0", ""):
        with pytest.raises(ValueError, match="sampling"):
            llm_extract_call.validate_overrides(sampling=bad)


# ── extraction: versions and comparison ─────────────────────────────────


def test_extraction_versions_record_the_arms_only_when_set():
    base = {"extractor": "lab-x", "verifier": 3, "clinical_extractor": "clin-x",
            "clinical_verifier": 4}  # fmt: skip
    plain = sc.versions(**base)
    assert "sampling" not in plain and "answer_budget" not in plain
    arm = sc.versions(**base, sampling="qwen_pp0", answer_budget=6000)
    assert arm["sampling"] == "qwen_pp0" and arm["answer_budget"] == "6000"
    assert {"sampling", "answer_budget"} <= set(sc.OVERRIDE_FIELDS)
    assert sc.versions_of({"versions": arm}) == arm
    out = sc.compare({"versions": plain, "totals": {}}, arm, {})
    assert out["baseline_comparable"] is False and out["delta"] is None
    assert out["definition_changed"] == {"sampling": [None, "qwen_pp0"],
                                         "answer_budget": [None, "6000"]}  # fmt: skip
    assert sc.compare({"versions": arm, "totals": {}}, arm, {})["baseline_comparable"] is True
    # an older baseline (no such keys) stays comparable with a job that sets neither
    assert sc.compare({"versions": plain, "totals": {}}, plain, {})["baseline_comparable"] is True


# ── extraction: the scorecard tool ──────────────────────────────────────


async def test_extraction_scorecard_runs_the_arm_and_echoes_it(monkeypatch, seeded_ex):  # noqa: F811
    seen = []

    def chat(system, user, info=None, **kw):
        seen.append({"max_tokens": kw.get("max_tokens"),
                     **{k: kw[k] for k in SAMPLING_KEYS if k in kw}})  # fmt: skip
        return tex.chat(system, user, info=info, **kw)

    monkeypatch.setattr(llm, "chat", chat)
    monkeypatch.setattr(config, "LLM_EXTRACT_THINKING", "off")
    monkeypatch.setattr(config, "LLM_EXTRACT_SAMPLING", "qwen")
    monkeypatch.setattr(config, "LLM_EXTRACT_ANSWER_BUDGET", 4000)
    base = (await tex._run(seeded_ex, label="base"))["report"]
    assert seen and all(s == {"max_tokens": 4000, **NON_THINKING} for s in seen)
    assert "sampling" not in base["versions"] and "answer_budget" not in base["versions"]
    assert base["settings"]["overrides"]["sampling"] is None
    assert "answer_budget" not in base["settings"]["overrides"]
    seen.clear()
    report = (await tex._run(seeded_ex, label="arm", sampling="qwen_pp0",
                             answer_budget=6000))["report"]  # fmt: skip
    assert seen and all(s == {"max_tokens": 6000, **PP0} for s in seen)
    settings = report["settings"]
    assert settings["sampling"] == "qwen_pp0" and settings["max_tokens"] == 6000
    assert {k: settings[k] for k in SAMPLING_KEYS} == PP0
    assert settings["overrides"]["sampling"] == "qwen_pp0"
    assert settings["overrides"]["answer_budget"] == 6000
    assert report["versions"]["sampling"] == "qwen_pp0"
    assert report["versions"]["answer_budget"] == "6000"
    assert report["baseline_comparable"] is False and report["delta"] is None
    assert report["definition_changed"] == {"sampling": [None, "qwen_pp0"],
                                            "answer_budget": [None, "6000"]}  # fmt: skip
    stored = json.loads((await _rows(seeded_ex))[-1]["report_json"])
    assert stored["versions"]["answer_budget"] == "6000"
    assert stored["settings"]["max_tokens"] == 6000


@pytest.mark.parametrize("kw", [{"answer_budget": 500}, {"answer_budget": 9000},
                                {"sampling": "non_thinking"},
                                {"thinking": "on", "answer_budget": 3000}])  # fmt: skip
async def test_extraction_scorecard_refuses_bad_arms_before_anything(seeded_ex, kw):  # noqa: F811
    with pytest.raises(ValueError):
        await tool.curated_extraction_scorecard(tex._ctx(seeded_ex), [tex.DOC_A], **kw)
    assert tool._reocr_jobs == {} and await _rows(seeded_ex) == []


# ── locks: never on a write path, only the scorecard path passes them ───


def _fn(mod: str, name: str):
    tree = ast.parse((SRC / mod).read_text())
    funcs = (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))
    return next(n for n in funcs if n.name == name)


def _params(fn) -> set[str]:
    return {a.arg for a in [*fn.args.args, *fn.args.kwonlyargs]}


def test_write_paths_refuse_the_arms():
    for kw in ({"answer_budget": 3000}, {"sampling": "qwen_pp0"}):
        with pytest.raises(ValueError, match="only on a dry run"):
            llm_extract_call.refuse_overrides_on_write(write=True, **kw)
        llm_extract_call.refuse_overrides_on_write(write=False, **kw)
    # every extraction write tool passes its sampling through the refusal
    for name in ("_start_clinical", "_clinical_job", "curated_lab_extract", "_lab_job"):
        calls = [n for n in ast.walk(_fn("tools/curated.py", name)) if isinstance(n, ast.Call)
                 and getattr(n.func, "attr", None) == "refuse_overrides_on_write"]  # fmt: skip
        assert calls and all("sampling" in {k.arg for k in c.keywords} for c in calls)


def test_only_the_extraction_scorecard_takes_an_answer_budget():
    """No write tool, preview or other job has the parameter, and the only
    ``settings(... answer_budget=…)`` calls sit in the scorecard tool and its job."""
    allowed = {"curated_extraction_scorecard", "_scorecard_job", "_overrides"}
    tree = ast.parse((SRC / "tools" / "curated.py").read_text())
    with_param = set()
    passing = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if "answer_budget" in _params(fn):
            with_param.add(fn.name)
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and any(k.arg == "answer_budget" for k in node.keywords):
                passing.add(fn.name)
    assert with_param == allowed
    assert passing <= {"curated_extraction_scorecard", "_scorecard_job"}
    # outside tools/curated.py nothing passes the keyword
    for path in SRC.rglob("*.py"):
        if path.parts[-2:] == ("tools", "curated.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") != "validate_overrides":
                assert all(k.arg != "answer_budget" for k in node.keywords), path.name


def test_only_the_classification_scorecard_passes_sampling_to_propose():
    """The curated run and every other caller of ``classify.propose`` never
    pass ``sampling``; only ``classify_scorecard.run_once``, which only the
    scorecard job calls."""
    assert "sampling" in _params(_fn("tools/curated.py", "curated_classify_scorecard"))
    assert "sampling" not in _params(_fn("tools/curated.py", "curated_folder_run"))
    assert "sampling" not in _params(_fn("tools/curated.py", "cached_propose"))
    found = 0
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name != "propose" or getattr(getattr(func, "value", None), "id", "") != "classify":
                continue
            kws = {k.arg for k in node.keywords}
            spread = any(k.arg is None for k in node.keywords)
            if path.name == "classify_scorecard.py":
                found += 1
                assert "sampling" in kws
                continue
            assert "sampling" not in kws and not spread, (path.name, node.lineno)
    assert found == 1
    callers = []
    for fn in ast.walk(ast.parse((SRC / "tools" / "curated.py").read_text())):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and node.attr == "run_once":
                assert getattr(node.value, "id", "") == "csc"
                callers.append(fn.name)
    assert callers == ["_classify_scorecard_job"]


def test_docs_name_the_arguments():
    page = (SRC.parent.parent / "docs" / "ops" / "scorecard_arms.md").read_text()
    for word in ("non_thinking", "qwen_pp0", "answer_budget", "curated_classify_scorecard",
                 "curated_extraction_scorecard"):  # fmt: skip
        assert word in page
