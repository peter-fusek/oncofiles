"""A result printout dates its examination by the line ABOVE the heading
(#1104, llm-clinical-v18, verifier 11).

Production dry run of v17, read through its own diagnostics (structure only):
the documents are hospital result printouts. Every result block opens with a
short date line (date and time), maybe a stray separator line and a modality
label line, then the examination heading, which prints NO date; findings, a
spaced-out conclusion heading and a signature follow, then the next block
with its own date line. So ``exam_request`` ended ``unverified:date_missing``
or ``none_returned`` and the rescue ``no_line``.

v18 takes the nearest short line holding exactly one full date ABOVE the
heading, with only separator-like lines between (never crossing a text line
into another block). Generic shapes: no label word is known to the code.

Synthetic data only: invented names, three blocks a page, dates in 2031.
"""

from __future__ import annotations

import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import request_page

DOB = "2030-01-02"  # invented
URINE_DAY, USG_DAY, BLOOD_DAY = "2031-03-11", "2031-03-12", "2031-03-13"
USG_NAME = "USG brucha"
CT_NAME = "CT hrudník, abdomen + malej panvy - natívne a k.l."
CT_DAY = "2031-04-02"

# imaging document A: one page, three timestamped blocks (urine, USG, blood)
DOC_A = "\n".join([
    "Výsledky vyšetrení",
    "",
    "Odber: 11.03.2031 07:15,",
    "Moč chemicky: bez patológie",
    "Sediment: negatívny",
    "MUDr. Vymyslený Kód;",
    "",
    "Odbor: 12.03.2031 10:40,",  # an OCR variant of the label: never a keyword
    ",",  # a stray line holding only a comma
    "RDG: USG",
    f"{USG_NAME}:",
    "Pečeň bez ložísk.",
    "Slezina bez zmeny.",
    "Z á v e r:",
    "Bez ložiskových zmien.",
    "MUDr. Smyšlená Kód;",
    "",
    "Odber: 13.03.2031 13:05,",
    "Hematológia, krvný obraz: v norme",
])  # fmt: skip
# imaging document B: a surgical visit text, then the CT block; page two labs
DOC_B1 = "\n".join([
    "Chirurgická ambulancia",
    "Anamnéza: bolesti brucha, kontrola po operácii.",
    "Objektívne: brucho mäkké, prehmatné.",
    "",
    "Odber: 02.04.2031 09:10,",
    "RDG: CT",
    f"{CT_NAME}:",
    "- prvé CT vyš. u nás",
    "Pečeň bez ložísk, slezina bez zmeny.",
    "Z á v e r:",
    "Bez známok progresie.",
    "MUDr. Vymyslená Kód;",
])  # fmt: skip
DOC_B2 = "\n".join(["", "Odber: 05.04.2031 08:00,", "Biochémia: v norme"])
# visit report C: page three is a radiology result block inside another report
DOC_C3 = "\n".join([
    "Gynekologická ambulancia, pokračovanie",
    "",
    "Odber: 20.05.2031 11:30,",
    ",",
    "RDG: CT",
    f"{CT_NAME}:",
    "Pečeň: bez ložísk.",
    "Slezina: bez zmeny.",
    "Z á v e r:",
    "Stacionárny nález.",
    "MUDr. Vymyslená Kód;",
    "",
    "Odber: 22.05.2031 07:50,",
    "Hematológia, krvný obraz: v norme",
])  # fmt: skip


def _finding(site, line, **exam):
    return lx._item("findings", site_as_printed=site, finding_as_printed=line.split(maxsplit=1)[1]
                    .rstrip("."), presence="present", evidence=line, **exam)  # fmt: skip


def _examination(name, evidence):  # the model gives the name, no date (none on the heading)
    return lx._item("examinations", exam_as_printed=name, evidence=evidence)


ANSWERS = {  # page -> profile -> answer kinds
    DOC_A: {
        lx.EXAMINATION: {"examinations": [_examination(USG_NAME, f"{USG_NAME}:")]},
        lx.IMAGING_REPORT: {
            "findings": [_finding("Pečeň", "Pečeň bez ložísk.", context="this_examination"),
                         _finding("Slezina", "Slezina bez zmeny.", context="this_examination")],
            "conclusions": [lx._item("conclusions", text_as_printed="Bez ložiskových zmien",
                                     context="this_examination",
                                     evidence="Bez ložiskových zmien.")],
        },
    },
    DOC_B1: {
        lx.EXAMINATION: {"examinations": [_examination(CT_NAME, f"{CT_NAME}:")]},
        lx.IMAGING_REPORT: {
            "findings": [_finding("Pečeň", "Pečeň bez ložísk, slezina bez zmeny.",
                                  context="this_examination")],
            "conclusions": [lx._item("conclusions", text_as_printed="Bez známok progresie",
                                     context="this_examination",
                                     evidence="Bez známok progresie.")],
        },
    },
    DOC_B2: {lx.IMAGING_REPORT: {}},
    DOC_C3: {
        lx.IMAGING: {
            "findings": [
                _finding("Pečeň:", "Pečeň: bez ložísk.", exam_as_printed=CT_NAME,
                         context="quoted_examination"),
                _finding("Slezina:", "Slezina: bez zmeny.", exam_as_printed=CT_NAME,
                         context="quoted_examination"),
            ],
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


async def _extract(db, pages, category, report_date):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        return lx.extract_document(
            list(enumerate(pages, 1)), vocab=vocab, report_date=report_date, birth_dates={DOB},
            chat=chat, document_category=category,
        )  # fmt: skip


def _days(out) -> set[str]:
    return {i["dates"]["date"]["iso"] for i in out["items"] if i["dates"].get("date")}


async def test_the_ultrasound_block_takes_its_own_date_line_never_another_blocks(db):
    out = await _extract(db, [DOC_A], "imaging", "2031-03-14")
    request = out["imaging"]["exam_request"]
    assert request["reason"] == "date_from_line_above" and request["verified"] == len([USG_NAME])
    (exam,) = [i for i in out["items"] if i["kind"] == "examinations"]
    assert exam["verification"] == "machine", exam["reasons"]
    assert exam["dates"]["date"]["iso"] == USG_DAY
    assert exam["derived"]["date_evidence_from"] == "line_above"
    others = [i for i in out["items"] if i["kind"] in lx.EXAM_KINDS]
    assert others and all(i["derived"]["examination"] == exam["derived"]["examination"]
                          for i in others)  # fmt: skip
    assert _days(out) == {USG_DAY}  # the urine and blood dates are never taken
    assert URINE_DAY not in _days(out) and BLOOD_DAY not in _days(out)


async def test_the_ct_block_after_visit_text_takes_its_date_line(db):
    out = await _extract(db, [DOC_B1, DOC_B2], "imaging", "2031-04-06")
    assert out["imaging"]["exam_request"]["reason"] == "date_from_line_above"
    (exam,) = [i for i in out["items"] if i["kind"] == "examinations"]
    assert exam["dates"]["date"]["iso"] == CT_DAY
    assert exam["derived"]["examination"]["modality"] == "CT"
    linked = out["imaging"]["linked_to_report_examination"]
    assert linked == len([i for i in out["items"] if i["kind"] in lx.EXAM_KINDS]) and linked
    assert _days(out) == {CT_DAY}  # never the labs' date of page two


async def test_a_visit_report_page_dates_its_quoted_block_by_the_line_above(db):
    out = await _extract(db, ["Gynekologická správa, úvod.", "Pokračovanie.", DOC_C3],
                         "report", "2031-05-25")  # fmt: skip
    findings = [i for i in out["items"] if i["kind"] == "findings"]
    assert findings and all(i["verification"] == "machine" for i in findings), {
        r for i in findings for r in i["reasons"]
    }
    assert {i["dates"]["date"]["iso"] for i in findings} == {"2031-05-20"}
    assert {i["derived"]["examination"]["modality"] for i in findings} == {"CT"}
    assert {i["derived"]["context"] for i in findings} == {"quoted_examination"}
    rescue = out["imaging"]["heading_rescue"]
    assert rescue["picked"] == len(findings)
    assert rescue["reasons"] == {"date_from_line_above": len(findings)}


def test_the_line_above_never_crosses_text_nor_picks_between_dates():
    fields = {"exam_as_printed": USG_NAME}
    # a text line between the date line and the heading: another block's text
    crossed = DOC_A.replace("RDG: USG", "Poznámka k vyšetreniu: pacientka nalačno.")
    assert vc.date_above(fields, crossed) == (None, "no_line")
    # the heading printed twice under different date lines: never a pick
    twice = DOC_A + "\n\nOdber: 14.03.2031 09:00,\n" + f"{USG_NAME}:"
    assert vc.date_above(fields, twice)[1] == "ambiguous_dates"
    # a long dated text line is no block date line
    long_line = DOC_A.replace(
        "Odbor: 12.03.2031 10:40,", "Odbor: 12.03.2031 10:40, " + "vyšetrenie podľa žiadanky " * 3
    )
    assert vc.date_above(fields, long_line) == (None, "no_line")
    # a date the item gave must be the line's
    assert vc.date_above({**fields, "exam_date_as_printed": "13.3.2031"}, DOC_A)[1] == "no_line"
    alt, code = vc.date_above(fields, DOC_A)
    assert code == "date_from_line_above" and USG_NAME in alt["date_evidence"]
    assert lx.has_imaging_block(DOC_C3)


def test_the_prompts_know_spaced_conclusions_and_dateless_headings():
    assert lx.EXTRACTOR_VERSION == "llm-clinical-v19" and vc.CLINICAL_VERIFIER_VERSION == 14
    assert (
        "Z á v e r" in lx.IMAGING_SYSTEM_PROMPT and "Z á v e r" in lx.IMAGING_REPORT_SYSTEM_PROMPT
    )
    assert "return the item anyway" in lx.EXAMINATION_SYSTEM_PROMPT
    assert "date_from_line_above" in vc.RESCUE_CODES


async def test_a_visit_header_above_a_quoted_heading_is_never_its_date(db):
    """A quoted heading right under the visit's own dated header line: that
    date is the document's, never the quoted examination's (``document_date``)."""
    visit = "\n".join(["Ambulantná kontrola 20.06.2031, onkológia", f"{CT_NAME}:",
                       "Pečeň: bez ložísk."])  # fmt: skip
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    cand = {"kind": "findings", **dict.fromkeys(lx.KINDS["findings"]), "page_number": 1,
            "site_as_printed": "Pečeň:", "finding_as_printed": "bez ložísk", "presence": "absent",
            "exam_as_printed": CT_NAME, "context": "quoted_examination",
            "evidence": "Pečeň: bez ložísk."}  # fmt: skip
    out = vc.verify_item(cand, page_text=visit, vocab=vocab, report_date="2031-06-20",
                         birth_dates={DOB}, document_category="report")  # fmt: skip
    assert "date" not in out["dates"] and "date_missing" in out["reasons"]
    assert out["derived"]["heading_rescue"] == "document_date"
