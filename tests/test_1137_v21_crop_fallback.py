"""A cropped imaging request falls back to the whole page (#1137, llm-clinical-v21).

The v20 gate failed: one crop answered no JSON and left its whole document
unassessed, another found nothing where the whole page gave several items.
v21 asks such a request ONCE more with the whole page (the v19 request).

Synthetic data only: invented pages, dates in 2031 (shared with
``tests/test_1137_imaging_blocks.py``).
"""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest

from oncofiles.curated import llm
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import llm_extract_clinical as lx
from tests.test_1137_imaging_blocks import CT_HEADER, CT_LINES, IMAGING_ANSWER, VISIT, _extract

CROP_PREFIX = "Page 1, imaging lines only:"


@pytest.fixture(autouse=True)
def _crop_on(monkeypatch):
    monkeypatch.setattr(lx, "IMAGING_CROP_DEFAULT", True)


class CropModel:
    """Answers a cropped imaging request with ``crop_answer``, the whole page with findings."""

    def __init__(self, crop_answer):
        self.crop_answer = crop_answer
        self.calls: list[tuple[str, str]] = []

    def __call__(self, system, user, info=None, **kw):
        profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
        self.calls.append((profile, user))
        if info is not None:
            info.update(finish_reason="stop", completion_tokens=50, reasoning_tokens=0,
                        prompt_tokens=llm.estimate_prompt_tokens(system, user))  # fmt: skip
        if profile == lx.IMAGING and user.startswith(CROP_PREFIX):
            return self.crop_answer
        answer = IMAGING_ANSWER if profile == lx.IMAGING else {}
        return json.dumps({k: answer.get(k, []) for k in lx.PROFILE_KINDS[profile]},
                          ensure_ascii=False)  # fmt: skip

    def users(self, profile):
        return [u for p, u in self.calls if p == profile]


EMPTY = json.dumps({k: [] for k in lx.PROFILE_KINDS[lx.IMAGING]})


async def test_a_crop_without_json_is_asked_again_with_the_whole_page(db):
    model = CropModel("this is not json")
    out = await _extract(db, [VISIT], chat=model)
    crop, *whole = model.users(lx.IMAGING)
    # the repeat is the v19 request: the whole page (here in its density parts)
    assert crop.startswith(CROP_PREFIX)
    assert whole and not any(u.startswith(CROP_PREFIX) for u in whole)
    assert whole[0].startswith("Page 1") and any("Terapia:" in u for u in whole)
    assert out["pages_not_assessed"] == []  # the document is no longer lost
    assert sum(i["kind"] == "findings" for i in out["items"]) == 2
    diag = out["page_diagnostics"]["1:imaging"]
    assert diag["fallback_reason"] == "crop_not_assessed" and "crop_seconds" in diag
    assert out["imaging"]["request_modes"] == {"blocks": 1, "refetch:crop_not_assessed": 1}


async def test_an_empty_crop_is_asked_again_with_the_whole_page(db):
    model = CropModel(EMPTY)
    out = await _extract(db, [VISIT], chat=model)
    crop, *whole = model.users(lx.IMAGING)
    assert crop.startswith(CROP_PREFIX) and whole
    assert not any(u.startswith(CROP_PREFIX) for u in whole)
    assert sum(i["kind"] == "findings" for i in out["items"]) == 2
    assert out["page_diagnostics"]["1:imaging"]["fallback_reason"] == "crop_empty"


async def test_a_crop_with_items_is_not_repeated(db):
    model = CropModel(json.dumps(IMAGING_ANSWER, ensure_ascii=False))
    out = await _extract(db, [VISIT], chat=model)
    (crop,) = model.users(lx.IMAGING)
    assert crop.startswith(CROP_PREFIX)
    assert out["page_diagnostics"]["1:imaging"]["fallback_reason"] is None
    assert out["imaging"]["request_modes"] == {"blocks": 1}


async def test_a_failed_whole_page_repeat_leaves_the_page_not_assessed(db):
    class AlwaysBroken(CropModel):
        def __call__(self, system, user, info=None, **kw):
            answer = super().__call__(system, user, info=info, **kw)
            profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
            return "still not json" if profile == lx.IMAGING else answer

    model = AlwaysBroken("x")
    out = await _extract(db, [VISIT], chat=model)
    crop, *rest = model.users(lx.IMAGING)
    # exactly one repeat (its first failed part stops it), never a second crop
    assert crop.startswith(CROP_PREFIX) and len(rest) == 1
    assert not rest[0].startswith(CROP_PREFIX)
    assert out["pages_not_assessed"] == [1]


def test_the_reason_rule():
    page = "\n".join([CT_HEADER, *CT_LINES])
    blocks = lx.ImagingCrop("blocks", "x", ("h",), 1, 10, 100)
    big = lx.ImagingCrop("blocks", "x", ("h",), 1, 90, 100)
    whole = lx.imaging_crop(page)
    ok = SimpleNamespace(assessed=True, candidates=[{"kind": "findings"}])
    empty = SimpleNamespace(assessed=True, candidates=[])
    broken = SimpleNamespace(assessed=False, candidates=[])
    assert lx.crop_fallback_reason(None, broken) is None
    assert lx.crop_fallback_reason(whole, broken) is None  # whole page: nothing to fall back to
    assert lx.crop_fallback_reason(blocks, broken) == "crop_not_assessed"
    assert lx.crop_fallback_reason(blocks, empty) == "crop_empty"
    assert lx.crop_fallback_reason(big, empty) is None  # sent ≥ 80 % of the page
    assert lx.crop_fallback_reason(blocks, ok) is None
    assert set(lx.CROP_REFETCH_REASONS) == {"crop_not_assessed", "crop_empty"}


# ── the switch (#1198): v19 stays the deployed request until the gate passes ──


async def test_off_by_default_the_request_is_v19_and_never_cropped(db, monkeypatch):
    monkeypatch.setattr(lx, "IMAGING_CROP_DEFAULT", False)
    model = CropModel("unused")
    out = await _extract(db, [VISIT], chat=model)
    assert not any(u.startswith(CROP_PREFIX) for u in model.users(lx.IMAGING))
    assert out["imaging"]["request_modes"] == {}
    assert all("imaging_request_mode" not in d for d in out["page_diagnostics"].values())


async def test_a_job_setting_turns_the_crop_on_or_off(db, monkeypatch):
    from oncofiles.cloud_guard import local_only
    from oncofiles.curated.facts_rules import Vocabulary

    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    for default, setting, cropped in ((False, True, True), (True, False, False)):
        monkeypatch.setattr(lx, "IMAGING_CROP_DEFAULT", default)
        cfg = dataclasses.replace(xcall.settings(), imaging_crop=setting)
        model = CropModel(json.dumps(IMAGING_ANSWER, ensure_ascii=False))
        with local_only("test"):
            lx.extract_document([(1, VISIT)], vocab=vocab, report_date="2031-06-02",
                                birth_dates={"1960-01-01"}, chat=model, cfg=cfg,
                                document_category="report")  # fmt: skip
        assert any(u.startswith(CROP_PREFIX) for u in model.users(lx.IMAGING)) is cropped


def test_the_version_follows_the_switch():
    # #1473: v22 = v19 + the transcript request, v23 = v21 + the transcript request
    assert lx.extractor_version(False) == lx.CLINICAL_V28 == "llm-clinical-v28"
    assert lx.extractor_version(True) == lx.CLINICAL_V29 == "llm-clinical-v29"
    assert lx.EXTRACTOR_VERSION == lx.CLINICAL_V28  # tests run without the env: no crop
