"""The invented demo patient as plain data (#1393).

One source for the public demo (``/api/demo-data``, ``server._demo_payload``),
the dashboard demo (``demo_dashboard``) and the deterministic play database
(``demo_seed``). Everything is made up: names, institution, values and dates
(2027), per the synthetic-fixtures rule. Standard library only: no database,
no Drive, no model, no mail, so ``demo_seed`` can build a database from it
without importing any client.
"""

from __future__ import annotations

# ── Demo data: one invented patient (all names, values and dates are made up,
#    dates in 2027 per the synthetic-fixtures rule). ──────────────────────────

HOSPITAL = "Nemocnica Príkladov"
HOSPITAL_EN = "Example Hospital"
_DEMO_LAB_HEADER = "Vyšetrenie|Výsledok|Jednotky|Ref. rozsah"
_DEMO_LAB_HEADER_EN = "Test|Result|Units|Ref. range"
# The demo shows the same invented patient in both languages: Slovak names and
# Slovak report text in SK mode, English equivalents in EN mode (`*_en` keys).
# Filenames keep the standard YYYYMMDD_Patient_Institution_Category_Desc.ext
# shape; only the patient and institution tokens differ per language.
PATIENT_NAMES = ("Jana Testová", "Jane Doe")
_DEMO_FILE_TOKENS = ("JanaTestova_NemPrikladov", "JaneDoe_ExampleHospital")
# (report date, sample date, sample time, {code: (value_text, state)}, cea_sample)
LAB_REPORTS = [
    (
        "2027-01-14",
        "2027-01-12",
        "07:10",
        {
            "WBC": ("6,1", "machine"),
            "HGB": ("138", "machine"),
            "PLT": ("262", "machine"),
            "CEA": ("3,1", "machine"),
        },
        None,
    ),
    (
        "2027-02-11",
        "2027-02-09",
        "07:05",
        {
            "WBC": ("4,4", "machine"),
            "HGB": ("124", "machine"),
            "PLT": ("198", "human"),
            "CEA": ("2,9", "machine"),
        },
        None,
    ),
    (
        "2027-03-10",
        "2027-03-09",
        "06:55",
        {"WBC": ("4,9", "machine"), "HGB": ("119", "machine"), "PLT": ("219", "machine")},
        None,
    ),
    (
        "2027-03-17",
        "2027-03-15",
        "06:40",
        {
            "WBC": ("6,3", "human"),
            "HGB": ("131", "machine"),
            "PLT": ("248", "machine"),
            "CEA": ("2,7", "unverified"),
        },
        "2027-03-02",
    ),
]
LAB_SERIES = [
    ("WBC", "Leukocyty", "White cells", "×10⁹/L", "4,0–10,0", 4.0, 10.0),
    ("HGB", "Hemoglobín", "Haemoglobin", "g/L", "120–160", 120, 160),
    ("PLT", "Trombocyty", "Platelets", "×10⁹/L", "150–400", 150, 400),
    ("CEA", "CEA", "CEA", "µg/L", "< 5,0", None, 5.0),
]
_DEMO_FIXED_ROWS = {"RBC": ("4,21", "×10¹²/L", "3,80–5,20"), "HCT": ("0,39", "L/L", "0,35–0,47")}


def _sk_date(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{d}.{m}.{y}"


_EN_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _en_date(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{int(d)} {_EN_MONTHS[int(m) - 1]} {y}"


def _en_num(text: str) -> str:
    return text.replace(",", ".")


def _demo_filename(date: str, slug: str, en: bool = False) -> str:
    return f"{date.replace('-', '')}_{_DEMO_FILE_TOKENS[1 if en else 0]}_{slug}.pdf"


def _line_text(line: dict, en: bool) -> str:
    cells = line.get("cells_en" if en else "cells") or line.get("cells")
    if cells:
        return "    ".join(str(c) for c in cells)
    return str((line.get("text_en") if en else None) or line.get("text") or "")


def page_texts(doc: dict) -> list[tuple[str, str]]:
    """(Slovak text, English text) per page of a showcase document."""
    out = []
    for page in doc.get("pages") or []:
        lines = page.get("lines") or []
        out.append(
            (
                "\n".join(_line_text(ln, False) for ln in lines),
                "\n".join(_line_text(ln, True) for ln in lines),
            )
        )
    return out


def showcase() -> dict:
    """The invented patient, its lab series and its six showcase documents
    (ids 1–6) in the shape ``/api/demo-data`` serves them."""
    meta = {s[0]: s for s in LAB_SERIES}
    documents: list[dict] = []
    points: dict[str, list[dict]] = {s[0]: [] for s in LAB_SERIES}
    for idx, (reported, sampled, time_, values, cea_sample) in enumerate(LAB_REPORTS, 1):
        lines: list[dict] = [
            {
                "text": f"{HOSPITAL} – Oddelenie klinickej biochémie",
                "text_en": f"{HOSPITAL_EN} – Clinical Biochemistry",
                "kind": "head",
            },
            {
                "text": "Pacientka: Jana Testová (vymyslená)",
                "text_en": "Patient: Jane Doe (invented)",
            },
            {
                "text": "Odosielajúci lekár: MUDr. Ján Ukážkový",
                "text_en": "Referring physician: Dr John Sample",
            },
            {
                "text": f"Odber: {_sk_date(sampled)} {time_}",
                "text_en": f"Sampled: {_en_date(sampled)} {time_}",
            },
            {"text": f"Vydané: {_sk_date(reported)}", "text_en": f"Issued: {_en_date(reported)}"},
            {"text": ""},
            {"text": "Krvný obraz", "text_en": "Blood count", "kind": "sub"},
            {
                "cells": _DEMO_LAB_HEADER.split("|"),
                "cells_en": _DEMO_LAB_HEADER_EN.split("|"),
                "kind": "th",
            },
        ]
        order = ["WBC", "RBC", "HGB", "HCT", "PLT"]
        if "CEA" in values:
            order += ["", "Nádorové markery", "note", "CEA"]
        for code in order:
            if code == "":
                lines.append({"text": ""})
                continue
            if code == "Nádorové markery":
                lines.append({"text": code, "text_en": "Tumour markers", "kind": "sub"})
                continue
            if code == "note":
                if cea_sample:
                    note = f"Výsledok z odberu {_sk_date(cea_sample)}"
                    note_en = f"Result from the sample of {_en_date(cea_sample)}"
                else:
                    note, note_en = "Z rovnakého odberu", "From the same sample"
                lines.append({"text": note, "text_en": note_en, "kind": "note"})
                continue
            if code in _DEMO_FIXED_ROWS:
                v, unit, ref = _DEMO_FIXED_ROWS[code]
                lines.append(
                    {
                        "cells": [code, v, unit, ref],
                        "cells_en": [code, _en_num(v), unit, _en_num(ref)],
                    }
                )
                continue
            value_text, state = values[code]
            _, _sk, _en, unit, ref, _lo, _hi = meta[code]
            lines.append(
                {
                    "cells": [code, value_text, unit, ref],
                    "cells_en": [code, _en_num(value_text), unit, _en_num(ref)],
                }
            )
            line_no = len(lines)
            sample = cea_sample if (code == "CEA" and cea_sample) else sampled
            points[code].append(
                {
                    "date": sample,
                    "value": float(value_text.replace(",", ".")),
                    "value_text": value_text,
                    "state": state,
                    "doc": idx,
                    "page": 1,
                    "line": line_no,
                    "note": "date_mismatch" if state == "unverified" else "",
                }
            )
        lines += [
            {"text": ""},
            {"text": "Vyšetrila: RNDr. Eva Vzorová", "text_en": "Checked by: Eva Example, PhD"},
        ]
        for n, line in enumerate(lines, 1):
            line["n"] = n
        documents.append(
            {
                "id": idx,
                "date": reported,
                "category": "labs",
                "title_sk": "Laboratórny výsledok",
                "title_en": "Lab report",
                "filename": _demo_filename(reported, "Labs_BloodCount"),
                "filename_en": _demo_filename(reported, "Labs_BloodCount", en=True),
                "institution": HOSPITAL,
                "institution_en": HOSPITAL_EN,
                "pages": [{"n": 1, "lines": lines}],
            }
        )
    prose_docs = [
        (
            5,
            "2027-02-20",
            "imaging",
            "CT brucha a malej panvy",
            "CT of abdomen and pelvis",
            "CT_AbdomenPelvis",
            [
                (
                    f"{HOSPITAL} – Rádiologické oddelenie",
                    f"{HOSPITAL_EN} – Radiology",
                    "head",
                ),
                ("Pacientka: Jana Testová (vymyslená)", "Patient: Jane Doe (invented)", ""),
                (
                    "Vyšetrenie: CT brucha a malej panvy s kontrastnou látkou",
                    "Examination: contrast-enhanced CT of abdomen and pelvis",
                    "",
                ),
                ("Dátum vyšetrenia: 20.02.2027", "Date of examination: 20 Feb 2027", ""),
                ("", "", ""),
                ("Popis", "Findings", "sub"),
                (
                    "Pečeň primeranej veľkosti, bez ložiskových zmien.",
                    "Liver of normal size, no focal lesions.",
                    "",
                ),
                ("Lymfatické uzliny nezväčšené.", "Lymph nodes not enlarged.", ""),
                ("", "", ""),
                ("Záver", "Conclusion", "sub"),
                (
                    "Stacionárny nález oproti predchádzajúcemu vyšetreniu.",
                    "Stable compared with the previous examination.",
                    "",
                ),
                ("", "", ""),
                ("Vymyslený nález pre ukážku.", "Invented finding for the demo.", "note"),
            ],
        ),
        (
            6,
            "2027-04-02",
            "report",
            "Správa z onkologickej ambulancie",
            "Oncology clinic report",
            "Report_OncologyVisit",
            [
                (
                    f"{HOSPITAL} – Onkologická ambulancia",
                    f"{HOSPITAL_EN} – Oncology Clinic",
                    "head",
                ),
                ("Pacientka: Jana Testová (vymyslená)", "Patient: Jane Doe (invented)", ""),
                ("Kontrola: 02.04.2027", "Visit: 2 Apr 2027", ""),
                ("Ošetrujúci lekár: MUDr. Ján Ukážkový", "Physician: Dr John Sample", ""),
                ("", "", ""),
                ("Priebeh", "Course", "sub"),
                (
                    "Liečbu znáša dobre, bez nových ťažkostí.",
                    "Tolerating treatment well, no new complaints.",
                    "",
                ),
                (
                    "Krvný obraz z 15.03.2027 bez obmedzení pre ďalší cyklus.",
                    "Blood count of 15 Mar 2027 allows the next cycle.",
                    "",
                ),
                ("", "", ""),
                ("Odporúčanie", "Plan", "sub"),
                (
                    "Pokračovať podľa plánu, kontrola o 3 týždne.",
                    "Continue as planned, follow-up in 3 weeks.",
                    "",
                ),
                ("", "", ""),
                ("Vymyslená správa pre ukážku.", "Invented report for the demo.", "note"),
            ],
        ),
    ]
    for doc_id, date, cat, t_sk, t_en, slug, rows in prose_docs:
        lines = [
            {"n": n, "text": t_sk, "text_en": t_en_line, "kind": k}
            for n, (t_sk, t_en_line, k) in enumerate(rows, 1)
        ]
        documents.append(
            {
                "id": doc_id,
                "date": date,
                "category": cat,
                "title_sk": t_sk,
                "title_en": t_en,
                "filename": _demo_filename(date, slug),
                "filename_en": _demo_filename(date, slug, en=True),
                "institution": HOSPITAL,
                "institution_en": HOSPITAL_EN,
                "pages": [{"n": 1, "lines": lines}],
            }
        )
    documents.sort(key=lambda d: d["date"], reverse=True)
    series = [
        {
            "code": code,
            "name_sk": sk,
            "name_en": en,
            "unit": unit,
            "ref": ref,
            "low": lo,
            "high": hi,
            "points": points[code],
        }
        for code, sk, en, unit, ref, lo, hi in LAB_SERIES
    ]
    return {
        "patient": {"name": PATIENT_NAMES[0], "name_en": PATIENT_NAMES[1], "invented": True},
        "series": series,
        "documents": documents,
    }


# Documents that exist only in the dashboard demo (ids 7–12), so that every state is on
# show: (id, document date, uploaded at, category, file name sk, file name en,
# summary sk, summary en, [(page sk, page en)], named, filed, attention).
EXTRA_DOCUMENTS = [
    (
        7,
        "2027-01-28",
        "2027-01-30T09:14:00",
        "discharge_summary",
        _demo_filename("2027-01-28", "DischargeSummary_Surgery"),
        _demo_filename("2027-01-28", "DischargeSummary_Surgery", en=True),
        "Prepúšťacia správa po plánovanom výkone.",
        "Discharge summary after a planned procedure.",
        [
            (
                "Nemocnica Príkladov – Chirurgická klinika\nPrepúšťacia správa\n"
                "Pacientka: Jana Testová (vymyslená)\n"
                "Prijatá: 24.01.2027   Prepustená: 28.01.2027\n\n"
                "Priebeh hospitalizácie bez komplikácií.\nKontrola v ambulancii o 14 dní.\n\n"
                "Vymyslená správa pre ukážku.",
                "Example Hospital – Department of Surgery\nDischarge summary\n"
                "Patient: Jane Doe (invented)\nAdmitted: 24 Jan 2027   Discharged: 28 Jan 2027\n\n"
                "Hospital stay without complications.\nFollow-up at the clinic in 14 days.\n\n"
                "Invented report for the demo.",
            )
        ],
        True,
        True,
        None,
    ),
    (
        8,
        "2027-01-15",
        "2027-01-19T15:02:00",
        "pathology",
        _demo_filename("2027-01-15", "Pathology_Biopsy"),
        _demo_filename("2027-01-15", "Pathology_Biopsy", en=True),
        "Výsledok histologického vyšetrenia.",
        "Result of the histology examination.",
        [
            (
                "Nemocnica Príkladov – Ústav patológie\nHistologické vyšetrenie\n"
                "Pacientka: Jana Testová (vymyslená)\nMateriál prijatý: 12.01.2027\n"
                "Záver vydaný: 15.01.2027\n\nVymyslený nález pre ukážku.",
                "Example Hospital – Institute of Pathology\nHistology report\n"
                "Patient: Jane Doe (invented)\nSpecimen received: 12 Jan 2027\n"
                "Conclusion issued: 15 Jan 2027\n\nInvented finding for the demo.",
            )
        ],
        True,
        True,
        None,
    ),
    (
        9,
        "2027-04-06",
        "2027-04-07T08:31:00",
        "prescription",
        _demo_filename("2027-04-06", "Prescription_Antiemetic"),
        _demo_filename("2027-04-06", "Prescription_Antiemetic", en=True),
        "Recept na podpornú liečbu.",
        "Prescription for supportive medication.",
        [
            (
                "Nemocnica Príkladov – Onkologická ambulancia\nLekársky predpis\n"
                "Pacientka: Jana Testová (vymyslená)\nDátum: 06.04.2027\n\n"
                "Podporná liečba podľa odporúčania lekára.\n\nVymyslený predpis pre ukážku.",
                "Example Hospital – Oncology Clinic\nPrescription\n"
                "Patient: Jane Doe (invented)\nDate: 6 Apr 2027\n\n"
                "Supportive medication as advised by the physician.\n\n"
                "Invented prescription for the demo.",
            )
        ],
        True,
        True,
        None,
    ),
    (
        10,
        "2027-04-12",
        "2027-04-13T18:47:00",
        "labs",
        "sken_laboratorium_april.pdf",
        "scan_lab_april.pdf",
        "",
        "",
        [
            (
                "Nemocnica Príkladov – Oddelenie klinickej biochémie\n"
                "Pacientka: Jana Testová (vymyslená)\nOdber: 12.04.2027 06:35\n\n"
                "Krvný obraz\nWBC    5,8    ×10⁹/L    4,0–10,0\nHGB    129    g/L    120–160\n"
                "PLT    236    ×10⁹/L    150–400\n\nVymyslený výsledok pre ukážku.",
                "Example Hospital – Clinical Biochemistry\n"
                "Patient: Jane Doe (invented)\nSampled: 12 Apr 2027 06:35\n\n"
                "Blood count\nWBC    5.8    ×10⁹/L    4.0–10.0\nHGB    129    g/L    120–160\n"
                "PLT    236    ×10⁹/L    150–400\n\nInvented result for the demo.",
            )
        ],
        False,
        False,
        None,
    ),
    (
        11,
        "2027-04-13",
        "2027-04-13T19:05:00",
        "labs",
        "20270413_JanaTestova_NemPrikladov_Labs_BloodCountPhoto.jpg",
        "20270413_JaneDoe_ExampleHospital_Labs_BloodCountPhoto.jpg",
        "Fotografia výsledkov krvného obrazu (mobil).",
        "Phone photo of blood count results.",
        [
            (
                "Nemocnica Príkladov – Oddelenie klinickej biochémie\nVýsledky vyšetrenia\n"
                "Pacientka: Jana Testová (vymyslená)\nOdber: 13.04.2027 07:20\n\n"
                "WBC    6,4    ×10⁹/L    4,0–10,0\nHGB    127    g/L    120–160\n"
                "PLT    241    ×10⁹/L    150–400\nCRP    3,8    mg/L    < 5,0\n\n"
                "Vymyslený výsledok pre ukážku.",
                "Example Hospital – Clinical Biochemistry\nTest results\n"
                "Patient: Jane Doe (invented)\nSampled: 13 Apr 2027 07:20\n\n"
                "WBC    6.4    ×10⁹/L    4.0–10.0\nHGB    127    g/L    120–160\n"
                "PLT    241    ×10⁹/L    150–400\nCRP    3.8    mg/L    < 5.0\n\n"
                "Invented result for the demo.",
            )
        ],
        True,
        True,
        None,
    ),
    (
        12,
        "2027-04-09",
        "2027-04-10T12:20:00",
        "report",
        "poznamka_z_kontroly.jpg",
        "note_from_visit.jpg",
        "",
        "",
        [
            (
                "Nemocnica Príkladov – Onkologická ambulancia\nKontrola 09.04.2027\n"
                "Rukou písaná poznámka: [?] ďalšia kontrola o 3 týždne\n\n"
                "Vymyslená poznámka pre ukážku.",
                "Example Hospital – Oncology Clinic\nVisit 9 Apr 2027\n"
                "Handwritten note: [?] next visit in 3 weeks\n\nInvented note for the demo.",
            )
        ],
        False,
        False,
        "review_needed",
    ),
]


# ── Play cell only (#1588): NOT part of ``/api/demo-data`` (that payload is locked
#    byte for byte), read only by ``demo_seed`` and ``play_server``. ─────────────
# "Today" of the play cell: two days after the newest invented lab sheet, so
# "new since the last visit" (the visit of 2027-04-09) shows the April sheets
# and the planned date below is still ahead. The seed is dated 2027 and the real
# clock is not, so the demo MCP pins it (``chat.clock.pin_today``).
DEMO_TODAY = "2027-04-15"

# One more invented document (id 13) that prints what the showcase pages do not:
# the diagnosis with its stage, the treatment and its two medicines, and one
# planned date. Same tuple shape as ``EXTRA_DOCUMENTS``.
SEED_ONLY_DOCUMENTS = [
    (
        13,
        "2027-02-04",
        "2027-02-05T10:30:00",
        "report",
        _demo_filename("2027-02-04", "Report_TreatmentPlan"),
        _demo_filename("2027-02-04", "Report_TreatmentPlan", en=True),
        "Správa z onkologickej ambulancie: diagnóza a plán liečby.",
        "Oncology clinic report: diagnosis and treatment plan.",
        [
            (
                "Nemocnica Príkladov – Onkologická ambulancia\nSpráva z prvého vyšetrenia\n"
                "Pacientka: Jana Testová (vymyslená)\nDátum: 04.02.2027\n"
                "Ošetrujúci lekár: MUDr. Ján Ukážkový\n\n"
                "Diagnóza\n"
                "C18.7 Zhubný nádor esovitej časti hrubého čreva, stav po resekcii\n"
                "Štádium: pT3 pN1 cM0\n\n"
                "Liečba\n"
                "Adjuvantná chemoterapia CAPOX, začiatok 08.02.2027\n"
                "Oxaliplatina i.v. v 1. deň cyklu, od 08.02.2027\n"
                "Kapecitabín p.o. 2x denne, od 08.02.2027\n\n"
                "Plán\n"
                "Kontrolné CT brucha a malej panvy: 28.04.2027\n\n"
                "Vymyslená správa pre ukážku.",
                "Example Hospital – Oncology Clinic\nReport of the first visit\n"
                "Patient: Jane Doe (invented)\nDate: 4 Feb 2027\n"
                "Physician: Dr John Sample\n\n"
                "Diagnosis\n"
                "C18.7 Malignant neoplasm of the sigmoid colon, after resection\n"
                "Stage: pT3 pN1 cM0\n\n"
                "Treatment\n"
                "Adjuvant chemotherapy CAPOX, start 8 Feb 2027\n"
                "Oxaliplatin i.v. on day 1 of the cycle, from 8 Feb 2027\n"
                "Capecitabine p.o. twice a day, from 8 Feb 2027\n\n"
                "Plan\n"
                "Follow-up CT of abdomen and pelvis: 28 Apr 2027\n\n"
                "Invented report for the demo.",
            )
        ],
        True,
        True,
        None,
    ),
]
# What the seed stores from that page (every evidence is a line of the page).
SEED_DIAGNOSIS = {
    "document": 13,
    "code": "C18.7",
    "text": "Zhubný nádor esovitej časti hrubého čreva, stav po resekcii",
    "evidence": "C18.7 Zhubný nádor esovitej časti hrubého čreva, stav po resekcii",
    "stage": "pT3 pN1 cM0",
    "tnm": ("T3", "N1", "M0"),
    "stage_evidence": "Štádium: pT3 pN1 cM0",
    "day": "2027-02-04",
}
SEED_COURSE = {
    "document": 13,
    "regimen": "CAPOX",
    "intent": "adjuvant",
    "start": "2027-02-08",
    "evidence": "Adjuvantná chemoterapia CAPOX, začiatok 08.02.2027",
}
# (ingredient as printed, route, timing as printed, evidence)
SEED_MEDICATIONS = [
    ("Oxaliplatina", "i.v.", "v 1. deň cyklu", "Oxaliplatina i.v. v 1. deň cyklu, od 08.02.2027"),
    ("Kapecitabín", "p.o.", "2x denne", "Kapecitabín p.o. 2x denne, od 08.02.2027"),
]
SEED_PLANNED = {
    "document": 13,
    "day": "2027-04-28",
    "kind": "imaging",
    "title": "Kontrolné CT brucha a malej panvy",
    "evidence": "Kontrolné CT brucha a malej panvy: 28.04.2027",
}
# The CT report (document 5): its examination and the radiologist's conclusion.
SEED_IMAGING = {
    "document": 5,
    "exam": "CT brucha a malej panvy s kontrastnou látkou",
    "exam_evidence": "Vyšetrenie: CT brucha a malej panvy s kontrastnou látkou",
    "day": "2027-02-20",
    "date_evidence": "Dátum vyšetrenia: 20.02.2027",
    "conclusion": "Stacionárny nález oproti predchádzajúcemu vyšetreniu.",
}


# #1353: the invented exercise program. Source = the invented discharge summary
# (id 7, its follow-up visit; a one-page PDF, so the source is cited by page,
# never by a recording time). The free-text fields are the therapist's words in
# Slovak; demo rows also carry ``*_en`` twins (``EXERCISE_TWIN_KEYS``) that the
# card shows in English. Real rows stay as spoken and never have them.
EXERCISE_SOURCE_DOC = 7
EXERCISE_NOTE = (
    "Ukážka: vymyslený program. Zdravomat cviky ani dávky neodporúča.",
    "Demo: an invented program. Oncofiles does not recommend exercises or doses.",
)
EXERCISE_TWIN_KEYS = ("position_en", "equipment_en", "instructions_en", "mistakes_en")
EXERCISE_ROWS: list[dict] = [
    {
        "id": 901,
        "exercise_code": "dead_bug",
        "exercise_name_sk": "Chrobák (dead bug)",
        "exercise_name_en": "Dead bug",
        "exercise_default_body_regions": ["core", "lumbar_spine"],
        "name_as_spoken": "chrobák",
        "body_region": "core",
        "side": "alternating",
        "position": "ležanie na chrbte, kolená hore",
        "position_en": "lying on the back, knees up",
        "sets": 3,
        "reps_per_side": 10,
        "hold_s": 3.0,
        "frequency_per_week": 3.0,
        "instructions": ["Driek stále pritlačený k podložke", "Pomaly a s výdychom"],
        "instructions_en": ["Lower back pressed to the mat all the time", "Slowly, breathing out"],
        "mistakes": ["Neprehýbať sa v driekovej chrbtici"],
        "mistakes_en": ["Do not arch the lower back"],
        "verification": "unverified",
    },
    {
        "id": 902,
        "exercise_code": "bird_dog",
        "exercise_name_sk": "Bird dog (opačná ruka a noha v kľaku)",
        "exercise_name_en": "Bird dog",
        "exercise_default_body_regions": ["core", "lumbar_spine"],
        "name_as_spoken": "bird dog",
        "body_region": None,
        "side": "alternating",
        "position": "kľak na štyroch",
        "position_en": "on all fours",
        "sets": 2,
        "reps_per_side": 8,
        "hold_s": 5.0,
        "frequency_per_week": 3.0,
        "instructions": ["Chrbát rovný ako stôl"],
        "instructions_en": ["Back flat as a table"],
        "mistakes": ["Nedvíhať nohu príliš vysoko"],
        "mistakes_en": ["Do not lift the leg too high"],
        "verification": "verified",
    },
    {
        "id": 903,
        "exercise_code": "banded_side_step",
        "exercise_name_sk": "Krok do strany s gumou (monster walk)",
        "exercise_name_en": "Banded side step (monster walk)",
        "exercise_default_body_regions": ["hip"],
        "name_as_spoken": "kroky do strany s gumou",
        "body_region": "hip",
        "side": "both",
        "equipment": "odporová guma nad kolenami",
        "equipment_en": "resistance band above the knees",
        "sets": 2,
        "steps": 10,
        "frequency_text": "každý druhý deň",
        "frequency_text_en": "every other day",
        "instructions": ["Kolená mierne pokrčené"],
        "instructions_en": ["Knees slightly bent"],
        "mistakes": ["Nepribližovať kolená k sebe"],
        "mistakes_en": ["Do not let the knees come together"],
        "verification": "unverified",
    },
]


# Upload times of the six showcase documents (ids 1–6), a day or two after the
# document date, as if the caregiver scanned them once back home.
SHOWCASE_UPLOADED = {
    1: "T08:05:00",
    2: "T08:12:00",
    3: "T17:26:00",
    4: "T09:40:00",
    5: "T10:15:00",
    6: "T16:03:00",
}
