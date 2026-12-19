"""#1059: a per-job ``reasoning_marker`` on both scorecards, dry run only.

``curated_classify_scorecard(reasoning_marker="on"|"off"|null)`` and
``curated_extraction_scorecard(reasoning_marker=…)``: validated before any
slot or run row, threaded explicitly per call to ``llm.chat`` (classify:
``run_once`` → ``propose`` → ``classify.marker_kwargs``; extraction:
``CallSettings``), echoed in ``settings`` (effective value + ``overrides``)
and recorded in ``versions`` only when set, so a set marker is another
definition (no aggregate delta) and earlier baselines stay comparable.
"on" on classification = thinking off + the marker (classification without
reasoning) on either request; null leaves every request body byte for byte.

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


def _system(body: dict) -> str:
    return body["messages"][0]["content"]


def _propose(lmstudio, variant, marker=None):  # noqa: F811
    kw = {"reasoning_marker": marker} if marker is not None else {}
    classify.propose(t926.CONTRACT, "Synthetic text 2027.", variant=variant, **kw)
    body = lmstudio.bodies.pop()
    assert lmstudio.bodies == []
    return body


# ── classify: request bodies ────────────────────────────────────────────


@pytest.mark.parametrize("variant", ["v1", "v2"])
def test_without_a_marker_the_request_is_unchanged_and_off_matches_it(lmstudio, variant):  # noqa: F811
    default = _propose(lmstudio, variant)
    assert _propose(lmstudio, variant, None) == default
    # LLM_REASONING_MARKER is off (the fixture): "off" is the production body
    assert _propose(lmstudio, variant, "off") == default
    assert not _system(default).endswith(llm.REASONING_OFF_MARKER)


def test_on_under_v1_is_thinking_off_with_the_marker(lmstudio):  # noqa: F811
    default = _propose(lmstudio, "v1")
    on = _propose(lmstudio, "v1", "on")
    assert _system(default).endswith(llm.NO_THINK)
    assert _system(on).endswith(llm.REASONING_OFF_MARKER)
    assert llm.NO_THINK not in json.dumps(on["messages"])
    assert on["chat_template_kwargs"] == {"enable_thinking": False}
    assert "chat_template_kwargs" not in default
    rest = ("messages", "chat_template_kwargs")
    assert {k: v for k, v in on.items() if k not in rest} == {
        k: v for k, v in default.items() if k not in rest
    }  # temperature, budget, model, effort: the same request otherwise


def test_on_under_v2_replaces_reasoning_on_and_keeps_sampling(lmstudio):  # noqa: F811
    default = _propose(lmstudio, "v2")
    on = _propose(lmstudio, "v2", "on")
    assert default["chat_template_kwargs"] == {"enable_thinking": True}
    assert on["chat_template_kwargs"] == {"enable_thinking": False}
    assert _system(on) == _system(default) + "\n" + llm.REASONING_OFF_MARKER
    for key in ("temperature", "top_p", "top_k", "presence_penalty", "max_tokens"):
        assert on.get(key) == default.get(key), key


def test_marker_kwargs_mapping():
    assert classify.marker_kwargs(None) == {}
    assert classify.marker_kwargs("on") == {"thinking": False, "reasoning_marker": True}
    assert classify.marker_kwargs("off") == {"reasoning_marker": False}
    with pytest.raises(ValueError):
        classify.marker_kwargs("yes")


def test_request_settings_shape_is_unchanged_without_a_marker():
    assert csc.request_settings() == {"prompt_variant": "v1", "sampling": "legacy",
                                      "thinking": "default"}  # fmt: skip
    assert csc.request_settings(None, "v1", "on") == {
        "prompt_variant": "v1",
        "sampling": "legacy",
        "thinking": "off",
        "reasoning_marker": "on",
    }
    assert csc.request_settings(None, "v2", "off")["thinking"] == "on"


# ── classify: versions / compare ────────────────────────────────────────


def test_classification_versions_record_the_marker_only_when_set():
    base = csc.versions(sampling="legacy")
    on = csc.versions(sampling="legacy", reasoning_marker="on")
    assert "reasoning_marker" not in base and on["reasoning_marker"] == "on"
    out = csc.compare({"versions": base, "totals": {}}, on, {})
    assert out["baseline_comparable"] is False and out["delta"] is None
    assert out["definition_changed"]["reasoning_marker"] == [None, "on"]
    assert csc.compare({"versions": on, "totals": {}}, on, {})["baseline_comparable"] is True
    assert csc.compare({"versions": base, "totals": {}}, base, {})["baseline_comparable"] is True


# ── classify: the tool ──────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["yes", "ON", True, 1, ""])
async def test_classify_scorecard_refuses_a_bad_marker_before_anything(
    seeded_926,  # noqa: F811
    classify_env,  # noqa: F811
    bad,
):
    out = await _classify(seeded_926, reasoning_marker=bad)
    assert (out["error"], out["param"]) == ("invalid_value", "reasoning_marker")
    assert tool._reocr_jobs == {} and await _rows(seeded_926) == []
    assert classify_env.bodies == []


async def test_classify_scorecard_threads_echoes_and_versions_the_marker(
    seeded_926,  # noqa: F811
    classify_env,  # noqa: F811
):
    db = seeded_926
    await _classify(db, label="base")
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    assert t926.SEEN_KWARGS and all(kw == {} for kw in t926.SEEN_KWARGS)
    base = json.loads(await tool.curated_reocr_status(t926._ctx(db)))["report"]
    assert base["settings"]["reasoning_marker"] == "off"  # effective: nothing sent
    assert "reasoning_marker" not in base["settings"]["overrides"]
    assert "reasoning_marker" not in base["versions"]
    t926.SEEN_KWARGS.clear()
    started = await _classify(db, label="no-reasoning", reasoning_marker="on")
    assert started["kind"] == "classify_scorecard", started
    await asyncio.wait_for(tool._reocr_jobs[PATIENT_A_UUID]["task"], 10)
    assert t926.SEEN_KWARGS and all(
        kw == {"thinking": False, "reasoning_marker": True} for kw in t926.SEEN_KWARGS
    )
    report = json.loads(await tool.curated_reocr_status(t926._ctx(db)))["report"]
    assert report["settings"]["reasoning_marker"] == "on"
    assert report["settings"]["thinking"] == "off"
    assert report["settings"]["overrides"] == {"reasoning_marker": "on"}
    assert report["versions"]["reasoning_marker"] == "on"
    assert report["baseline_comparable"] is False and report["delta"] is None
    assert report["definition_changed"]["reasoning_marker"] == [None, "on"]
    assert report["per_document_delta"]["across_definitions"] is True
    stored = json.loads((await _rows(db))[-1]["report_json"])
    assert stored["versions"]["reasoning_marker"] == "on"
    assert config.LLM_REASONING_MARKER is False  # nothing global changed


# ── extraction ──────────────────────────────────────────────────────────


def test_extraction_versions_record_the_marker_only_when_set():
    kw = dict(extractor="ext-v", verifier="ver-v", clinical_extractor="cx-v",
              clinical_verifier="cv-v")  # fmt: skip
    base = sc.versions(**kw)
    assert set(base) == set(sc.VERSION_FIELDS)
    off = sc.versions(**kw, reasoning_marker="off")
    out = sc.compare({"versions": base, "totals": {}}, off, {})
    assert out["baseline_comparable"] is False
    assert out["definition_changed"] == {"reasoning_marker": [None, "off"]}
    assert sc.versions_of({"versions": off}) == off
    assert sc.compare({"versions": off, "totals": {}}, off, {})["baseline_comparable"] is True


def test_extraction_call_settings_send_the_marker_only_as_set():
    calls = []

    def fake(system, user, info=None, **kw):
        calls.append(kw)
        return "{}"

    for marker in (None, "on", "off"):
        res = llm_extract_call.PageResult(page_number=1)
        llm_extract_call.call_and_parse(
            res, system="S", user="U", response_format=None, parse_content=json.loads,
            parse_reasoning=json.loads, cfg=llm_extract_call.settings(reasoning_marker=marker),
            chat=fake,
        )  # fmt: skip
    default, on, off = calls
    assert default["reasoning_marker"] is config.LLM_EXTRACT_REASONING_MARKER
    assert on["reasoning_marker"] is True and off["reasoning_marker"] is False


async def test_extraction_scorecard_echoes_and_versions_the_marker(monkeypatch, seeded_ex):  # noqa: F811
    seen = []

    def chat(system, user, info=None, **kw):
        seen.append(kw.get("reasoning_marker"))
        return tex.chat(system, user, info=info, **kw)

    monkeypatch.setattr(llm, "chat", chat)
    base = (await tex._run(seeded_ex, label="base"))["report"]
    assert "reasoning_marker" not in base["versions"]
    assert base["settings"]["reasoning_marker"] in ("on", "off")  # effective, never None
    assert base["settings"]["overrides"]["reasoning_marker"] is None
    seen.clear()
    report = (await tex._run(seeded_ex, label="off", reasoning_marker="off"))["report"]
    assert seen and set(seen) == {False}
    assert report["settings"]["reasoning_marker"] == "off"
    assert report["settings"]["overrides"]["reasoning_marker"] == "off"
    assert report["versions"]["reasoning_marker"] == "off"
    assert report["baseline_comparable"] is False and report["delta"] is None
    assert report["definition_changed"] == {"reasoning_marker": [None, "off"]}


async def test_extraction_scorecard_refuses_a_bad_marker_before_anything(seeded_ex):  # noqa: F811
    with pytest.raises(ValueError):
        await tool.curated_extraction_scorecard(tex._ctx(seeded_ex), [tex.DOC_A],
                                                reasoning_marker="maybe")  # fmt: skip
    assert tool._reocr_jobs == {} and await _rows(seeded_ex) == []


# ── locks: never on a write path ────────────────────────────────────────


def _fn(mod: str, name: str):
    tree = ast.parse((SRC / mod).read_text())
    funcs = (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))
    return next(n for n in funcs if n.name == name)


def _params(fn) -> set[str]:
    return {a.arg for a in [*fn.args.args, *fn.args.kwonlyargs]}


def test_write_paths_refuse_the_marker():
    with pytest.raises(ValueError, match="only on a dry run"):
        llm_extract_call.refuse_overrides_on_write(write=True, reasoning_marker="off")
    llm_extract_call.refuse_overrides_on_write(write=False, reasoning_marker="off")
    # every extraction write tool passes its marker through the refusal
    for name in ("_start_clinical", "_clinical_job", "curated_lab_extract", "_lab_job"):
        calls = [n for n in ast.walk(_fn("tools/curated.py", name)) if isinstance(n, ast.Call)
                 and getattr(n.func, "attr", None) == "refuse_overrides_on_write"]  # fmt: skip
        assert calls and all("reasoning_marker" in {k.arg for k in c.keywords} for c in calls)


def test_only_the_classification_scorecard_passes_a_marker_to_propose():
    """The curated run (runner) and every other caller of ``classify.propose``
    never pass ``reasoning_marker``; only ``classify_scorecard.run_once``."""
    assert "reasoning_marker" in _params(_fn("tools/curated.py", "curated_classify_scorecard"))
    assert "reasoning_marker" in _params(_fn("tools/curated.py", "curated_extraction_scorecard"))
    assert "reasoning_marker" not in _params(_fn("tools/curated.py", "curated_folder_run"))
    found = 0
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name != "propose":
                continue
            kws = {k.arg for k in node.keywords}
            spread = any(k.arg is None for k in node.keywords)
            if path.name == "classify_scorecard.py":
                found += 1
                continue
            assert "reasoning_marker" not in kws and not spread, (path.name, node.lineno)
    assert found == 1
