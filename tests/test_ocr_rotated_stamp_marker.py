"""A turned stamp is not a review (maintainer 2026-12-02), behind a switch.

The OCR prompt told the model to write ``[rotated region]`` for "a stamp
printed upside down in a corner", and every rotated region sends a document
to review, so nearly every stamped report waited for a person. With
``LOCAL_LLM_OCR_STAMP_MARKER=true`` the prompt gets one more rule: a stamp,
signature, logo or code at an angle is ``[rotated stamp]`` (recorded, never a
review); sideways TEXT stays ``[rotated region]`` (review). Off by default:
the OCR request is byte-identical. The dry re-OCR compare takes
``ocr_prompt="stamp"`` to bench it first.

Synthetic only: pages rendered here from invented lines, stub model.
"""

from __future__ import annotations

import pymupdf
import pytest

from oncofiles import config
from oncofiles.curated import extract, llm, ocr_markers, reocr

FIRST_PAGE = 1
TEXT = "Ambulantna sprava\nPacientka bez tazkosti, pokracuje v liecbe podla planu."


@pytest.fixture(autouse=True)
def _prefilter(monkeypatch):
    monkeypatch.setattr(config, "OCR_ORIENTATION", "prefilter")


def _portrait_png() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=420)
    page.insert_text((20, 40), "Vzorova strana", fontsize=11)
    png = page.get_pixmap(dpi=72).tobytes("png")
    doc.close()
    return png


class Fake:
    def __init__(self, answer: str):
        self.answer = answer
        self.systems: list[str] = []

    def __call__(self, system, content, **kw):
        self.systems.append(system)
        return self.answer


def test_default_prompt_and_version_are_unchanged(monkeypatch):
    monkeypatch.setattr(config, "OCR_STAMP_MARKER", False)
    assert extract.ocr_system_prompt() is extract.OCR_SYSTEM_PROMPT
    assert extract.ocr_version() == extract.OCR_VERSION
    assert reocr.reocr_system_prompt() == reocr.REOCR_SYSTEM_PROMPT
    assert "[rotated stamp]" not in extract.OCR_SYSTEM_PROMPT


def test_stamp_variant_only_adds_the_rule_and_the_examples():
    stamp = extract.OCR_SYSTEM_PROMPT_STAMP
    assert "[rotated stamp]" in stamp and "[rotated region]" in stamp
    assert len(stamp) > len(extract.OCR_SYSTEM_PROMPT)
    head = extract.OCR_SYSTEM_PROMPT.split("Text turned sideways")[0]
    assert stamp.startswith(head)  # everything before the rule is the same request
    assert reocr.reocr_system_prompt(True) == stamp + reocr.REOCR_TAIL


def test_turned_stamp_is_recorded_not_reviewed(monkeypatch):
    monkeypatch.setattr(config, "OCR_STAMP_MARKER", True)
    fake = Fake(TEXT + "\n" + ocr_markers.ROTATED_STAMP)
    monkeypatch.setattr(llm, "chat", fake)
    ex = extract._vision_extraction([_portrait_png()], 1)
    assert fake.systems == [extract.OCR_SYSTEM_PROMPT_STAMP]
    assert ex.rotated_stamp_pages == [1] and ex.rotated_region_pages == []
    assert ex.review_notes() == []
    front = ex.front_matter()
    assert front["rotated_stamp"] is True and front["rotated_region"] is False
    assert ex.ocr_version == extract.OCR_VERSION + "+stamp"


def test_sideways_text_still_goes_to_review(monkeypatch):
    monkeypatch.setattr(config, "OCR_STAMP_MARKER", True)
    monkeypatch.setattr(llm, "chat", Fake(TEXT + "\n" + ocr_markers.ROTATED_REGION))
    ex = extract._vision_extraction([_portrait_png()], 1)
    assert any(n.startswith("rotated region on page") for n in ex.review_notes())


def test_switch_off_keeps_every_sidecar_key_as_before(monkeypatch):
    monkeypatch.setattr(config, "OCR_STAMP_MARKER", False)
    fake = Fake(TEXT)
    monkeypatch.setattr(llm, "chat", fake)
    ex = extract._vision_extraction([_portrait_png()], 1)
    assert fake.systems == [extract.OCR_SYSTEM_PROMPT]
    assert "rotated_stamp" not in ex.front_matter()


def test_markers_never_match_each_other():
    assert ocr_markers.has_rotated_stamp("[rotated stamp]")
    assert not ocr_markers.has_rotated_region("[rotated stamp]")
    assert not ocr_markers.has_rotated_stamp("[rotated region]")


def test_reocr_accepts_the_stamp_bench_and_never_reviews_a_stamp():
    assert reocr.ocr_prompt_error("stamp") is None
    assert reocr.ocr_prompt_error("other") is not None
    stamped = reocr.Reread(["x"], "vision2", "m", rotated_stamp_pages=[FIRST_PAGE])
    assert reocr.vision_review_codes(stamped) == []
    sideways = reocr.Reread(["x"], "vision2", "m", rotated_region_pages=[FIRST_PAGE])
    assert reocr.vision_review_codes(sideways) == ["rotated_region"]


def test_rewrite_sidecar_writes_and_clears_the_stamp_key():
    from datetime import UTC, datetime

    old = '---\nfilename: "vzor.pdf"\nrotated_stamp: true\n---\n\n<!-- page 1 -->\nstary text\n'
    now = datetime(2031, 5, 4, tzinfo=UTC)
    with_stamp = reocr.Reread(["novy text"], "vision2", "m", rotated_stamp_pages=[1])
    without = reocr.Reread(["novy text"], "vision2", "m")
    assert "rotated_stamp: true" in reocr.rewrite_sidecar(
        old, with_stamp, previous_engine="", now=now
    )
    assert "rotated_stamp" not in reocr.rewrite_sidecar(old, without, previous_engine="", now=now)


def test_switch_is_runtime_env_with_the_local_llm_prefix():
    import inspect

    src = inspect.getsource(config)
    assert 'os.environ.get("LOCAL_LLM_OCR_STAMP_MARKER", "").strip().lower() == "true"' in src
