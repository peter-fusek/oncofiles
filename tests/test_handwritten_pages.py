"""Handwriting is recorded per page, not for the whole document (2026-12-02).

Production: a printed four-page CT report got ``handwritten: true`` because one
page answer began with ``[handwritten]`` (most likely the signature), so every
fact extracted from it would have been ``unverified`` (reason ``handwritten``).
Now ingest also writes ``handwritten_pages`` (only when some page is), the
indexer keeps it, and the source reason covers those pages only: rule lab
facts, the LLM lab and clinical extractors and the cross-check pages. A
sidecar without the list (older, or Cowork-era) keeps the whole-document rule.
Synthetic only: stub model, invented text.
"""

from __future__ import annotations

import inspect

import pymupdf
import pytest

from oncofiles import config
from oncofiles.curated import (
    extract,
    indexer,
    llm,
    llm_extract,
    llm_extract_clinical,
    orientation,
    verifier,
)
from oncofiles.tools import curated as tool

FIRST = 1  # page numbers
SECOND = FIRST + 1
THIRD = SECOND + 1
LOCAL, COWORK = "qwen-local", "cowork"


def _meta(hand: bool, engine: str, pages=None) -> dict:
    out = {"handwritten": hand, "ocr_engine": engine}
    if pages is not None:
        out["handwritten_pages"] = pages
    return out


PRINTED = "Ambulantna sprava\nPacientka bez tazkosti, pokracuje v liecbe podla planu."
SIGNED = "[handwritten]\nPodpis lekara a peciatka oddelenia, poznamka pre pacientku v ambulancii."


@pytest.fixture(autouse=True)
def _prefilter(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")


def _png() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=420)
    page.insert_text((20, 40), "Vzorova strana", fontsize=11)
    png = page.get_pixmap(dpi=72).tobytes("png")
    doc.close()
    return png


class Fake:
    def __init__(self, answers):
        self.answers = list(answers)

    def __call__(self, system, content, **kw):
        if system == orientation.ORIENTATION_PROMPT:
            return '{"orientation": "upright", "confident": true}'
        return self.answers.pop(0)


def test_ingest_records_the_handwritten_pages(monkeypatch):
    monkeypatch.setattr(llm, "chat", Fake([PRINTED, SIGNED]))
    ex = extract._vision_extraction([_png(), _png()], 2)
    assert ex.handwritten is True  # the document flag is unchanged
    assert ex.handwritten_pages == [2]
    assert ex.front_matter()["handwritten_pages"] == [2]
    assert "[handwritten]" not in ex.text


def test_no_handwriting_writes_no_new_key(monkeypatch):
    monkeypatch.setattr(llm, "chat", Fake([PRINTED]))
    ex = extract._vision_extraction([_png()], 1)
    assert ex.handwritten is False and "handwritten_pages" not in ex.front_matter()


def test_indexer_keeps_the_list():
    assert "INDEX_VERSION" in dir(indexer) and indexer.INDEX_VERSION >= 29
    assert '"handwritten_pages"' in inspect.getsource(indexer)


@pytest.mark.parametrize(
    ("meta", "pages"),
    [
        (_meta(True, LOCAL, [THIRD, FIRST, THIRD]), [FIRST, THIRD]),
        (_meta(True, LOCAL), None),  # older sidecar: every page
        (_meta(True, COWORK, [SECOND]), None),
        (_meta(True, LOCAL, [str(SECOND)]), None),
        (_meta(True, LOCAL, [FIRST - 1]), None),
        (_meta(False, LOCAL, [SECOND]), None),
    ],
)
def test_source_reason_pages(meta, pages):
    assert tool._source_reason_pages(meta) == pages


def test_reason_for_page():
    assert verifier.reason_for_page("handwritten", None, 5) == "handwritten"
    assert verifier.reason_for_page("handwritten", [2], 2) == "handwritten"
    assert verifier.reason_for_page("handwritten", [2], 1) is None
    assert verifier.reason_for_page(None, [2], 2) is None
    assert verifier.reason_for_page("handwritten", [2], "x") == "handwritten"  # fail closed


def test_transcription_pages_follow_the_list():
    every = [FIRST, SECOND, THIRD]
    assert verifier.transcription_pages([], "handwritten", every) == set(every)
    assert verifier.transcription_pages([], "handwritten", every, [THIRD]) == {THIRD}
    assert verifier.transcription_pages([], None, every, [THIRD]) == set()


def test_rule_facts_on_a_handwritten_page_are_unverified():
    facts = [
        {"page_number": 1, "verification": "machine"},
        {"page_number": 2, "verification": "machine", "metadata": {"unverified_reasons": []}},
    ]
    tool._mark_handwritten_pages(facts, {2})
    assert facts[0]["verification"] == "machine" and "metadata" not in facts[0]
    assert facts[1]["verification"] == "unverified"
    assert facts[1]["metadata"]["unverified_reasons"] == ["handwritten"]


def test_both_llm_extractors_apply_the_reason_per_page():
    for mod in (llm_extract, llm_extract_clinical):
        src = inspect.getsource(mod.extract_document)
        assert "source_reason_pages" in inspect.signature(mod.extract_document).parameters
        assert "reason_for_page(source_reason, source_reason_pages, number)" in src


def test_reocr_rewrite_drops_a_stale_page_list():
    from datetime import UTC, datetime

    from oncofiles.curated import reocr

    old = "---\nhandwritten: true\nhandwritten_pages: [2]\n---\n\n<!-- page 1 -->\nstary text\n"
    rr = reocr.Reread(["novy text"], "vision2", "m", handwritten=True)
    new = reocr.rewrite_sidecar(old, rr, previous_engine="", now=datetime(2031, 1, 2, tzinfo=UTC))
    assert "handwritten_pages" not in new and "handwritten: true" in new
