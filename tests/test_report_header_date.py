"""A radiology report dates its own examination by the one date of its header
(clinical verifier 15).

Production finding 2026-12-16 (read through masked layout only): a CT report
whose page opens with a header block (an id line, a code line, a line with the
examination date and time, then institution / referral text lines, a blank
line), then the examination heading WITHOUT a date, then findings with dated
history bullets. The examination request returned the name without a date;
the v18 line-above rescue stops at the text lines, so the report's own
examination stayed ``date_missing`` and none of its findings were anchored.

Synthetic data only: invented text, dates in 2031.
"""

from __future__ import annotations

import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import request_page

DOB = "2030-01-02"  # invented
EXAM_DAY = "2031-06-10"
REPORT_DAY = "2031-06-11"
CT_NAME = "CT hrudníka + brucha + panvy"

PAGE = "\n".join([
    "Vymyslené číslo pacienta: 0000000000",
    "",
    "Dg: X00.0",
    "",
    "Vyšetrenie zo dňa 10.06.2031 09:15",
    "Vymyslená nemocnica, oddelenie rádiológie, Mesto.",
    "Odosielajúci: amb. onkológie, žiadanka na kontrolné vyšetrenie po liečbe",
    "Klinické údaje: stav po operácii",
    "",
    f"CT - {CT_NAME}",
    "Technika: natívne a po podaní kontrastnej látky, rezy 1 mm.",
    "Porovnanie s predchádzajúcim, bez zmeny.",
    "",
    "- 02.02.2031 operácia, bez komplikácií",
    "Pečeň bez ložísk.",
    "Z á v e r:",
    "Bez známok progresie.",
])  # fmt: skip

ANSWERS = {
    PAGE: {
        lx.EXAMINATION: {"examinations": [
            lx._item("examinations", exam_as_printed=CT_NAME, evidence=f"CT - {CT_NAME}"),
        ]},
        lx.IMAGING_REPORT: {
            "findings": [lx._item("findings", site_as_printed="Pečeň",
                                  finding_as_printed="bez ložísk", presence="absent",
                                  context="this_examination", evidence="Pečeň bez ložísk.")],
            "conclusions": [lx._item("conclusions", text_as_printed="Bez známok progresie",
                                     context="this_examination",
                                     evidence="Bez známok progresie.")],
        },
    },
}  # fmt: skip


def chat(system, user, info=None, **kw):
    info = info if info is not None else {}
    info["finish_reason"] = "stop"
    profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
    page = request_page(user, ANSWERS)
    answer = ANSWERS.get(page, {}).get(profile, {})
    return json.dumps({k: answer.get(k, []) for k in lx.PROFILE_KINDS[profile]},
                      ensure_ascii=False)  # fmt: skip


async def _extract(db, category, report_date):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        return lx.extract_document(
            [(1, PAGE)], vocab=vocab, report_date=report_date, birth_dates={DOB},
            chat=chat, document_category=category,
        )  # fmt: skip


async def test_the_report_examination_takes_the_header_date_and_anchors_its_items(db):
    out = await _extract(db, "imaging", REPORT_DAY)
    (exam,) = [i for i in out["items"] if i["kind"] == "examinations"]
    assert exam["verification"] == "machine", exam["reasons"]
    assert exam["dates"]["date"]["iso"] == EXAM_DAY
    assert exam["derived"]["heading_rescue"] == "report_header_date"
    assert exam["derived"]["date_evidence_from"] == "report_header"
    assert out["imaging"]["exam_request"]["verified"] == 1
    others = [i for i in out["items"] if i["kind"] in lx.EXAM_KINDS]
    assert others and all(
        i["derived"].get("examination") == exam["derived"]["examination"] for i in others
    )
    assert out["imaging"]["linked_to_report_examination"] == len(others)


def _fields():
    return {"exam_as_printed": CT_NAME}


def test_the_header_date_is_taken_only_when_unambiguous_and_in_the_window():
    assert vc.report_header_date(_fields(), PAGE, document_date=REPORT_DAY) == {
        "date_evidence": "Vyšetrenie zo dňa 10.06.2031 09:15",
        "exam_date_as_printed": "10.06.2031",
    }
    # no report date, or a report written long after: never
    assert vc.report_header_date(_fields(), PAGE, document_date=None) is None
    assert vc.report_header_date(_fields(), PAGE, document_date="2031-08-30") is None
    # a report dated BEFORE the header date: never
    assert vc.report_header_date(_fields(), PAGE, document_date="2031-06-01") is None
    # two different dates above the heading: never a pick
    two = PAGE.replace("Klinické údaje: stav po operácii", "Klinické údaje: operácia 03.05.2031")
    assert vc.report_header_date(_fields(), two, document_date=REPORT_DAY) is None
    # the dated history bullet BELOW the heading never counts
    assert "02.02.2031" in PAGE
    # no modality in the name, or the name nowhere on the page: never
    assert vc.report_header_date({"exam_as_printed": "kontrola"}, PAGE,
                                 document_date=REPORT_DAY) is None  # fmt: skip
    assert vc.report_header_date({"exam_as_printed": "MR mozgu"}, PAGE,
                                 document_date=REPORT_DAY) is None  # fmt: skip


async def test_a_visit_report_never_takes_a_header_date(db):
    out = await _extract(db, "report", REPORT_DAY)
    for item in out["items"]:
        assert item["derived"].get("heading_rescue") != "report_header_date"


# Verifier 17: the header did not settle the date (several days, or none);
# the report date printed on exactly one line of the page dates the examination.
SIGNED = "Popísal: vymyslený lekár, 11.06.2031"
TWO_DAYS = PAGE.replace("Klinické údaje: stav po operácii",
                        "Klinické údaje: operácia 03.05.2031")  # fmt: skip


def test_the_report_date_on_one_line_settles_a_header_with_several_days():
    page = TWO_DAYS.replace("Vyšetrenie zo dňa 10.06.2031 09:15",
                            "Vyšetrenie zo dňa 11.06.2031 09:15")  # fmt: skip
    assert vc.report_header_date(_fields(), page, document_date=REPORT_DAY) == {
        "date_evidence": "Vyšetrenie zo dňa 11.06.2031 09:15",
        "exam_date_as_printed": "11.06.2031",
        "rescue": "report_date_line",
    }


def test_the_report_date_printed_below_dates_a_header_without_any_day():
    page = PAGE.replace("Vyšetrenie zo dňa 10.06.2031 09:15", "Vyšetrenie") + "\n" + SIGNED
    alt = vc.report_header_date(_fields(), page, document_date=REPORT_DAY)
    assert alt == {"date_evidence": SIGNED, "exam_date_as_printed": "11.06.2031",
                   "rescue": "report_date_line"}  # fmt: skip


def test_the_report_date_is_never_taken_when_printed_twice_or_nowhere():
    no_day = PAGE.replace("Vyšetrenie zo dňa 10.06.2031 09:15", "Vyšetrenie")
    twice = no_day + "\n" + SIGNED + "\nVytlačené 11.06.2031"
    assert vc.report_header_date(_fields(), twice, document_date=REPORT_DAY) is None
    assert vc.report_header_date(_fields(), TWO_DAYS, document_date=REPORT_DAY) is None
    assert vc.report_header_date(_fields(), no_day, document_date=REPORT_DAY) is None


async def test_the_report_examination_is_anchored_by_its_printed_report_date(db, monkeypatch):
    page = PAGE.replace("Vyšetrenie zo dňa 10.06.2031 09:15", "Vyšetrenie") + "\n" + SIGNED
    monkeypatch.setitem(ANSWERS, page, ANSWERS[PAGE])
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        out = lx.extract_document(
            [(1, page)], vocab=vocab, report_date=REPORT_DAY, birth_dates={DOB},
            chat=chat, document_category="imaging",
        )  # fmt: skip
    (exam,) = [i for i in out["items"] if i["kind"] == "examinations"]
    assert exam["verification"] == "machine", exam["reasons"]
    assert exam["dates"]["date"]["iso"] == REPORT_DAY
    assert exam["derived"]["heading_rescue"] == "report_date_line"
    others = [i for i in out["items"] if i["kind"] in lx.EXAM_KINDS]
    assert others and all(
        i["derived"].get("examination") == exam["derived"]["examination"] for i in others
    )
