"""The imaging request of an oncology page reads only its imaging blocks
(#1137, llm-clinical-v20; v21 behind ``LLM_CLINICAL_IMAGING_CROP``).

v19 sent the imaging request the WHOLE page whenever one line named a
modality next to a date; its line count (prose included) then split a visit
page into up to six parts, each re-sending the imaging prompt, most of them
without one imaging line. v20 sends the block(s) only, with the page heading
as Context; every item is still verified against the full page.

Synthetic data only: invented pages, dates in 2031.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated.facts_rules import Vocabulary

DOB = "1960-01-01"  # invented
HEADING = "Ambulantná správa, onkológia 2.6.2031"
CT_HEADER = "CT hrudníka a brucha 14.5.2031:"
CT_LINES = [
    "Pečeň: v S6 hypodenzné ložisko 18 x 14 mm (predtým 21 x 16 mm).",
    "Slezina bez zmeny.",
    "Pľúca bez ložísk.",
    "Obličky bez dilatácie.",
    "Lymfatické uzliny nezväčšené.",
    "Nadobličky bez ložísk.",
    "Pankreas primeranej veľkosti.",
    "Skelet bez osteolytických zmien.",
    "Záver: regresia ložiska v pečeni.",
]
_WORDS = ["únava", "chuť do jedla", "spánok", "bolesti kĺbov", "nevoľnosť", "hmotnosť"]
PROSE_BEFORE = [f"Pacientka udáva {_WORDS[i % 6]} v {i + 1}. týždni liečby." for i in range(30)]
PROSE_AFTER = [f"Odporúča sa pokračovať v režime, bod {i + 1} plánu." for i in range(25)]
# 70 lines: heading, anamnesis (31), one 10-line CT block, therapy (26)
VISIT = "\n".join([HEADING, "Anamnéza:", *PROSE_BEFORE, "", CT_HEADER, *CT_LINES, "",
                   "Terapia:", *PROSE_AFTER])  # fmt: skip
MR_HEADER = "MR pečene 20.4.2031:"
MR_LINES = ["Pečeň: v S5 ložisko 9 mm.", "Žlčové cesty nerozšírené."]
TWO_BLOCKS = "\n".join([HEADING, "Anamnéza:", *PROSE_BEFORE[:12], "", CT_HEADER, *CT_LINES[:3],
                        "", "Terapia:", *PROSE_AFTER[:12], "", MR_HEADER, *MR_LINES, "",
                        "Kontrola:", *PROSE_AFTER[12:20]])  # fmt: skip


def _finding(site, finding, evidence, presence="present"):
    return {"site_as_printed": site, "finding_as_printed": finding, "presence": presence,
            "date_as_printed": None, "exam_as_printed": "CT hrudníka a brucha",
            "exam_date_as_printed": "14.5.2031", "date_evidence": CT_HEADER,
            "context": "quoted_examination", "evidence": evidence}  # fmt: skip


IMAGING_ANSWER = {
    "lesions": [], "conclusions": [],
    "findings": [_finding("Slezina", "bez zmeny", "Slezina bez zmeny."),
                 _finding("Pľúca", "bez ložísk", "Pľúca bez ložísk.", presence="absent")],
}  # fmt: skip


class Model:
    """Records every request; answers the imaging request with two block findings."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []

    def __call__(self, system, user, info=None, **kw):
        profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
        self.calls.append((profile, user))
        if info is not None:
            info.update(finish_reason="stop", completion_tokens=50, reasoning_tokens=0,
                        prompt_tokens=llm.estimate_prompt_tokens(system, user))  # fmt: skip
        answer = IMAGING_ANSWER if profile == lx.IMAGING else {}
        return json.dumps({k: answer.get(k, []) for k in lx.PROFILE_KINDS[profile]},
                          ensure_ascii=False)  # fmt: skip

    def users(self, profile):
        return [u for p, u in self.calls if p == profile]


async def _extract(db, pages, category="report", chat=None):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        return lx.extract_document(
            list(enumerate(pages, 1)), vocab=vocab, report_date="2031-06-02", birth_dates={DOB},
            chat=chat, document_category=category,
        )  # fmt: skip


@pytest.fixture(autouse=True)
def _crop_on(monkeypatch):
    """These tests exercise the crop: turn the deployed default on (#1198)."""
    monkeypatch.setattr(lx, "IMAGING_CROP_DEFAULT", True)


# ── the crop itself ─────────────────────────────────────────────────────


def test_a_visit_page_crops_to_its_ct_block_with_the_page_heading_as_context():
    crop = lx.imaging_crop(VISIT)
    assert len(VISIT.split("\n")) == 70
    assert crop.mode == "blocks" and crop.blocks == 1
    assert crop.text == "\n".join([CT_HEADER, *CT_LINES])
    assert crop.context == (HEADING,)
    assert crop.page_chars == len(VISIT) and crop.chars_sent < 0.3 * crop.page_chars


def test_two_blocks_are_one_crop_in_page_order_without_the_prose_between():
    crop = lx.imaging_crop(TWO_BLOCKS)
    assert crop.mode == "blocks" and crop.blocks == 2
    assert crop.text == "\n".join([CT_HEADER, *CT_LINES[:3], "", MR_HEADER, *MR_LINES])
    assert not any(line in crop.text for line in PROSE_BEFORE + PROSE_AFTER)


def test_printout_and_bullet_shapes_are_blocks():
    """The v18 date line above a heading without a date opens the block; a
    #1158 bullet list stays with its slash-dated header."""
    printout = "\n".join([
        "Hematologická ambulancia", *PROSE_BEFORE[:10], "", "Odber: 20.05.2031 11:30,", ",",
        "RDG: CT", "CT hrudníka:", "Pečeň: bez ložísk.", "", "Odber: 22.05.2031 07:50,",
        "Hematológia, krvný obraz: v norme",
    ])  # fmt: skip
    crop = lx.imaging_crop(printout)
    assert crop.mode == "blocks"
    assert crop.text.split("\n") == ["Odber: 20.05.2031 11:30,", ",", "RDG: CT", "CT hrudníka:",
                                     "Pečeň: bez ložísk."]  # fmt: skip
    bullets = "\n".join([*PROSE_BEFORE[:10], "", "14/10/2031 CT brucha a panvy",
                         "- pečeň bez ložísk", "- obličky bez dilatácie", "", "Terapia:",
                         *PROSE_AFTER[:5]])  # fmt: skip
    crop = lx.imaging_crop(bullets)
    assert crop.text.split("\n") == ["14/10/2031 CT brucha a panvy", "- pečeň bez ložísk",
                                     "- obličky bez dilatácie"]  # fmt: skip


@pytest.mark.parametrize("label", ["Záver:", "Z á v e r :", "Zhrnutie", "Conclusion:",
                                   "Impression"])  # fmt: skip
def test_a_conclusion_after_a_blank_line_stays_in_the_block(label):
    conclusion = [label, "Regresia ložiska v pečeni.", "Bez novej lézie."]
    page = "\n".join([HEADING, "Anamnéza:", *PROSE_BEFORE, "", CT_HEADER, *CT_LINES[:3], "",
                      *conclusion, "", "Terapia:", *PROSE_AFTER])  # fmt: skip
    crop = lx.imaging_crop(page)
    assert crop.mode == "blocks" and crop.blocks == 1
    assert crop.text == "\n".join([CT_HEADER, *CT_LINES[:3], "", *conclusion])
    assert "Terapia:" not in crop.text
    assert not any(line in crop.text for line in PROSE_BEFORE + PROSE_AFTER)


def test_a_conclusion_label_is_vocabulary_not_any_label():
    assert lx._is_conclusion_label("Z á v e r:") and lx._is_conclusion_label("Závěr: stac.")
    assert not lx._is_conclusion_label("Terapia:") and not lx._is_conclusion_label("Kontrola")


def test_a_stray_imaging_line_outside_every_block_is_kept():
    page = VISIT.replace(PROSE_AFTER[3], "Doplniť USG obličiek podľa stavu.")
    crop = lx.imaging_crop(page)
    assert crop.mode == "blocks" and "Doplniť USG obličiek podľa stavu." in crop.text


def test_no_block_falls_back_and_a_small_saving_keeps_the_whole_page():
    assert lx.imaging_crop("\n".join(PROSE_BEFORE)).mode == "fallback"
    whole = lx.imaging_crop("\n".join([CT_HEADER, *CT_LINES]))
    assert whole.mode == "whole_page" and whole.context is None
    short = "\n".join(["Kontrola.", CT_HEADER, *CT_LINES])  # one prose line: < 20 % saved
    assert lx.imaging_crop(short).mode == "whole_page"


# ── the requests ────────────────────────────────────────────────────────


async def test_a_70_line_visit_page_sends_one_imaging_call_with_its_block_only(db):
    model = Model()
    out = await _extract(db, [VISIT], chat=model)
    (oncology,) = model.users(lx.ONCOLOGY)
    assert oncology == "Page 1:\n" + VISIT  # the oncology request is unchanged
    (imaging,) = model.users(lx.IMAGING)  # one call, never six parts
    assert imaging == (
        "Page 1, imaging lines only:\nContext:\n" + HEADING + "\nText:\n"
        + "\n".join([CT_HEADER, *CT_LINES])
    )  # fmt: skip
    assert not any(line in imaging for line in PROSE_BEFORE + PROSE_AFTER + ["Terapia:"])
    diag = out["page_diagnostics"]["1:imaging"]
    assert diag["imaging_request_mode"] == "blocks" and diag["imaging_blocks"] == 1
    assert diag["page_chars"] == len(VISIT) and diag["imaging_chars_sent"] < len(VISIT)
    assert diag["split"] is False
    assert out["imaging"]["request_modes"] == {"blocks": 1}
    assert out["imaging"]["imaging_block_fallback"] == 0
    assert "imaging_request_mode" not in out["page_diagnostics"]["1"]


async def test_block_items_anchor_to_their_examination_against_the_full_page(db):
    out = await _extract(db, [VISIT], chat=Model())
    findings = [i for i in out["items"] if i["kind"] == "findings"]
    assert len(findings) == 2
    assert all(i["verification"] == "machine" for i in findings), [i["reasons"] for i in findings]
    exams = {json.dumps(i["derived"]["examination"], sort_keys=True) for i in findings}
    (exam,) = [json.loads(e) for e in exams]
    assert exam["modality"] == "CT" and exam["date"] == "2031-05-14"


async def test_two_blocks_on_one_page_are_one_request(db):
    model = Model()
    out = await _extract(db, [TWO_BLOCKS], chat=model)
    (imaging,) = model.users(lx.IMAGING)
    text = imaging.split("\nText:\n", 1)[1]
    assert text.index(CT_HEADER) < text.index(MR_HEADER)
    assert not any(line in imaging for line in PROSE_BEFORE[:12] + PROSE_AFTER[:20])
    assert out["page_diagnostics"]["1:imaging"]["imaging_blocks"] == 2


async def test_no_detectable_block_falls_back_to_the_whole_page_and_is_counted(db, monkeypatch):
    page = "\n".join([HEADING, *PROSE_BEFORE[:10]])
    monkeypatch.setattr(lx, "has_imaging_block", lambda text: True)  # the detectors disagree
    model = Model()
    out = await _extract(db, [page], chat=model)
    assert model.users(lx.IMAGING) == ["Page 1:\n" + page]  # as before v20
    assert out["page_diagnostics"]["1:imaging"]["imaging_request_mode"] == "fallback"
    assert out["imaging"]["imaging_block_fallback"] == 1
    assert out["imaging"]["request_modes"] == {"fallback": 1}


async def test_an_imaging_document_still_reads_the_whole_page(db):
    page = "\n".join([CT_HEADER, *CT_LINES, "", "Terapia:", *PROSE_AFTER[:3]])
    model = Model()
    out = await _extract(db, [page], category="imaging", chat=model)
    assert model.users(lx.IMAGING_REPORT) == ["Page 1:\n" + page]
    assert model.users(lx.IMAGING) == []
    assert out["imaging"]["request_modes"] == {} and out["imaging"]["imaging_block_fallback"] == 0
    assert all("imaging_request_mode" not in d for d in out["page_diagnostics"].values())


def test_without_context_the_shared_call_path_sends_the_same_request():
    """``call_page`` without ``context`` (every other caller, the lab
    extractor included) sends the page exactly as before."""
    seen = []

    def chat(system, user, info=None, **kw):
        seen.append(user)
        if info is not None:
            info["finish_reason"] = "stop"
        return "{}"

    with local_only("test"):
        xcall.call_page(
            xcall.PageResult(page_number=3), text="Riadok.", system="s", response_format=None,
            parse_content=json.loads, parse_reasoning=json.loads, cfg=xcall.settings(), chat=chat,
        )  # fmt: skip
    assert seen == ["Page 3:\nRiadok."]


def test_the_extractor_version_is_bumped_and_the_prompts_are_unchanged():
    assert lx.extractor_version(True) == lx.CLINICAL_V25 == "llm-clinical-v25"  # #1473
    for profile in (lx.ONCOLOGY, lx.GENERAL, lx.IMAGING, lx.IMAGING_REPORT, lx.EXAMINATION):
        assert "imaging lines only" not in lx.SYSTEM_PROMPTS[profile]


# ── the measured effect (#1137): calls and prompt tokens of the imaging request ──


@pytest.mark.parametrize("page", [VISIT, TWO_BLOCKS], ids=["visit", "two_blocks"])
def test_the_crop_cuts_the_imaging_calls_and_prompt_tokens(page):
    def run(text, context):
        model = Model()
        with local_only("test"):
            res = lx.extract_page(text, page_number=1, chat=model, profile=lx.IMAGING,
                                  context=context)  # fmt: skip
        return len(model.calls), res.prompt_tokens

    before_calls, before_tokens = run(page, None)  # v19: the whole page
    crop = lx.imaging_crop(page)
    after_calls, after_tokens = run(crop.text, crop.context)
    assert after_calls == 1 and before_calls > after_calls
    assert after_tokens < before_tokens / 2
