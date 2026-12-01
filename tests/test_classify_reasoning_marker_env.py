"""``CURATED_CLASSIFY_REASONING_MARKER``: a classify-only runtime env for the
#770 reasoning marker of the curated classification call.

Empty (default) leaves the ``llm.chat`` keywords and the proposal cache key
exactly as before; "on" = thinking off + the marker (classification without
reasoning), "off" = marker explicitly off; an unknown value counts as empty
with one warning; a per-job scorecard override beats the env. No other
local-model caller reads the env (``LLM_REASONING_MARKER`` stays global).

The model is faked (``llm.chat`` replaced). Synthetic data only.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from oncofiles import config
from oncofiles.curated import classify
from oncofiles.curated import classify_scorecard as csc
from tests import test_926_classify_scorecard as t926

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
TEXT = "Synthetic report printed 14.02.2031."


@pytest.fixture
def chat_calls(monkeypatch):
    calls: list[dict] = []

    def fake_chat(system, user, **kwargs):
        calls.append(kwargs)
        return '{"doc_type": "Report", "confidence": 0.9}'

    monkeypatch.setattr(classify.llm, "chat", fake_chat)
    monkeypatch.setattr(classify, "_warned_markers", set())
    return calls


def _env(monkeypatch, value: str) -> None:
    monkeypatch.setattr(config, "CURATED_CLASSIFY_REASONING_MARKER", value)


def _kwargs(calls, variant="v1", marker=None) -> dict:
    kw = {"reasoning_marker": marker} if marker is not None else {}
    classify.propose(t926.CONTRACT, TEXT, variant=variant, **kw)
    out = calls.pop()
    out.pop("info", None)
    return out


@pytest.mark.parametrize("variant", ["v1", "v2"])
def test_empty_env_leaves_chat_kwargs_and_cache_key_unchanged(monkeypatch, chat_calls, variant):
    _env(monkeypatch, "")
    assert classify.reasoning_marker_mode() is None
    kw = _kwargs(chat_calls, variant)
    assert "reasoning_marker" not in kw
    if variant == "v1":
        assert kw == {"caller": "classify"}
    else:
        assert kw["thinking"] is True
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", variant)
    expected = (
        classify.PROMPT_VERSION
        if variant == "v1"
        else f"{classify.PROMPT_VERSION_V2}:{classify.sampling_mode()}"
    )
    assert classify.cache_version() == expected


def test_env_on_sends_thinking_off_with_marker_and_suffixes_the_cache_key(monkeypatch, chat_calls):
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", "v1")
    _env(monkeypatch, "on")
    kw = _kwargs(chat_calls)
    assert kw["thinking"] is False
    assert kw["reasoning_marker"] is True
    assert classify.cache_version() == f"{classify.PROMPT_VERSION}:marker-on"


def test_env_off_sends_marker_false_and_its_own_cache_key(monkeypatch, chat_calls):
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", "v1")
    _env(monkeypatch, "off")
    kw = _kwargs(chat_calls)
    assert kw["reasoning_marker"] is False
    assert "thinking" not in kw
    assert classify.cache_version() == f"{classify.PROMPT_VERSION}:marker-off"


def test_unknown_value_is_empty_with_one_warning(monkeypatch, chat_calls, caplog):
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", "v1")
    _env(monkeypatch, "sometimes")
    with caplog.at_level(logging.WARNING, logger=classify.logger.name):
        assert _kwargs(chat_calls) == {"caller": "classify"}
        assert _kwargs(chat_calls) == {"caller": "classify"}
        assert classify.cache_version() == classify.PROMPT_VERSION
    warnings = [r for r in caplog.records if "CURATED_CLASSIFY_REASONING_MARKER" in r.message]
    assert len(warnings) == 1


def test_per_job_override_beats_the_env(monkeypatch, chat_calls):
    _env(monkeypatch, "on")
    kw = _kwargs(chat_calls, marker="off")
    assert kw["reasoning_marker"] is False
    assert "thinking" not in kw
    _env(monkeypatch, "off")
    kw = _kwargs(chat_calls, marker="on")
    assert kw["thinking"] is False and kw["reasoning_marker"] is True


def test_scorecard_settings_and_versions_show_the_effective_marker(monkeypatch):
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", "v1")
    _env(monkeypatch, "")
    plain = csc.request_settings()
    assert "reasoning_marker" not in plain
    assert "reasoning_marker" not in csc.versions(sampling="legacy")
    _env(monkeypatch, "on")
    on = csc.request_settings()
    assert on["reasoning_marker"] == "on" and on["thinking"] == "off"
    assert csc.versions(sampling="legacy")["reasoning_marker"] == "on"
    # the per-job override still wins
    assert csc.request_settings(reasoning_marker="off")["reasoning_marker"] == "off"
    assert csc.versions(sampling="legacy", reasoning_marker="off")["reasoning_marker"] == "off"


def test_scorecard_baseline_without_the_env_is_another_definition(monkeypatch):
    monkeypatch.setattr(config, "CURATED_CLASSIFY_PROMPT", "v1")
    _env(monkeypatch, "")
    before = csc.versions(sampling="legacy")
    _env(monkeypatch, "on")
    after = csc.versions(sampling="legacy")
    changed = {k for k in csc.DEFINITION_FIELDS if before.get(k) != after.get(k)}
    assert changed == {"reasoning_marker"}


def test_only_classify_reads_the_env():
    """The env is read from os.environ only in config.py and its config value
    only in classify.py (docstrings elsewhere may name it)."""
    env_readers, value_readers = [], []
    for p in SRC.rglob("*.py"):
        src = p.read_text(encoding="utf-8")
        rel = str(p.relative_to(SRC))
        if '"CURATED_CLASSIFY_REASONING_MARKER"' in src:
            env_readers.append(rel)
        if "config.CURATED_CLASSIFY_REASONING_MARKER" in src or (
            "import CURATED_CLASSIFY_REASONING_MARKER" in src
        ):
            value_readers.append(rel)
    assert env_readers == ["config.py"]
    assert value_readers == ["curated/classify.py"]
