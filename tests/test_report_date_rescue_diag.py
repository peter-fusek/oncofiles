"""Why the report-date rescue of a radiology report's examination took nothing
(preview diagnostics, codes only; no verdict changes).

Production 2026-12-18: a CT report's examination stayed ``date_missing`` after
verifier 17 and the preview said only ``none_returned`` (the reason of the
LAST page tried). Now every examination page has its own entry, and the first
item names why the rescue skipped (``report_date_rescue``). Synthetic data
only: invented text, dates in 2031.
"""

from __future__ import annotations

import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import request_page
from tests.test_report_header_date import CT_NAME, DOB, PAGE, REPORT_DAY


def _why(page, *, name=CT_NAME, day=REPORT_DAY):
    return vc.report_header_date_why({"exam_as_printed": name}, page, document_date=day)[1]


def test_each_skip_has_its_code():
    assert _why(PAGE) == "report_header_date"
    assert _why(PAGE, name="") == "no_exam_name"
    assert _why(PAGE, name="kontrola") == "no_modality"
    assert _why(PAGE, day=None) == "no_report_date"
    assert _why(PAGE, name="MR mozgu") == "exam_name_not_on_page"
    dated = PAGE.replace(f"CT - {CT_NAME}", f"CT - {CT_NAME} 10.06.2031")
    assert _why(dated) == "heading_prints_date"
    assert _why(PAGE, day="2031-08-30") == "header_date_not_own"
    no_day = PAGE.replace("Vyšetrenie zo dňa 10.06.2031 09:15", "Vyšetrenie zo dňa")
    assert _why(no_day) == "report_date_not_printed"
    twice = no_day + "\nPopísal: 11.06.2031\nSchválil: 11.06.2031 vymyslený lekár"
    assert _why(twice) == "report_date_on_several_lines"
    assert set(vc.RESCUE_SKIP_CODES) >= {
        "no_exam_name", "no_modality", "no_report_date", "exam_name_not_on_page",
        "heading_prints_date", "header_date_not_own", "report_date_not_printed",
        "report_date_on_several_lines",
    }  # fmt: skip


def test_the_old_helper_still_returns_only_the_fields():
    assert vc.report_header_date(
        {"exam_as_printed": CT_NAME}, PAGE, document_date=REPORT_DAY
    ) == {  # fmt: skip
        "date_evidence": "Vyšetrenie zo dňa 10.06.2031 09:15",
        "exam_date_as_printed": "10.06.2031",
    }


NO_DAY = PAGE.replace("Vyšetrenie zo dňa 10.06.2031 09:15", "Vyšetrenie zo dňa")
PAGE2 = "Pokračovanie: pečeň bez ložísk."
ANSWERS = {
    NO_DAY: {lx.EXAMINATION: {"examinations": [
        lx._item("examinations", exam_as_printed=CT_NAME, evidence=f"CT - {CT_NAME}"),
    ]}},
    PAGE2: {},
}  # fmt: skip


def chat(system, user, info=None, **kw):
    info = info if info is not None else {}
    info["finish_reason"] = "stop"
    profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
    answer = ANSWERS.get(request_page(user, ANSWERS), {}).get(profile, {})
    return json.dumps({k: answer.get(k, []) for k in lx.PROFILE_KINDS[profile]})


async def test_every_examination_page_reports_its_own_reason(db):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        out = lx.extract_document(
            list(enumerate((NO_DAY, PAGE2), 1)), vocab=vocab, report_date=REPORT_DAY,
            birth_dates={DOB}, chat=chat, document_category="imaging",
        )  # fmt: skip
    req = out["imaging"]["exam_request"]
    assert req["sent"] == 2 and req["verified"] == 0
    assert req["pages"] == [
        {"page": 1, "answered": 1, "reason": "unverified:date_missing",
         "report_date_rescue": "report_date_not_printed"},
        {"page": 2, "answered": 0, "reason": "none_returned"},
    ]  # fmt: skip
