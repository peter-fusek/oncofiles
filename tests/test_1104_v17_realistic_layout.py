"""Realistic report layouts keep the examination anchor (#1104, llm-clinical-v17).

Production dry run of v16 (counts only): neither imaging document got its
examination (the 1-page report regressed from v15), and the visit report's
page-heading rescue picked nothing. Causes reproduced here with synthetic
layouts:

* the examination request read only the first 25 lines with content; a real
  report opens with a header block (institution, address, a patient table,
  the requesting doctor, clinical notes) that fills them before the
  examination name and its date;
* a quoted block often prints its heading and findings on ONE long line
  ("CT … zo dňa <date>: Pľúca …, pečeň …") or the date on the next line, and
  the model may drop the diacritics of the name; the rescue only took short
  lines and matched the name letter for letter.

Synthetic data only: invented institutions, names and pages dated 2031.
"""

from __future__ import annotations

import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary

DOB = "2030-01-02"  # invented
EXAM_NAME = "CT hrudníka, brucha a panvy s k.l."
EXAM_DAY, EXAM_PRINTED, REPORT_DAY = "2031-05-14", "14.5.2031", "2031-05-15"
HEADER = [
    "# Nemocnica Lúčnica, Rádiologické oddelenie",
    "Lúčna ulica, Mesto",
    "Telefón: pozri web",
    "",
    "| Pacient | Testová Jana |",
    "| --- | --- |",
    "| Poisťovňa | Vymyslená |",
    "| Oddelenie | Onkológia |",
    "| Izba | ambulantne |",
    "",
    "Odosielajúci lekár: MUDr. Lipová, onkologická ambulancia",
    "Klinické údaje: stav po liečbe, kontrola rozsahu ochorenia.",
    "Otázka: progresia?",
    "Predchádzajúce vyšetrenia: k dispozícii.",
    "Kontrastná látka: podaná intravenózne.",
    "Premedikácia: nie.",
    "Alergia na kontrast: neudáva.",
    "Obličkové funkcie: v norme.",
    "Hmotnosť: neuvedená.",
    "Technika: štandardný protokol.",
    "Rekonštrukcie: mäkké tkanivá, pľúcne okno.",
    "Rádiológ: MUDr. Lúčna",
    "Technik: rádiologický asistent",
    "Prístroj: viacradový CT",
    "Archivácia: PACS",
]  # fmt: skip
FINDINGS = [
    "Pečeň: v S7 hypodenzné ložisko 21 x 15 mm.",
    "Slezina bez zmeny.",
    "Pľúca bez ložísk.",
]
RAD = "\n".join([
    "---", "source_file: vymysleny_subor.pdf", "ocr_engine: qwen-local", "---",
    *HEADER,
    f"Vyšetrenie: {EXAM_NAME}",
    "Dátum vyšetrenia:",
    EXAM_PRINTED,  # the date on a line of its own
    "Popis:", *FINDINGS,
    "Záver: stacionárny nález.",
])  # fmt: skip
NAME_LINE = f"Vyšetrenie: {EXAM_NAME}"

# a visit report quoting two examinations: one heading + findings on one long
# line (a comparison date far from the name), one heading with its date on the
# next line
LONG_QUOTE = (
    "CT hrudníka a brucha zo dňa 9.1.2031: Pľúca bez ložísk, pečeň s ložiskom v S7 "
    "veľkosti 24 mm, slezina bez zmeny, uzliny nezväčšené, ascites sa nezobrazuje, skelet "
    "bez deštrukcií; v porovnaní s predchádzajúcim vyšetrením (CT 2.10.2030) regresia."
)
VISIT = "\n".join([
    "Ambulantná kontrola 3.3.2031, onkológia",
    LONG_QUOTE,
    "MR pečene:",
    "20.2.2031",
    "Pečeň bez zmeny.",
    "Pokračovať v liečbe.",
])  # fmt: skip


def _report_model(calls: list):
    def chat(system, user, info=None, **kw):
        info = info if info is not None else {}
        info["finish_reason"] = "stop"
        profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
        calls.append((profile, user))
        if profile == lx.EXAMINATION:
            # the model can only copy what it is shown: the name and its date
            # stand below a 25-line header block
            seen = NAME_LINE in user and EXAM_PRINTED in user
            items = [lx._item("examinations", exam_as_printed=EXAM_NAME,
                              exam_date_as_printed=EXAM_PRINTED, date_evidence=EXAM_PRINTED,
                              evidence=NAME_LINE)] if seen else []  # fmt: skip
            return json.dumps({"examinations": items}, ensure_ascii=False)
        findings = [
            lx._item("findings", site_as_printed=line.split()[0].rstrip(":"),
                     finding_as_printed="bez zmeny", presence="present",
                     context="this_examination", evidence=line)
            for line in FINDINGS[1:]
        ]  # fmt: skip
        lesions = [lx._item("lesions", lesion_as_printed="Pečeň S7", organ_as_printed="Pečeň",
                            segment_as_printed="S7", size_as_printed="21 x 15",
                            unit_as_printed="mm", description_as_printed="hypodenzné ložisko",
                            context="this_examination", evidence=FINDINGS[0])]  # fmt: skip
        return json.dumps({"lesions": lesions, "findings": findings, "conclusions": []},
                          ensure_ascii=False)  # fmt: skip

    return chat


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


async def test_the_examination_request_reads_past_a_long_header(db):
    assert len([x for x in RAD.split("\n") if x.strip()]) > 30  # a real header block
    calls: list = []
    with local_only("test"):
        out = lx.extract_document(
            [(1, RAD)], vocab=await _vocab(db), report_date=REPORT_DAY, birth_dates={DOB},
            chat=_report_model(calls), document_category="imaging",
        )  # fmt: skip
    exam_user = next(u for p, u in calls if p == lx.EXAMINATION)
    assert "source_file:" not in exam_user  # the front matter is never sent
    once = len("x")
    expected = {**dict.fromkeys(("sent", "answered", "verified", "page"), once), "reason": "ok",
                "pages": [{"page": once, "answered": once, "reason": "ok"}]}  # fmt: skip
    assert out["imaging"]["exam_request"] == expected
    (exam,) = [i for i in out["items"] if i["kind"] == "examinations"]
    assert exam["verification"] == "machine", exam["reasons"]
    assert exam["dates"]["date"]["iso"] == EXAM_DAY
    others = [i for i in out["items"] if i["kind"] in lx.EXAM_KINDS]
    assert len(others) == 3 and out["imaging"]["linked_to_report_examination"] == 3
    assert all(i["derived"]["examination"] == exam["derived"]["examination"] for i in others)
    assert all(i["dates"]["date"]["iso"] == EXAM_DAY for i in others)


async def test_a_missing_examination_explains_itself(db):
    no_exam = RAD.replace(NAME_LINE, "Vyšetrenie: pozri žiadanku")

    def chat(system, user, info=None, **kw):
        if system == lx.EXAMINATION_SYSTEM_PROMPT:
            (info or {})["finish_reason"] = "stop"
            return json.dumps({"examinations": []})
        return _report_model([])(system, user, info=info, **kw)

    with local_only("test"):
        out = lx.extract_document(
            [(1, no_exam), (2, "Pokračovanie popisu bez nálezu.")], vocab=await _vocab(db),
            report_date=REPORT_DAY, birth_dates={DOB}, chat=chat, document_category="imaging",
        )  # fmt: skip
    # both pages tried, nothing returned: said so, codes only
    assert out["imaging"]["exam_request"] == {
        "sent": lx.EXAM_PAGES_TRIED, "answered": 0, "verified": 0, "reason": "none_returned",
        "pages": [{"page": n, "answered": 0, "reason": "none_returned"}
                  for n in range(1, lx.EXAM_PAGES_TRIED + 1)],
    }  # fmt: skip
    assert out["pages_not_assessed"] == []


async def test_the_heading_rescue_handles_long_lines_next_lines_and_diacritics(db):
    vocab = await _vocab(db)
    lines = VISIT.split("\n")

    def verify(**fields):
        cand = {"kind": "findings", **dict.fromkeys(lx.KINDS["findings"]), "page_number": 1,
                "finding_as_printed": "bez zmeny", "presence": "present",
                "context": "quoted_examination", **fields}  # fmt: skip
        return vc.verify_item(cand, page_text=VISIT, vocab=vocab, report_date="2031-03-03",
                              birth_dates={DOB}, document_category="report")  # fmt: skip

    # the name without diacritics, no date, heading + findings on one long line;
    # the comparison date on that line is far from the name: never taken
    long_one = verify(site_as_printed="slezina", exam_as_printed="CT hrudnika a brucha",
                      evidence=LONG_QUOTE)  # fmt: skip
    assert long_one["verification"] == "machine", long_one["reasons"]
    assert long_one["dates"]["date"]["iso"] == "2031-01-09"
    assert long_one["derived"]["heading_rescue"] == "picked"
    # the heading prints its date on the next line
    next_line = verify(site_as_printed="Pečeň", exam_as_printed="MR pečene", evidence=lines[4])
    assert next_line["dates"]["date"]["iso"] == "2031-02-20", next_line["reasons"]
    # a name that no line prints: nothing picked, said so
    nothing = verify(site_as_printed="Pečeň", exam_as_printed="USG brucha", evidence=lines[4])
    assert nothing["derived"]["heading_rescue"] == "no_line"
    assert "date_missing" in nothing["reasons"]
    # a date given but taken from the visit line: the heading of that date wins
    wrong = verify(
        site_as_printed="Pečeň",
        exam_as_printed="MR pečene",
        exam_date_as_printed="20.2.2031",
        date_evidence=lines[0],
        evidence=lines[4],
    )
    assert wrong["verification"] == "machine" and wrong["derived"]["heading_rescue"] == "picked"
    assert wrong["dates"]["date"]["iso"] == "2031-02-20"

    checked = [long_one, next_line, nothing, wrong]
    picked = [long_one, next_line, wrong]
    summary = lx.heading_rescue_summary(checked)
    assert summary["tried"] == len(checked) and summary["picked"] == len(picked)
    assert summary["reasons"] == {"no_line": len([nothing]), "picked": len(picked)}
