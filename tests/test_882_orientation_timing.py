"""Orientation question timing (#882): seconds and tokens per page at ingest,
the same totals in the re-OCR report and in the dry re-OCR compare, p50 / p95
over a run. Counts only, never the answer text; request bodies unchanged.

Synthetic only: pages are rendered here from invented lines (2027 dates), the
"vision model" is a stub that reports token counts, no network.
"""

from __future__ import annotations

import json

import pymupdf
import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, orientation, reocr

UPRIGHT_TEXT = "Laboratorny nalez\nOdber: 14.03.2027 07:40\nLeukocyty 6,37 G/l 4,0 - 11"
SECRET_WORD = "zz-answer-text-zz"  # planted in the raw answer channels
ANSWER = json.dumps({"orientation": "upright", "confident": True})
ORIENT_TOKENS = {"prompt_tokens": 410, "completion_tokens": 12, "reasoning_tokens": 0}


@pytest.fixture(autouse=True)
def _prefilter(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")


class Fake:
    """Stub model: the orientation question fills ``info`` with token counts."""

    def __init__(self):
        self.requests: list[tuple] = []

    def __call__(self, system, content, **kw):
        self.requests.append((system, content, {k: v for k, v in kw.items() if k != "info"}))
        if system == orientation.ORIENTATION_PROMPT:
            if isinstance(kw.get("info"), dict):
                kw["info"].update(
                    ORIENT_TOKENS,
                    finish_reason="stop",
                    content=SECRET_WORD,
                    reasoning_content=SECRET_WORD,
                )
            return ANSWER
        return UPRIGHT_TEXT


def _png(width: int, height: int) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=height)
    page.insert_text((20, 30), "Odber: 14.03.2027", fontsize=11)
    png = page.get_pixmap(dpi=72).tobytes("png")
    doc.close()
    return png


def test_ingest_records_seconds_and_tokens_per_page(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(llm, "chat", fake)
    portrait, landscape = _png(220, 300), _png(300, 220)
    ex = extract._vision_extraction([portrait, landscape, landscape], 3)
    o = ex.orientation
    assert o["model_calls"] == 2 and o["prefilter_decisions"] == 1
    assert [c["page"] for c in o["calls"]] == [2, 3]
    for c in o["calls"]:
        assert c["prompt_tokens"] == 410 and c["completion_tokens"] == 12
        assert isinstance(c["seconds"], int | float) and c["valid"] and c["confident"]
        assert set(c) <= {"page", "seconds", *orientation.USAGE_TOKENS,
                          "valid", "confident", "recheck", "error"}  # fmt: skip
    t = o["timing"]
    assert t["calls_timed"] == 2 and t["prompt_tokens"] == 820 and t["completion_tokens"] == 24
    assert t["seconds_p50"] is not None and t["seconds_p95"] is not None
    assert SECRET_WORD not in json.dumps(o) and "upright" not in json.dumps(o)


def test_ingest_request_bodies_are_unchanged(monkeypatch):
    """The usage record only reads ``info``; the question sent is the same
    as one asked without a record."""
    page = _png(300, 220)
    fake = Fake()
    monkeypatch.setattr(llm, "chat", fake)
    extract._vision_extraction([page], 1)
    with_record = [r for r in fake.requests if r[0] == orientation.ORIENTATION_PROMPT]
    plain = Fake()
    monkeypatch.setattr(llm, "chat", plain)
    orientation.ask_rotation(page)
    assert with_record == plain.requests


def test_safety_net_question_is_marked_recheck(monkeypatch):
    fake = Fake()

    def garbled_then(system, content, **kw):
        if system == orientation.ORIENTATION_PROMPT:
            return fake(system, content, **kw)
        return "ʎʇʎɔ [?]"  # a doubtful first reading on a portrait page

    monkeypatch.setattr(llm, "chat", garbled_then)
    ex = extract._vision_extraction([_png(220, 300)], 1)
    assert ex.orientation["calls"][0]["recheck"] is True
    assert ex.orientation["timing"]["calls_timed"] == 1


def test_failed_question_records_error_class(monkeypatch):
    def chat(system, content, **kw):
        if system == orientation.ORIENTATION_PROMPT:
            raise llm.LocalLLMTransportError("down")
        return UPRIGHT_TEXT

    monkeypatch.setattr(llm, "chat", chat)
    ex = extract._vision_extraction([_png(300, 220)], 1)
    errs = [c for c in ex.orientation["calls"] if "error" in c]
    assert errs and errs[0]["error"] == "LocalLLMTransportError" and not errs[0]["valid"]


def test_run_report_sums_timing_and_skips_cache_hits():
    from oncofiles.curated.runner import RunReport

    def tally(seconds: list[float]):
        usage = [{"page": i + 1, "seconds": s, "prompt_tokens": 100, "completion_tokens": 5,
                  "reasoning_tokens": 0} for i, s in enumerate(seconds)]  # fmt: skip
        return orientation.tally(["model"] * len(seconds), len(seconds), usage)

    report = RunReport(run_id="t", dry_run=True)
    for part in (tally([1.0, 2.0]), tally([3.0, 10.0])):
        report.count_orientation(type("E", (), {"orientation": part})())
    cached = {**tally([50.0]), "model_calls": 0}  # a cache hit asked nothing
    report.count_orientation(type("E", (), {"orientation": cached})())
    t = report.to_dict()["orientation"]["timing"]
    assert t["calls_timed"] == 4 and t["seconds"] == 16.0 and t["prompt_tokens"] == 400
    assert t["seconds_p50"] == 2.0 and t["seconds_p95"] == 10.0
    assert "calls" not in report.orientation  # per-page lists stay per document


def test_tally_without_usage_has_no_timing():
    t = orientation.tally(["prefilter"], 0)
    assert "timing" not in t and "calls" not in t
    assert orientation.percentile([], 0.5) is None
    assert orientation.percentile([4.0, 1.0, 2.0, 3.0], 0.5) == 2.0


def test_reocr_report_carries_timing_totals(monkeypatch):
    up = _png(300, 220)
    monkeypatch.setattr(extract, "_pixmap_png", lambda page, dpi=None: up)
    monkeypatch.setattr(llm, "chat", Fake())
    pdf = pymupdf.open()
    for _ in range(2):
        pdf.new_page(width=300, height=220).insert_text((20, 30), "x")
    diag: dict = {}
    reocr._vision_passes(pdf.tobytes(), "pdf", [72], client=object(), diag=diag)
    o = diag["orientation"]
    assert o["model_calls"] == 2 and "calls" not in o  # llm_passes holds the per-page records
    assert o["timing"]["calls_timed"] == 2 and o["timing"]["prompt_tokens"] == 820
    assert SECRET_WORD not in json.dumps(o) and "upright" not in json.dumps(o)
    rep = reocr.ReocrReport(dry_run=True)
    for _ in range(2):
        doc = reocr.DocResult(1, "x.pdf", [])
        doc.orientation = o
        rep.documents.append(doc)
    total = rep.to_dict()["orientation"]["timing"]
    assert total["calls_timed"] == 4 and total["prompt_tokens"] == 1640
    assert total["seconds_p50"] is not None and total["seconds_p95"] is not None
