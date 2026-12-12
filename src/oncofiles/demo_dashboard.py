"""Invented data for the public demo of the dashboard (``/demo``).

``/demo`` serves the SAME page and script as ``/dashboard`` (``<html
data-demo="1">``); instead of the authenticated API the script reads one JSON
document from ``/api/demo-data``. Its ``dashboard`` section, built here, holds
for every API path the dashboard calls an answer of the same shape:

    patients   ~ GET /api/patients
    status     ~ GET /status
    documents  ~ GET /api/documents
    details    ~ GET /api/doc-detail/{id}   (keyed by document id)
    activity   ~ GET /api/activity
    inbound_address ~ GET /api/inbound-address   (#950, invented address)
    trial_status ~ GET /api/trial-status   (#950 phase 2, not a trial)
    onboarding ~ GET /api/onboarding   (#1172, invented progress: 4/5, Claude.ai connected)
    members    ~ GET /api/members   (#1173, two invented people with access)
    public_links ~ GET /api/public-links   (#1173 slice B, one invented link)
    apple_health ~ GET /api/apple-health   (#1305, invented import state, never a token)
    exercise_program ~ GET /api/exercise-program   (#1353, an invented program)
    gmail_labels ~ GET /api/gmail/labels   (#1318, invented labels, "Zdravie" chosen)
    calendar_calendars ~ GET /api/calendar/calendars   (#1318, invented calendars)
    chat_suggestions ~ GET /api/chat/suggestions   (#1023, invented questions)
    chat_script  the scripted demo chat (#1024): per suggested question its
                 pre-written answer + citations, and the one free-text answer;
                 the page streams them itself and never sends a question
    chat_conversations / chat_conversations_trash ~ GET /api/chat/conversations
                 (?trash=0|1; #1022, two invented saved conversations, empty trash)
    chat_conversation_turns ~ GET /api/chat/conversation   (keyed by
                 conversation_id; the invented conversation's turns)
    chat_trace ~ GET /api/chat/trace   (#1049, one invented trace every demo
                 answer opens under "Show trace")
    inbound_quarantine ~ GET /api/inbound-quarantine   (#950 quarantine, one
                 invented item from an invented sender, with an invented text)
    inbound_quarantine_previews ~ GET /api/inbound-quarantine/preview  (#976,
                 keyed "<item_id>:<n>"; invented page drawings)
    thumbnails ~ GET /api/doc-thumbnails  (keyed by document id; the script
                 answers each request with the ids it asked for, #948)

Everything is made up (names, institution, values, dates in 2027), per the
synthetic-fixtures rule. A few text fields carry an English twin (``*_en``)
so the demo reads naturally in both languages; real API rows never have them.
The previews are SVG drawings of the invented pages (``demo_thumbnails``).
No database, no Drive, no model: a pure function of constants.
"""

from __future__ import annotations

import re

from oncofiles import dashboard_inbox, demo_thumbnails
from oncofiles.document_stage import stage_of
from oncofiles.inbound_email import INBOUND_DOMAIN, TERMS_URL

PATIENT_ID = "demo-patient"
# Invented, never derived from any key: the demo address cannot reach a patient.
DEMO_INBOUND_TOKEN = "7mq3x9k2ta"
_HOSPITAL = ("Nemocnica Príkladov", "Example Hospital")


def _cite(doc_id: int, date: str, sk: str, en: str, *, unverified: bool = False) -> dict:
    """A citation of the scripted demo chat (the live stream's shape + an EN label)."""
    c = {"document_id": doc_id, "page": 1, "label": sk, "label_en": en, "date": date}
    if unverified:
        c["unverified"] = True
    return c


_LAB = ("Laboratórny výsledok", "Lab report")
_BLOOD = ("Krvný obraz", "Blood count")
_CLINIC = ("Správa z onkologickej ambulancie", "Oncology clinic report")

# #1024: the scripted demo chat. Each entry is one suggested question (SK +
# EN), its pre-written answer and the citations into the demo's own invented
# documents (ids of ``_EXTRA`` and of the showcase documents that
# ``server._demo_payload`` builds). ``status`` names the chat tools the real
# core would read, so the simulated stream shows the same status lines. The
# page streams the answer itself in small chunks; nothing is ever sent (no
# model, no request but /api/demo-data). Everything is invented, dated 2027.
CHAT_SCRIPT = [
    {
        "q": "Aká je posledná hodnota HGB?",
        "q_en": "What is the latest HGB value?",
        "status": ["fact_series"],
        "text": (
            "Posledná hodnota HGB (hemoglobín) je 127 g/L z odberu 13. 4. 2027. "
            "Laboratórium pri nej uvádza referenčný rozsah 120–160 g/L, takže je v rozsahu. "
            "Deň predtým, 12. 4. 2027, bola 129 g/L."
        ),
        "text_en": (
            "The latest HGB (haemoglobin) value is 127 g/L from the sample of 13 Apr 2027. "
            "The lab prints a reference range of 120–160 g/L next to it, so it is within range. "
            "The day before, on 12 Apr 2027, it was 129 g/L."
        ),
        "citations": [_cite(11, "2027-04-13", *_BLOOD), _cite(10, "2027-04-12", *_LAB)],
    },
    {
        "q": "Ako sa menil PLT v čase?",
        "q_en": "How has PLT changed over time?",
        "status": ["fact_catalog", "fact_series"],
        "text": (
            "Trombocyty (PLT) v ×10⁹/L: 262 (12. 1. 2027), 198 (9. 2. 2027), 219 (9. 3. 2027), "
            "248 (15. 3. 2027), 236 (12. 4. 2027) a 241 (13. 4. 2027). Vo februári klesli, "
            "potom stúpli. Všetky hodnoty sú v rozsahu 150–400, ktorý uvádza laboratórium."
        ),
        "text_en": (
            "Platelets (PLT) in ×10⁹/L: 262 (12 Jan 2027), 198 (9 Feb 2027), 219 (9 Mar 2027), "
            "248 (15 Mar 2027), 236 (12 Apr 2027) and 241 (13 Apr 2027). They dipped in February "
            "and then rose again. Every value is within the lab's printed range of 150–400."
        ),
        "citations": [
            _cite(1, "2027-01-14", *_LAB),
            _cite(2, "2027-02-11", *_LAB),
            _cite(3, "2027-03-10", *_LAB),
            _cite(4, "2027-03-17", *_LAB),
            _cite(10, "2027-04-12", *_LAB),
            _cite(11, "2027-04-13", *_BLOOD),
        ],
    },
    {
        "q": "Čo bolo v poslednej správe?",
        "q_en": "What did the last report say?",
        "status": ["search_documents", "document_detail"],
        "text": (
            "Posledná správa je z onkologickej ambulancie z 2. 4. 2027: liečbu znáša dobre, "
            "bez nových ťažkostí; krvný obraz z 15. 3. 2027 nebráni ďalšiemu cyklu. "
            "Odporúčanie: pokračovať podľa plánu, kontrola o 3 týždne. Neskoršia rukou písaná "
            "poznámka z 9. 4. 2027 ešte čaká na kontrolu, preto je označená ako neoverená."
        ),
        "text_en": (
            "The last report is from the oncology clinic on 2 Apr 2027: treatment is well "
            "tolerated, no new complaints; the blood count of 15 Mar 2027 allows the next cycle. "
            "Plan: continue as planned, follow-up in 3 weeks. A later handwritten note of "
            "9 Apr 2027 is still waiting for review, so it is marked unverified."
        ),
        "citations": [
            _cite(6, "2027-04-02", *_CLINIC),
            _cite(12, "2027-04-09", "Poznámka z kontroly", "Note from a visit", unverified=True),
        ],
    },
    {
        "q": "Ktoré dokumenty sú z Nemocnice Príkladov?",
        "q_en": "Which documents are from Example Hospital?",
        "status": ["search_documents"],
        "text": (
            "Z Nemocnice Príkladov je pomenovaných 10 dokumentov: histológia (15. 1. 2027), "
            "prepúšťacia správa (28. 1. 2027), CT brucha a malej panvy (20. 2. 2027), "
            "správa z onkologickej ambulancie (2. 4. 2027), recept (6. 4. 2027) a päť "
            "laboratórnych výsledkov (14. 1., 11. 2., 10. 3., 17. 3. a 13. 4. 2027). Dva ďalšie "
            "(sken z 12. 4. a poznámka z 9. 4. 2027) ešte nemajú určené zariadenie."
        ),
        "text_en": (
            "10 named documents are from Example Hospital: histology (15 Jan 2027), a discharge "
            "summary (28 Jan 2027), a CT of abdomen and pelvis (20 Feb 2027), an oncology clinic "
            "report (2 Apr 2027), a prescription (6 Apr 2027) and five lab reports (14 Jan, "
            "11 Feb, 10 Mar, 17 Mar and 13 Apr 2027). Two more (a scan of 12 Apr and a note of "
            "9 Apr 2027) have no institution yet."
        ),
        "citations": [
            _cite(8, "2027-01-15", "Histologické vyšetrenie", "Histology report"),
            _cite(7, "2027-01-28", "Prepúšťacia správa", "Discharge summary"),
            _cite(5, "2027-02-20", "CT brucha a malej panvy", "CT of abdomen and pelvis"),
            _cite(6, "2027-04-02", *_CLINIC),
            _cite(9, "2027-04-06", "Lekársky predpis", "Prescription"),
        ],
    },
    {
        "q": "Kedy je najbližší plánovaný termín?",
        "q_en": "When is the next planned date?",
        "status": ["timeline", "document_detail"],
        "text": (
            "Presný dátum ďalšej návštevy v dokumentoch nie je. Správa z 2. 4. 2027 odporúča "
            "kontrolu o 3 týždne, teda približne okolo 23. 4. 2027. Termín si overte v ambulancii."
        ),
        "text_en": (
            "The records hold no exact date for the next visit. The report of 2 Apr 2027 advises "
            "a follow-up in 3 weeks, so around 23 Apr 2027. Please confirm the date with the "
            "clinic."
        ),
        "citations": [_cite(6, "2027-04-02", *_CLINIC)],
    },
    {
        "q": "Aká je hodnota vitamínu D?",
        "q_en": "What is the vitamin D level?",
        "status": ["fact_catalog"],
        "text": (
            "Vitamín D sa v dokumentoch tejto pacientky nenachádza: žiadny z laboratórnych "
            "výsledkov ho neuvádza. Ak ho lekár meral, pridajte výsledok a odpoveď sa bude "
            "opierať oň."
        ),
        "text_en": (
            "Vitamin D is not in this patient's records: none of the lab reports lists it. "
            "If a doctor measured it, add the result and the answer will rely on it."
        ),
        "citations": [],
    },
    {
        # #1353: the invented exercise program (the exercise_program demo twin:
        # dead bug, bird dog, banded side step from the visit of 11 Feb 2027,
        # source = the invented discharge summary, id 7)
        "q": "Aké cviky mám robiť a koľko opakovaní?",
        "q_en": "Which exercises should I do, and how many repetitions?",
        "status": ["exercise_program"],
        "text": (
            "Podľa terapeuta z návštevy 11. 2. 2027 [doc 7]:\n"
            "- Stred tela: chrobák (dead bug), 3 série po 10 opakovaní na každú stranu, "
            "výdrž 3 sekundy, 3-krát týždenne (neoverené).\n"
            "- Stred tela: bird dog, 2 série po 8 opakovaní na každú stranu, výdrž "
            "5 sekúnd, 3-krát týždenne.\n"
            "- Bedro: krok do strany s gumou (monster walk), 2 série po 10 krokov, každý "
            "druhý deň (neoverené).\n"
            "Neoverené položky pochádzajú z prepisu reči a zatiaľ ich nikto neskontroloval; "
            "pri pochybnosti sa opýtajte terapeuta."
        ),
        "text_en": (
            "As the therapist said at the visit of 11 Feb 2027 [doc 7]:\n"
            "- Core: dead bug, 3 sets of 10 repetitions per side, hold 3 seconds, "
            "3 times a week (unverified).\n"
            "- Core: bird dog, 2 sets of 8 repetitions per side, hold 5 seconds, "
            "3 times a week.\n"
            "- Hip: banded side step (monster walk), 2 sets of 10 steps, every other day "
            "(unverified).\n"
            "Unverified items come from speech to text and nobody has checked them yet; "
            "ask the therapist about any doubt."
        ),
        "citations": [
            _cite(7, "2027-02-11", "Prepúšťacia správa", "Discharge summary", unverified=True)
        ],
    },
]
# Free text typed in the demo gets this one fixed answer (the demo has no model).
CHAT_FREE_TEXT = {
    "text": (
        "V skutočnej aplikácii na túto otázku odpovedá lokálny model na našom serveri "
        "z vašich dokumentov. Táto ukážka má pripravené odpovede len na navrhnuté otázky."
    ),
    "text_en": (
        "In the real app the local model on our server answers this from your documents. "
        "This demo has pre-written answers to the suggested questions only."
    ),
}
# #1023: the suggested questions, the same shape as GET /api/chat/suggestions.
CHAT_SUGGESTIONS = [{"sk": e["q"], "en": e["q_en"]} for e in CHAT_SCRIPT]
_FILE_TOKENS = ("JanaTestova_NemPrikladov", "JaneDoe_ExampleHospital")
# #1022: two invented saved conversations replaying scripted answers (same
# shapes as the routes; the demo never stores, deletes or restores anything).
DEMO_CONVERSATION_ID = "00000000-0000-4000-8000-00000000d1a1"
DEMO_CONVERSATION_ID_2 = "00000000-0000-4000-8000-00000000d1a2"
# (conversation id, index into CHAT_SCRIPT, asked at, answered at)
_DEMO_CONVERSATIONS = [
    (DEMO_CONVERSATION_ID, 0, "2027-04-14T09:11:40Z", "2027-04-14T09:12:00Z"),
    (DEMO_CONVERSATION_ID_2, 2, "2027-04-05T18:30:10Z", "2027-04-05T18:30:40Z"),
]


# #1049: the invented trace every demo answer opens under "Show trace" (the
# shape of GET /api/chat/trace; invented values, dates in 2027, no real data).
DEMO_TRACE_ID = "00000000-0000-4000-8000-00000000d1ce"


def _demo_trace() -> dict:
    return {
        "trace_id": DEMO_TRACE_ID,
        "created_at": "2027-04-14T09:12:00Z",
        "trace": {
            "version": 1,
            "trace_id": DEMO_TRACE_ID,
            "route": "router:labs_latest",
            "result": "answered",
            "not_found_reason": None,
            "citations": [{"kind": "document", "document_id": 11, "page": 1}],
            "doc_ids": [10, 11],
            "error": None,
            "exception": None,
            "grounding": {
                "checked": 3,
                "ungrounded": 0,
                "pruned": 0,
                "regenerated": 0,
                "replaced": 0,
                "computed_allowed": 0,
            },
            "model": "demo-local-model",
            "answer_lang": "sk",
            "seconds": 4.2,
            "steps": [
                {
                    "kind": "route",
                    "t": 0.1,
                    "route": "router:labs_latest",
                    "intent": "labs_latest",
                    "calls": [{"name": "fact_series", "args": {"codes": '["HGB"]'}}],
                },
                {
                    "kind": "tool",
                    "t": 0.3,
                    "name": "fact_series",
                    "args": {"codes": '["HGB"]'},
                    "ok": True,
                    "error": None,
                    "result_bytes": 812,
                    "truncated": False,
                    "seconds": 0.1,
                },
                {
                    "kind": "model",
                    "t": 4.0,
                    "purpose": "router_answer",
                    "max_tokens": 800,
                    "prompt_bytes": 2400,
                    "outcome": "ok",
                    "finish_reason": "stop",
                    "prompt_tokens": 610,
                    "completion_tokens": 42,
                    "seconds": 3.7,
                    "lane_wait_s": 0.0,
                    "reply": "Posledná hodnota HGB je 127 g/L z odberu 13. 4. 2027.",
                },
                {
                    "kind": "grounding",
                    "t": 4.1,
                    "attempt": 1,
                    "ok": True,
                    "checked": 3,
                    "ungrounded": [],
                },
            ],
        },
    }


def _chat_demo() -> dict:
    convs: list[dict] = []
    turns: dict[str, dict] = {}
    for cid, idx, asked, answered in _DEMO_CONVERSATIONS:
        entry = CHAT_SCRIPT[idx]
        convs.append(
            {
                "conversation_id": cid,
                "title": entry["q"],
                "title_en": entry["q_en"],
                "last_at": answered,
                "turns": 2,
            }
        )
        turns[cid] = {
            "turns": [
                {
                    "role": "user",
                    "text": entry["q"],
                    "text_en": entry["q_en"],
                    "citations": [],
                    "created_at": asked,
                },
                {
                    "role": "assistant",
                    "text": entry["text"],
                    "text_en": entry["text_en"],
                    # the stored shape: document ids + pages only
                    "citations": [
                        {"document_id": c["document_id"], "page": c["page"]}
                        for c in entry["citations"]
                    ],
                    "created_at": answered,
                },
            ]
        }
    convs.sort(key=lambda c: c["last_at"], reverse=True)
    retention = {"history_available": True, "trash_after_days": 90, "purge_after_trash_days": 30}
    for conv in turns.values():  # #1049: each saved answer shows the invented trace
        conv["turns"][-1]["trace_id"] = DEMO_TRACE_ID
    return {
        "chat_trace": _demo_trace(),
        "chat_conversations": {"conversations": convs, **retention},
        "chat_conversations_trash": {"conversations": [], **retention},
        "chat_conversation_turns": turns,
        # #1024: the scripted engine's data, answers in the order of the suggestions
        "chat_script": {
            "answers": [
                {k: e[k] for k in ("status", "text", "text_en", "citations")} for e in CHAT_SCRIPT
            ],
            "free_text": CHAT_FREE_TEXT,
        },
    }


def _line_text(line: dict, en: bool) -> str:
    cells = line.get("cells_en" if en else "cells") or line.get("cells")
    if cells:
        return "    ".join(str(c) for c in cells)
    return str((line.get("text_en") if en else None) or line.get("text") or "")


def _page_texts(doc: dict) -> list[tuple[str, str]]:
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


def _name(date: str, slug: str, en: bool = False) -> str:
    return f"{date.replace('-', '')}_{_FILE_TOKENS[1 if en else 0]}_{slug}.pdf"


# #921: a curated folder names its files by the README standard with hyphens
# (``curated.naming``: date-Patient-Institution-Type-Doctor-Department[-Subject]),
# so the dashboard demo shows its "named" rows that way. The legacy underscore
# names stay the source (the landing and /demo/assistant still use them).
_LEGACY_NAME = re.compile(
    r"^(?P<date>\d{8})_(?P<patient>[A-Za-z]+)_(?P<inst>[A-Za-z]+)_(?P<cat>[A-Za-z]+)"
    r"_(?P<desc>[A-Za-z0-9]+)\.(?P<ext>[a-z0-9]+)$"
)
_README_TYPE = {"CT": "Imaging", "DischargeSummary": "Discharge"}
_DOCTOR = "Hruskova"  # invented surname, the same in both languages
_DEPARTMENT = {  # README DocumentType -> (sk, en) department token
    "Labs": ("Biochemia", "Biochemistry"),
    "Imaging": ("Radiologia", "Radiology"),
    "Pathology": ("Patologia", "Pathology"),
    "Discharge": ("Chirurgia", "Surgery"),
}


def _standard_name(name: str, en: bool) -> str:
    """The README-standard form of a demo name; any other name is returned as is."""
    from oncofiles.curated.naming import NameFields, build_filename

    m = _LEGACY_NAME.match(name or "")
    if not m:
        return name
    doc_type = _README_TYPE.get(m["cat"], m["cat"])
    dept = _DEPARTMENT.get(doc_type, ("Onkologia", "Oncology"))[1 if en else 0]
    fields = NameFields(
        date=m["date"],
        patient=m["patient"],
        institution=m["inst"],
        doc_type=doc_type,
        doctor=_DOCTOR,
        hospital=dept,
        subject=m["desc"],
    )
    return build_filename(fields, m["ext"])


# Documents that exist only in the dashboard demo, so that every state is on
# show: (id, document date, uploaded at, category, file name sk, file name en,
# summary sk, summary en, [(page sk, page en)], named, filed, attention).
_EXTRA = [
    (
        7,
        "2027-01-28",
        "2027-01-30T09:14:00",
        "discharge_summary",
        _name("2027-01-28", "DischargeSummary_Surgery"),
        _name("2027-01-28", "DischargeSummary_Surgery", en=True),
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
        _name("2027-01-15", "Pathology_Biopsy"),
        _name("2027-01-15", "Pathology_Biopsy", en=True),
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
        _name("2027-04-06", "Prescription_Antiemetic"),
        _name("2027-04-06", "Prescription_Antiemetic", en=True),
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

# How the preview of a demo-only document is drawn, when not as a printed page:
# (style, title sk, title en). The sk/en titles name a page whose text has none.
_PICTURE = {
    10: ("scan", "Laboratórny výsledok", "Lab report"),
    11: ("printout_photo", "", ""),
    12: ("note_photo", "", ""),
}

# A photo the caregiver just added, still waiting in the inbox (the shape of
# one entry of ``tools.curated.inbox_snapshot``; invented id and time).
_INBOX = [
    {
        "id": "demo-inbox-1",
        "name": "IMG_2291.jpg",
        "size": 2_310_000,
        "mime": "image/jpeg",
        "modified": "2027-04-14T07:58:00",
        "review": False,
    }
]

# Upload times of the six showcase documents (ids 1–6), a day or two after the
# document date, as if the caregiver scanned them once back home.
_SHOWCASE_UPLOADED = {
    1: "T08:05:00",
    2: "T08:12:00",
    3: "T17:26:00",
    4: "T09:40:00",
    5: "T10:15:00",
    6: "T16:03:00",
}


def _plus_days(iso_date: str, days: int) -> str:
    from datetime import date, timedelta

    y, m, d = (int(x) for x in iso_date.split("-"))
    return (date(y, m, d) + timedelta(days=days)).isoformat()


def _row(
    doc_id, date, uploaded_at, category, name, name_en, *, has_text, named, filed, attention
) -> dict:
    stage = stage_of(extracted=has_text, named=named, filed=filed, attention=attention)
    return {
        "id": doc_id,
        "filename": _standard_name(name, en=False),
        "filename_en": _standard_name(name_en, en=True),
        "category": category,
        "date": date,
        "institution": _HOSPITAL[0] if named else None,
        "institution_en": _HOSPITAL[1] if named else None,
        "gdrive_id": None,
        "uploaded_at": uploaded_at,
        "has_ocr": has_text,
        "has_ai": False,
        "has_metadata": has_text,
        "has_date": date is not None,
        "has_institution": named,
        "is_synced": filed,
        "is_standard_name": named,
        "fully_complete": False,
        "curated": True,
        "attention_reason": attention,
        "review_reasons": [],  # #919: codes; the demo shows the generic help text
        **stage,
    }


def _detail(row: dict, summary: tuple[str, str], pages: list[tuple[str, str]]) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "filename_en": row["filename_en"],
        "gdrive_id": "",
        "gdrive_url": "",
        "preview_url": "",
        "category": row["category"],
        "document_date": row["date"] or "",
        "institution": row["institution"] or "",
        "institution_en": row["institution_en"] or "",
        "ai_summary": summary[0],
        "ai_summary_en": summary[1],
        "ai_tags": [],
        "structured_metadata": {},
        "pages": [
            {"page_number": n, "text": sk, "text_en": en, "char_count": len(sk)}
            for n, (sk, en) in enumerate(pages, 1)
        ],
    }


def _quarantine_previews() -> dict[str, dict]:
    """Invented page drawings for the demo's quarantine tiles (#976)."""
    pages = {
        "1:0": {
            "style": "printed",
            "category": "labs",
            "title": "Výsledky laboratórnych vyšetrení",
            "title_en": "Laboratory results",
            "text": "Hemoglobín  131 g/l  120 - 160\nLeukocyty  6,1 10^9/l  4,0 - 10,0",
            "text_en": "Haemoglobin  131 g/l  120 - 160\nLeukocytes  6.1 10^9/l  4.0 - 10.0",
        },
        "2:0": {
            "style": "scan",
            "category": "other",
            "title": "Faktúra",
            "title_en": "Invoice",
            "text": "Faktúra č. 2027-0042\nSuma  12,00 EUR",
            "text_en": "Invoice no. 2027-0042\nTotal  12.00 EUR",
        },
    }
    out: dict[str, dict] = {}
    for key, doc in pages.items():
        sk = demo_thumbnails.data_uri(demo_thumbnails.picture(doc, en=False))
        en = demo_thumbnails.data_uri(demo_thumbnails.picture(doc, en=True))
        out[key] = {"src": sk} if en == sk else {"src": sk, "src_en": en}
    return out


def _chat_monitor_demo() -> dict:
    """An invented #1026 chat monitoring view (same shape as ``chat.monitor.overview``)."""
    days = {f"2031-03-{d:02d}": {"total": n, "answered": n - 1, "not_found": 1, "refused": 0,
                                 "error": 0, "cancelled": 0}
            for d, n in zip(range(4, 11), (3, 5, 2, 6, 4, 7, 5), strict=True)}  # fmt: skip
    return {
        "source": "memory",
        "since": "2031-03-04T06:00:00+00:00",
        "turns_today": 5,
        "turns_by_day": days,
        "totals": {
            "total": 32,
            "answered": 25,
            "not_found": 7,
            "refused": 0,
            "error": 0,
            "cancelled": 0,
        },  # fmt: skip
        "refusals": 0,
        "channels": {"dashboard": 32},
        "grounding": {
            "turns_replaced": 1,
            "turns_regenerated": 2,
            "turns_pruned": 3,
            "regenerated": 2,
            "pruned": 3,
        },  # fmt: skip
        "not_found_reasons": {"grounding": 1, "no_data": 6},
        "errors": {},
        "seconds": {"samples": 32, "window": 200, "p50": 11.4, "p95": 27.9},
        "alerting": False,
        "alert": {
            "alerting": False,
            "codes": [],
            "window_turns": 32,
            "grounding_failures": 1,
            "share": 0.031,
            "threshold": 0.25,
            "min_sample": 10,
            "window_max_turns": 50,
            "window_s": 86400,
            "since": None,
        },  # fmt: skip
    }


def _adoption_demo() -> dict:
    """An invented #709 adoption view (same shape as ``adoption.overview``)."""
    return {
        "generated_at": "2031-03-10T09:00:00Z",
        "weeks": ["2031-W10", "2031-W11"],
        "since": "2031-03-03",
        "poll_tools_excluded": ["curated_reocr_status", "curated_folder_status"],
        "people_auth_methods": ["oauth", "patient_bearer"],
        "patients": [
            {
                "patient_id": PATIENT_ID,
                "slug": "jana-testova",
                "display_name": "Jana Testová",
                "created_at": "2031-02-20T08:00:00Z",
                "patient_type": "oncology",
                "trial": False,
                "weekly_active_days": [4, 1],
                "mcp_by_client": {"chatgpt": 3, "claude": 12},
                "chat_by_result": {"answered": 5, "not_found": 1},
                "usage": {"doc_detail_open": 7, "session": 4, "upload_file": 2},
                "funnel": {
                    "created_at": "2031-02-20T08:00:00Z",
                    "drive_connected_at": "2031-02-20T08:10:00Z",
                    "first_document_at": "2031-02-20T09:00:00Z",
                    "first_oauth_mcp_at": "2031-02-21T18:00:00Z",
                    "first_chat_at": "2031-02-23T19:00:00Z",
                    "active_week2": True,
                },
            }
        ],
        "totals": {
            "wau": 1,
            "mau": 1,
            "mcp_calls": 15,
            "mcp_errors": 0,
            "error_rate": 0.0,
            "top_tools": [{"tool": "search_documents", "calls": 9}],
            "chat_turns": 6,
            "active_patients_this_week": 1,
        },
    }


def _apple_health_demo() -> dict:
    """The demo twin of GET /api/apple-health (#1305): invented, dated 2027."""
    from oncofiles.apple_health import GROUPS

    return {
        "available": True,
        "enabled": True,
        "metrics": ["weight", "blood_pressure", "steps", "sleep"],
        "groups": list(GROUPS),
        "token": {
            "id": 1,
            "created_at": "2027-02-10T08:00:00Z",
            "last_used_at": "2027-02-14T07:05:00Z",
        },
        "last_import_at": "2027-02-14T07:05:00Z",
        "last_import": {
            "via": "push",
            "inserted": 4,
            "versioned": 1,
            "unchanged": 9,
            "kept_protected": 0,
            "skipped": {},
        },
        "import": None,
    }


def _gmail_labels_demo() -> dict:
    """The demo twin of GET /api/gmail/labels (#1318): invented user labels."""
    return {
        "labels": [
            {"id": "Label_demo_1", "name": "Zdravie"},
            {"id": "Label_demo_2", "name": "Rodina"},
            {"id": "Label_demo_3", "name": "Faktúry"},
        ],
        "selected": "Label_demo_1",
        "selected_missing": False,
        "import": {
            "initial_done_at": "2027-01-22T09:30:00Z",
            "last_ok_at": "2027-02-14T07:00:00Z",
            "messages_imported": 12,
            "files_filed": 9,
        },
    }


def _calendar_calendars_demo() -> dict:
    """The demo twin of GET /api/calendar/calendars (#1318): invented calendars."""
    chosen = "zdravie-demo@group.calendar.example.test"
    return {
        "enabled": True,
        "max_chosen": 20,
        "chosen": [
            {
                "id": chosen,
                "selected_at": "2027-01-22T09:15:00Z",
                "last_sync_at": "2027-02-14T07:10:00Z",
                "last_result": "ok",
            }
        ],
        "connected": True,
        "calendars": [
            {
                "id": "jana.demo@example.test",
                "name": "Jana (ukážka)",
                "primary": True,
                "access_role": "owner",
                "chosen": False,
            },
            {
                "id": chosen,
                "name": "Zdravie",
                "primary": False,
                "access_role": "owner",
                "chosen": True,
            },
        ],
        "chosen_not_listed": [],
    }


def _onboarding_demo() -> dict:
    """An invented #1172 checklist (same shape as ``GET /api/onboarding``):
    four of five steps done, Claude.ai connected, the first question next."""
    return {
        "steps": [
            {
                "code": "signed_in",
                "done": True,
                "first_at": "2027-01-19T15:10:00Z",
                "optional": False,
            },
            {
                "code": "documents_in",
                "done": True,
                "first_at": "2027-01-19T15:20:00Z",
                "optional": False,
                "drive_connected": True,
            },
            {
                "code": "first_ready",
                "done": True,
                "first_at": "2027-01-19T15:44:00Z",
                "optional": False,
            },
            {
                "code": "ai_connected",
                "done": True,
                "first_at": "2027-01-21T18:02:00Z",
                "optional": False,
                "ai_clients": ["claude"],
                "ai_clients_since": {"claude": "2027-01-21T18:02:00Z"},
            },
            {"code": "first_question", "done": False, "first_at": None, "optional": False},
            {"code": "signal_connected", "done": False, "first_at": None, "optional": True},
            {
                "code": "source_connected",
                "done": True,
                "first_at": "2027-01-22T09:15:00Z",
                "optional": True,
                "sources": ["gmail", "calendar"],
            },
        ],
        "next": "first_question",
        "done_count": 4,
        "total": 5,
        "trial": {"trial": False},
    }


# #1353: the invented exercise program. Source = the invented discharge summary
# (id 7, its follow-up visit; a one-page PDF, so the source is cited by page,
# never by a recording time). The free-text fields are the therapist's words in
# Slovak; demo rows also carry ``*_en`` twins (``EXERCISE_TWIN_KEYS``) that the
# card shows in English. Real rows stay as spoken and never have them.
_EXERCISE_SOURCE_DOC = 7
_EXERCISE_NOTE = (
    "Ukážka: vymyslený program. Oncofiles cviky ani dávky neodporúča.",
    "Demo: an invented program. Oncofiles does not recommend exercises or doses.",
)
EXERCISE_TWIN_KEYS = ("position_en", "equipment_en", "instructions_en", "mistakes_en")
_EXERCISE_ROWS: list[dict] = [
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


def _exercise_program_demo() -> dict:
    """The demo twin of GET /api/exercise-program (invented, 2027).

    Built here from the invented rows with the same rules the real answer uses
    (``exercises`` speakable / region / order, vocab labels, the demo's own
    dashboard links), without the store or ``source_refs.build``; a test keeps
    its shape equal to the real route's (``tests/test_1353_exercise_card.py``).
    """
    from oncofiles import exercises, source_refs, vocab
    from oncofiles.fact_labels import verification_label

    dose_keys = ("sets", "reps", "reps_per_side", "hold_s", "transition_s", "rest_s", "steps")
    defaults = {
        "body_region": None, "side": None, "position": None, "equipment": None,
        "sets": None, "reps": None, "reps_per_side": None, "steps": None, "hold_s": None,
        "transition_s": None, "rest_s": None, "frequency_text": None,
        "frequency_per_week": None, "instructions": [], "mistakes": [],
        "position_en": None, "equipment_en": None, "frequency_text_en": None,
        "instructions_en": [], "mistakes_en": [],
    }  # fmt: skip
    label = {lang: vocab.label("document_category", "discharge", lang) for lang in ("sk", "en")}
    items = []
    for n, raw in enumerate(_EXERCISE_ROWS):
        row = {**defaults, **raw, "prescribed_date": "2027-02-11"}
        region, region_source = exercises.effective_region(row)
        vlabel = verification_label(row["verification"], "demo")
        ref = {key: None for key in source_refs.SOURCE_KEYS}
        ref.update(
            document_id=_EXERCISE_SOURCE_DOC, label=label, category="discharge",
            page=1, date="2027-02-11", date_kind="event", date_precision="day",
            verification=row["verification"], verification_label=vlabel,
            dashboard_url=source_refs.dashboard_url(_EXERCISE_SOURCE_DOC, None, demo=True),
            offset_s=None,
        )  # fmt: skip
        side = row["side"]
        item = {
            "id": row["id"],
            "fhir_id": f"00000000-0000-4000-8000-00000000090{n + 1}",
            "version": 1,
            "exercise_code": row["exercise_code"],
            "name": {"sk": row["exercise_name_sk"], "en": row["exercise_name_en"]},
            "name_as_spoken": row["name_as_spoken"],
            "body_region": region,
            "body_region_source": region_source,
            "side": side,
            "side_label": (
                {lang: vocab.label("exercise_side", side, lang) for lang in ("sk", "en")}
                if side
                else None
            ),
            "position": row["position"],
            "equipment": row["equipment"],
            "dose": {k: row[k] for k in dose_keys},
            "frequency": {"text": row["frequency_text"], "per_week": row["frequency_per_week"]},
            "instructions": list(row["instructions"]),
            "mistakes": list(row["mistakes"]),
            "prescribed_date": row["prescribed_date"],
            "verification": row["verification"],
            "verification_label": vlabel,
            "unverified": row["verification"] == "unverified",
            "unverified_reasons": [],
            "source_ref": ref,
            "videos": [],
            "transcripts": [],
        }
        for key in EXERCISE_TWIN_KEYS:
            if row[key]:
                item[key] = list(row[key]) if isinstance(row[key], list) else row[key]
        if row["frequency_text_en"]:
            item["frequency"]["text_en"] = row["frequency_text_en"]
        speak = {**item, **item["dose"], "frequency_per_week": row["frequency_per_week"],
                 "frequency_text": row["frequency_text"]}  # fmt: skip
        speak_en = {**speak, "frequency_text": row["frequency_text_en"] or row["frequency_text"]}
        for key in ("position", "equipment", "instructions", "mistakes"):
            speak_en[key] = row[key + "_en"] or row[key]
        item["speakable"] = {
            "sk": exercises.speakable(speak, "sk"),
            "en": exercises.speakable(speak_en, "en"),
        }
        items.append((row, item))
    items.sort(key=lambda pair: exercises.item_order(pair[0]))
    groups: dict = {}
    for _, item in items:
        groups.setdefault(item["body_region"], []).append(item)
    shown = [item for _, item in items]
    return {
        "note": _EXERCISE_NOTE[1],
        "note_sk": _EXERCISE_NOTE[0],
        "body_region": None,
        "count": len(shown),
        "unverified_count": sum(1 for i in shown if i["unverified"]),
        "groups": [
            {
                "body_region": region,
                "label": {lang: vocab.label("body_region", region, lang) for lang in ("sk", "en")},
                "exercises": group,
            }
            for region, group in sorted(
                groups.items(), key=lambda kv: exercises.region_order(kv[0])
            )
        ],
    }


def build(showcase_documents: list[dict], version: str) -> dict:
    """The ``dashboard`` section of ``/api/demo-data``."""
    rows: list[dict] = []
    details: dict[str, dict] = {}
    pictures: list[dict] = []

    for doc in showcase_documents:
        pictures.append(
            {
                "id": doc["id"],
                "category": doc["category"],
                "title": doc.get("title_sk", ""),
                "title_en": doc.get("title_en", ""),
                "lines": (doc.get("pages") or [{}])[0].get("lines") or [],
            }
        )
        uploaded = _plus_days(doc["date"], 1) + _SHOWCASE_UPLOADED.get(doc["id"], "T09:00:00")
        row = _row(
            doc["id"],
            doc["date"],
            uploaded,
            doc["category"],
            doc["filename"],
            doc["filename_en"],
            has_text=True,
            named=True,
            filed=True,
            attention=None,
        )
        rows.append(row)
        details[str(doc["id"])] = _detail(
            row, (doc.get("title_sk", ""), doc.get("title_en", "")), _page_texts(doc)
        )

    for doc_id, date, up, cat, name, name_en, s_sk, s_en, pages, named, filed, attention in _EXTRA:
        row = _row(
            doc_id,
            date,
            up,
            cat,
            name,
            name_en,
            has_text=bool(pages),
            named=named,
            filed=filed,
            attention=attention,
        )
        rows.append(row)
        details[str(doc_id)] = _detail(row, (s_sk, s_en), pages)
        style, title_sk, title_en = _PICTURE.get(doc_id, ("printed", "", ""))
        pictures.append(
            {
                "id": doc_id,
                "category": cat,
                "style": style,
                "title": title_sk,
                "title_en": title_en,
                "text": pages[0][0] if pages else "",
                "text_en": pages[0][1] if pages else "",
            }
        )

    # Files still in the inbox: the same rows GET /api/documents builds from the
    # probe's snapshot (dashboard_inbox), so they have no detail entry.
    inbox_rows = dashboard_inbox.rows(_INBOX, set())
    rows.extend(inbox_rows)

    rows.sort(key=lambda r: r["uploaded_at"], reverse=True)
    ready = sum(1 for r in rows if r["stage"] == "ready")
    attention_n = sum(1 for r in rows if r["stage"] == "attention")
    summary = {
        "total": len(rows),
        "ready": ready,
        "attention": attention_n,
        "in_progress": len(rows) - ready - attention_n,
        "inbox": len(inbox_rows),
        "extracted": sum(1 for r in rows if r["steps"]["extracted"]),
        "named": sum(1 for r in rows if r["steps"]["named"]),
        "filed": sum(1 for r in rows if r["steps"]["filed"]),
        "with_ocr": sum(1 for r in rows if r["has_ocr"]),
        "with_ai": 0,
        "with_metadata": sum(1 for r in rows if r["has_metadata"]),
        "synced": sum(1 for r in rows if r["is_synced"]),
        "standard_named": sum(1 for r in rows if r["is_standard_name"]),
        "with_date": sum(1 for r in rows if r["has_date"]),
        "with_institution": sum(1 for r in rows if r["has_institution"]),
        "fully_complete": 0,
    }

    def run(
        at: str, trigger: str, documents: int, filed: int, review: int = 0, waiting: int = 0
    ) -> dict:
        return {
            "at": at,
            "kind": "curated_run",
            "status": "ok",
            "trigger": trigger,
            "duration_s": 60 * max(1, documents) * 4,
            "counts": {
                "documents": documents,
                "filed": filed,
                "review": review,
                "not_processed": waiting,
            },
        }

    return {
        "patients": {
            "own": [
                {
                    "patient_id": PATIENT_ID,
                    "slug": "jana-testova",
                    "display_name": "Jana Testová",
                    "display_name_en": "Jane Doe",
                    "diagnosis_summary": "vymyslená pacientka (ukážka)",
                    "diagnosis_summary_en": "invented patient (demo)",
                    "is_active": True,
                }
            ],
            "admin": [],
            "is_admin": False,
            # #1023: the demo shows the Chat section; sending only explains itself
            "chat_enabled": True,
        },
        # #1023: the demo twin of GET /api/chat/suggestions (invented questions)
        "chat_suggestions": {"suggestions": CHAT_SUGGESTIONS},
        # #1022: the demo twins of the saved conversations (invented)
        **_chat_demo(),
        # #709: the demo twin of GET /api/admin/adoption (invented counts)
        "adoption": _adoption_demo(),
        # #1026: the demo twin of GET /api/admin/chat (invented counts)
        "chat_monitor": _chat_monitor_demo(),
        "status": {
            "status": "ok",
            "version": version,
            "documents": len(rows),
            "google_services": {
                "drive": True,
                "gmail": False,
                "calendar": False,
                "folder_id": None,
                "folder_name": "Zdravie – Jana (ukážka)",
                "folder_name_en": "Health – Jane (demo)",
                "owner_email": "jana.testova@example.com",
            },
            "service_sync_times": {},
        },
        "documents": {
            "filter": "all",
            "matched": len(rows),
            "returned": len(rows),
            "offset": 0,
            "limit": 2000,
            "summary": summary,
            "documents": rows,
        },
        "details": details,
        # #950: the demo twin of GET /api/inbound-address (an invented address
        # with an invented Gmail-style prefix; rotating it is blocked in the demo).
        "inbound_address": {
            "enabled": True,
            "address": f"jana.example-{DEMO_INBOUND_TOKEN}@{INBOUND_DOMAIN}",
            "domain": INBOUND_DOMAIN,
            "version": 1,
            "created_at": "2027-01-19T15:20:00Z",
            "terms_url": TERMS_URL,
        },
        # #950 phase 2: the demo twin of GET /api/trial-status (the demo
        # patient did not start through welcome@, so no trial lines).
        "trial_status": {"trial": False},
        # #1172: the demo twin of GET /api/onboarding (invented progress: four
        # of five steps done, Claude.ai connected, the first question next)
        "onboarding": _onboarding_demo(),
        # #1305: the demo twin of GET /api/apple-health (invented state, never
        # a token; token, settings, disconnect and upload only explain themselves)
        "apple_health": _apple_health_demo(),
        # #1353: the demo twin of GET /api/exercise-program (an invented
        # program; confirming and correcting only explain themselves, reading
        # aloud works: it is local to the browser)
        "exercise_program": _exercise_program_demo(),
        # #1318: the demo twins of the data sources card (invented labels and
        # calendars; connecting, saving and stopping only explain themselves)
        "gmail_labels": _gmail_labels_demo(),
        "calendar_calendars": _calendar_calendars_demo(),
        # #1173 slice B: the demo twin of GET /api/public-links (one invented
        # link, never a token; creating and revoking only explain themselves)
        "public_links": {
            "enabled": True,
            "expiry_days": [7, 30, 90],
            "default_expiry_days": 7,
            "links": [
                {
                    "id": 1,
                    "label": "onkológ (ukážka)",
                    "status": "active",
                    "created_at": "2027-02-11T09:00:00Z",
                    "expires_at": "2027-02-18T09:00:00Z",
                    "revoked_at": None,
                    "last_used_at": "2027-02-12T16:20:00Z",
                    "view_count": 3,
                }
            ],
        },
        # #1173: the demo twin of GET /api/members (two invented people with
        # access; inviting, resending and revoking only explain themselves).
        "members": {
            "enabled": True,
            "roles": ["viewer"],
            "invite_ttl_days": 14,
            "access_ttl_days": 365,
            "members": [
                {
                    "id": 2,
                    "email": "dr.priklad@example.com",
                    "role": "viewer",
                    "status": "sent",
                    "invited_at": "2027-02-10T08:00:00Z",
                    "expires_at": "2027-02-24T08:00:00Z",
                    "accepted_at": None,
                    "access_expires_at": None,
                    "allow_ai_connector": False,
                    "last_used_at": None,
                    "resent_at": None,
                    "revoked_at": None,
                },
                {
                    "id": 1,
                    "email": "peter.vzor@example.com",
                    "role": "viewer",
                    "status": "accepted",
                    "invited_at": "2027-01-21T18:30:00Z",
                    "expires_at": "2027-02-04T18:30:00Z",
                    "accepted_at": "2027-01-22T07:12:00Z",
                    "access_expires_at": "2028-01-22T07:12:00Z",
                    "allow_ai_connector": True,
                    "last_used_at": "2027-02-08T19:40:00Z",
                    "resent_at": None,
                    "revoked_at": None,
                },
            ],
        },
        # #950 quarantine: the demo twin of GET /api/inbound-quarantine (one
        # invented item; approving or rejecting only explains itself).
        "inbound_quarantine": {
            "enabled": True,
            "read_only": False,
            "pending": 1,
            "items": [
                {
                    "id": 1,
                    "sender": "ambulancia@example.test",
                    "received_at": "2027-04-14T08:12:00Z",
                    "reason": "unknown_sender",
                    "files": [
                        {
                            "name": "vysledky_2027-04-13.pdf",
                            "type": "PDF",
                            "size": 184320,
                            "preview": True,
                        },
                    ],
                    "total_bytes": 184320,
                    "filed_count": 0,
                    # #976: the mail's text (invented), shown as plain text
                    "body_text": (
                        "Dobrý deň,\n\nv prílohe posielame výsledky odberu z 13. 4. 2027. "
                        "Kontrola je naplánovaná o dva týždne.\n\nS pozdravom\n"
                        "Ambulancia (vymyslený príklad)"
                    ),
                    "body_text_en": (
                        "Hello,\n\nplease find attached the results of the sample taken on "
                        "13 April 2027. The check-up is planned in two weeks.\n\nKind regards\n"
                        "The clinic (an invented example)"
                    ),
                }
            ],
            # the trash ("Kôš"): a rejected item still restorable (invented)
            "trash": [
                {
                    "id": 2,
                    "sender": "neznamy@example.test",
                    "received_at": "2027-04-09T17:40:00Z",
                    "reason": "unknown_sender",
                    "files": [
                        {"name": "faktura_2027.pdf", "type": "PDF", "size": 51200, "preview": True}
                    ],
                    "total_bytes": 51200,
                    "filed_count": 0,
                    "state": "rejected",
                    "days_left": 25,
                    "body_text": "Faktúra v prílohe. (vymyslený príklad)",
                    "body_text_en": "Invoice attached. (an invented example)",
                }
            ],
        },
        # #976: the demo twin of GET /api/inbound-quarantine/preview, keyed
        # "<item_id>:<n>" (invented drawings; the real route answers a JPEG)
        "inbound_quarantine_previews": _quarantine_previews(),
        "thumbnails": demo_thumbnails.build(pictures),
        "activity": {
            "events": [
                run("2027-04-13T19:05:00", "auto", 1, 0, waiting=1),
                run("2027-04-10T12:44:00", "auto", 1, 0, review=1),
                run("2027-04-07T08:52:00", "auto", 2, 2),
                {
                    "at": "2027-04-05T10:15:00",
                    "kind": "text_reread",
                    "status": "ok",
                    "trigger": "reocr",
                    "duration_s": 2400,
                    "counts": {"rewritten": 3, "kept": 1},
                },
                run("2027-04-03T01:00:00", "nightly", 0, 0),
                run("2027-03-18T08:31:00", "auto", 1, 1),
                run("2027-03-02T17:50:00", "auto", 1, 1),
                run("2027-02-21T10:36:00", "auto", 2, 2),
                run("2027-01-30T09:41:00", "auto", 1, 1),
                run("2027-01-19T15:20:00", "auto", 1, 1),
            ],
            "pending": {"inbox": 1},
        },
    }
