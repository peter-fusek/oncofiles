"""Visit transcripts as a curated DocumentType (maintainer decisions 2026-12-02).

Synthetic data only: invented speakers, text, values and dates (2031+), built
from the constants below.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oncofiles import config, source_refs, vocab
from oncofiles.chat import core
from oncofiles.curated import indexer, review_codes, transcript, verifier
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.contract import parse_contract
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.curated.naming import iso_of
from oncofiles.curated.runner import RunOptions, run_curated
from oncofiles.filename_parser import _TOKEN_TO_CATEGORY, CATEGORY_FILENAME_TOKENS
from oncofiles.gdrive_folders import (
    ALL_FOLDERS,
    _folders_for_patient_type,
    bilingual_name,
    en_key_from_folder_name,
)
from oncofiles.models import DocumentCategory
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import INBOX, LABS, REPORT, FakeDrive, fake_extract
from tests.test_llm_extract import cand, check

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
README = (Path(__file__).parent / "fixtures" / "curated" / "README_oncology.md").read_text()
FOLDER = "transcript — prepisy návštev"
README_T = README.replace(
    "| `other — ostatné` |",
    f"| `{FOLDER}` | `Transcript` | Visit transcripts |\n| `other — ostatné` |",
)


@pytest.fixture(autouse=True)
def _no_file_day_fallback(monkeypatch):
    """These tests pin the rules before the last-resort file day (2026-12-17);
    ``tests/test_transcript_date_stamp_file_day.py`` covers that rule."""
    from oncofiles import config as _config

    monkeypatch.setattr(_config, "TRANSCRIPT_FILE_DAY", False)


YEAR, MONTH, DAY = 2031, 12, 2
VISIT = date(YEAR, MONTH, DAY)
VISIT_ISO = VISIT.isoformat()
VISIT_COMPACT = VISIT_ISO.replace("-", "")
OTHER_ISO = date(YEAR, MONTH, DAY + 1).isoformat()
NOW = datetime(YEAR + 1, 1, 15, 6, 30, tzinfo=UTC)
TODAY = NOW.date()
FILED = f"{VISIT_COMPACT}-JanaNovakova-NOU-Transcript-Kovacova-Unknown.txt"
STAMPS = ("00:00:00", "00:00:12", "00:01:05")
PAGES = (FIRST_PAGE := 1, FIRST_PAGE + 1)
# The institution and the doctor are SAID (N3: a README token nobody said is Unknown).
TALK = (
    "Dobrý deň, ako sa cítite?",
    "Lepšie, ďakujem.",
    "Kontrola znova o mesiac, tu na NOU, doktorka Kováčová.",
)


def talk(stamps=("00:00:00", "00:00:12", "00:01:05"), *, first: str | None = None) -> str:
    lines = [first, ""] if first else []
    for i, (stamp, said) in enumerate(zip(stamps, TALK, strict=False)):
        lines += [f"Speaker {i % 2 + 1} {stamp}", said, ""]
    return "\n".join(lines)


def contract(text: str = README_T):
    return parse_contract(text)


# ── detection ───────────────────────────────────────────────────────────


def test_speaker_and_bracket_transcripts_are_detected():
    assert transcript.is_transcript("navsteva.txt", talk())
    assert transcript.is_transcript("navsteva.md", talk(("0:00", "0:12", "1:05")))
    stamps = ("00:00", "00:31", "02:10")
    brackets = "\n".join(f"[{s}] {said}" for s, said in zip(stamps, TALK, strict=True))
    assert transcript.is_transcript("export.txt", brackets)
    crlf = chr(0xFEFF) + talk().replace("\n", "\r\n")  # a Windows export with a BOM
    assert transcript.is_transcript("export.TXT", crlf)
    # time first, then the speaker (another app's export)
    time_first = "\n".join(
        f"{s} Speaker {i % 2 + 1}\n{said}\n"
        for i, (s, said) in enumerate(zip(STAMPS, TALK, strict=True))
    )
    assert transcript.is_transcript("export.txt", time_first)
    assert transcript.markers(time_first) == transcript.markers(talk())


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("poznamky.txt", "Otázky na lekára:\n- dávkovanie\n- kontrola o mesiac\n"),  # a note
        ("navsteva.txt", talk(("00:00:00", "00:00:12"))),  # two markers only
        ("navsteva.txt", talk(("00:01:05", "00:00:12", "00:01:30"))),  # goes back in time
        ("lieky.txt", "[08:00] tableta\n[12:00] tableta\n[20:00] tableta\n"),  # clock times
        ("navsteva.pdf", talk()),  # not a text source
        ("navsteva.csv", talk()),  # a table export, not a note
        ("navsteva.txt", "\n".join(f"Speaker 1 {s} text" for s in STAMPS)),  # text on it
        ("navsteva.txt", "\n".join(f"{s} Speaker 1 text" for s in STAMPS)),  # same, time first
        ("lieky.txt", "07:10 kvapky\n13:40 kvapky\n21:05 kvapky\n"),  # clock times, no speaker
    ],
)
def test_other_texts_are_not_transcripts(name, text):
    assert not transcript.is_transcript(name, text)


# ── date: file name or first line only ──────────────────────────────────


def test_date_from_the_file_name_compact_or_dashed():
    assert transcript.transcript_date(f"nahravka {VISIT_COMPACT}.txt", talk()) == (VISIT_ISO, None)
    assert transcript.transcript_date(f"{VISIT_ISO} navsteva.txt", talk()) == (VISIT_ISO, None)


@pytest.mark.parametrize(
    "first",
    [
        f"Dátum: {DAY}. {MONTH}. {YEAR}",
        f"Date: {VISIT_ISO}",
        f"Návšteva {DAY:02d}.{MONTH:02d}.{YEAR}",
        f"Návšteva {DAY}.{MONTH}.{YEAR}",
    ],
)
def test_date_from_the_first_non_empty_line(first):
    text = "\n\n" + talk(first=first)
    assert transcript.transcript_date("navsteva.txt", text) == (VISIT_ISO, None)


def test_no_usable_date_keeps_it_for_review():
    cases = [
        ("navsteva.txt", talk()),  # nothing
        (f"navsteva {VISIT_COMPACT} {OTHER_ISO}.txt", talk()),  # two dates in the name
        ("navsteva.txt", talk(first=f"{VISIT_ISO} a {OTHER_ISO}")),  # two on the line
        (f"{VISIT_COMPACT}.txt", talk(first=f"Dátum: {OTHER_ISO}")),  # they disagree
        (f"{YEAR}1302.txt", talk()),  # no such day
        ("navsteva.txt", talk(first=f"Dátum: {DAY:02d}.{MONTH:02d}.{YEAR % 100:02d}")),  # yy
        ("navsteva.txt", talk() + f"\nDátum: {VISIT_ISO}\n"),  # not on the first line
    ]
    for name, text in cases:
        iso, why = transcript.transcript_date(name, text)
        assert iso is None, (name, text)
        assert review_codes.code_of(why) == "transcript_no_date"


# ── a recording app's name with month and day only ──────────────────────

MD_NAME = f"{MONTH:02d}-{DAY:02d} Lekarska konzultacia-transcript.txt"
SEEN = date(YEAR, MONTH, DAY + 6)  # the file's own day, six days after the visit
WINDOW = timedelta(days=transcript.NAME_MD_MAX_AGE_DAYS)


@pytest.mark.parametrize(
    ("name", "seen", "expected"),
    [
        (MD_NAME, SEEN, VISIT_ISO),  # month-day; day-month would be months earlier
        (MD_NAME.replace("-", ".", 1), SEEN, VISIT_ISO),  # a dot between them
        (MD_NAME, VISIT, VISIT_ISO),  # exported the same day
        (MD_NAME, VISIT + WINDOW, VISIT_ISO),  # the last day of the window, across the year
        (MD_NAME, VISIT + WINDOW + timedelta(days=1), None),  # too long ago to be sure
        (MD_NAME, date(YEAR, MONTH, DAY - 1), None),  # only last year's day is not after it
        (MD_NAME, None, None),  # no file time
        ("11-12 Kontrola.txt", date(YEAR, 12, 12), None),  # both readings fit: never a pick
        ("25-12 Kontrola.txt", date(YEAR, 12, 28), f"{YEAR}-12-25"),  # only day-month is a day
        ("31-02 Kontrola.txt", date(YEAR, 3, 3), None),  # no such day either way
        (f"Kontrola {MONTH:02d}-{DAY:02d}.txt", SEEN, None),  # not at the start of the name
        (f"{MONTH:02d}-{DAY:02d}-{YEAR} Kontrola.txt", SEEN, None),  # part of a longer date
        (f"{MONTH:02d}-{DAY:02d}Kontrola.txt", SEEN, None),  # glued to the title
    ],
)
def test_a_month_and_day_name_gets_its_year_only_when_unambiguous(name, seen, expected):
    assert transcript.name_month_day(name, seen) == expected


def test_assess_uses_the_file_time_only_for_a_month_and_day_name(monkeypatch):
    modified = f"{SEEN.isoformat()}T10:00:00.000Z"
    a = transcript.assess(contract(), MD_NAME, talk(), today=TODAY, modified=modified)
    assert a.doc_date == VISIT_ISO and a.reasons == () and a.year_from_file_time
    # a printed date still wins and is never mixed with the name rule
    full = transcript.assess(
        contract(), MD_NAME, talk(first=f"Dátum: {OTHER_ISO}"), today=TODAY, modified=modified
    )
    assert full.doc_date == OTHER_ISO and not full.year_from_file_time
    # the file time is never later than today
    early = date(YEAR, MONTH, DAY - 1)
    assert (
        transcript.assess(contract(), MD_NAME, talk(), today=early, modified=modified).doc_date
        is None
    )
    for kwargs in ({}, {"modified": ""}, {"modified": "yesterday"}):  # no usable file time
        none = transcript.assess(contract(), MD_NAME, talk(), today=TODAY, **kwargs)
        assert none.doc_date is None and not none.year_from_file_time
        assert [review_codes.code_of(r) for r in none.reasons] == ["transcript_no_date"]
    monkeypatch.setattr(config, "TRANSCRIPT_NAME_MONTH_DAY", False)
    off = transcript.assess(contract(), MD_NAME, talk(), today=TODAY, modified=modified)
    assert off.doc_date is None and not off.year_from_file_time


def test_a_name_and_a_line_that_agree_count_once():
    text = talk(first=f"Dátum: {DAY}. {MONTH}. {YEAR}")
    assert transcript.transcript_date(f"{VISIT_COMPACT}.txt", text) == (VISIT_ISO, None)


def test_the_date_passes_the_usual_checks():
    c = contract()
    [birth] = c.birth_dates  # the fixture README's birth date, YYYYMMDD
    cases = {
        date(YEAR + 2, MONTH, DAY).isoformat(): "future_date",
        iso_of(birth): "birth_date",
        date(1899, 12, 31).isoformat(): "implausible_date",
    }
    for iso, code in cases.items():
        reason = transcript.date_problem(iso, c, TODAY)
        assert review_codes.code_of(reason) == code, iso
    old = date(YEAR - 20, 1, 1).isoformat()
    assert transcript.date_problem(old, c, TODAY) is None  # age alone is no reason (#1137)
    assert transcript.date_problem(VISIT_ISO, c, TODAY) is None


# ── assess / classify ───────────────────────────────────────────────────


def test_a_readme_without_the_transcript_folder_sends_it_to_review():
    a = transcript.assess(contract(README), f"{VISIT_COMPACT}.txt", talk(), today=TODAY)
    assert a.doc_type == "Other" and a.doc_date == VISIT_ISO
    assert review_codes.codes_of(list(a.reasons)) == ["transcript_no_folder"]
    cls = transcript.review(a)
    assert cls.review_needed and cls.fields is None


def test_a_dated_transcript_in_a_readme_with_the_folder_is_clear():
    a = transcript.assess(contract(), f"{VISIT_COMPACT}.txt", talk(), today=TODAY)
    assert (a.doc_type, a.doc_date, a.reasons) == ("Transcript", VISIT_ISO, ())


def test_classify_takes_only_readme_tokens_and_ignores_type_date_confidence():
    raw = {"doc_type": "Report", "doc_date": OTHER_ISO, "institution": "Nemocnica Testova",
           "doctor": "MUDr. Eva Hruškova", "hospital": "OKB", "subject": "kontrola po liecbe",
           "confidence": 0.1, "multiple_documents": True}  # fmt: skip
    text = talk() + "\nSpeaker 2 00:02:00\nPani doktorka Hrušková to pozrie.\n"
    cls = transcript.classify(contract(), raw, text, doc_date=VISIT_ISO)
    assert not cls.review_needed and cls.reasons == []
    assert cls.doc_type == "Transcript" and cls.additions == []
    f = cls.fields
    assert (f.date, f.doc_type, f.patient) == (VISIT_COMPACT, "Transcript", "JanaNovakova")
    assert f.institution == "Unknown" and f.hospital == "Unknown"  # heard, not printed
    assert f.doctor == "Hruskova"  # a README token
    assert f.subject == "KontrolaPoLiecbe"
    assert any("not a README token" in x for x in cls.flags)


# ── N3: a README token is kept only when it was heard ───────────────────

QUIET = (
    "Speaker 1 00:00:00\nDobrý deň.\n\n"
    "Speaker 2 00:00:12\nLepšie, ďakujem.\n\n"
    "Speaker 1 00:01:05\nKontrola znova o mesiac.\n"
)


def _cls(raw: dict, text: str):
    return transcript.classify(contract(), raw, text, doc_date=VISIT_ISO)


def test_a_readme_token_nobody_said_is_unknown_with_a_flag():
    cls = _cls({"institution": "NOU", "hospital": "SampleHospital"}, QUIET)
    assert not cls.review_needed and cls.reasons == []  # never a review reason
    assert cls.fields.institution == "Unknown" and cls.fields.hospital == "Unknown"
    assert transcript.NOT_HEARD_FLAG.format(label="institution", token="NOU") in cls.flags
    assert transcript.NOT_HEARD_FLAG.format(label="HospitalName", token="SampleHospital") in (
        cls.flags
    )
    assert cls.additions == []


@pytest.mark.parametrize("said", ["NOU", "nou", "Nóu", "(NOU)", "na NOU,"])
def test_a_heard_token_is_kept_whatever_the_case_or_diacritics(said):
    cls = _cls({"institution": "nou"}, QUIET + f"\nSpeaker 2 00:02:00\nTo je {said}.\n")
    assert cls.fields.institution == "NOU"  # the README spelling
    assert not any("not heard" in f for f in cls.flags)


@pytest.mark.parametrize("said", ["Sample Hospital", "sample-hospital", "SAMPLEHOSPITAL"])
def test_a_camelcase_token_said_as_consecutive_words_is_kept(said):
    cls = _cls({"hospital": "Sample Hospital"}, QUIET + f"\nV nemocnici {said} dnes.\n")
    assert cls.fields.hospital == "SampleHospital"


@pytest.mark.parametrize(
    "said", ["hospital sample", "sample a hospital", "samplehospitals", "xsample hospital"]
)
def test_camelcase_parts_out_of_order_or_inside_a_word_are_not_heard(said):
    cls = _cls({"hospital": "SampleHospital"}, QUIET + f"\n{said}\n")
    assert cls.fields.hospital == "Unknown"


def test_a_doctor_surname_said_is_kept_and_one_not_said_is_unknown():
    said = QUIET + "\nSpeaker 2 00:02:00\nPani doktorka KOVÁČOVÁ hovorila.\n"
    assert _cls({"doctor": "MUDr. Jana Kováčová"}, said).fields.doctor == "Kovacova"
    cls = _cls({"doctor": "MUDr. Jana Kováčová"}, QUIET)
    assert cls.fields.doctor == "Unknown"
    assert transcript.NOT_HEARD_FLAG.format(label="doctor", token="Kovacova") in cls.flags
    # a declined form is not the surname as said
    declined = QUIET + "\nU doktorky Kováčovej.\n"
    assert _cls({"doctor": "MUDr. Jana Kováčová"}, declined).fields.doctor == "Unknown"


def test_heard_in_text_rule():
    assert transcript.token_parts("NOUBratislava") == ["nou", "bratislava"]
    assert transcript.heard_in_text("NOUBratislava", "v NOU Bratislava")
    assert not transcript.heard_in_text("NOUBratislava", "Bratislava, NOU")
    assert not transcript.heard_in_text("NOU", "")


def test_classify_keeps_the_other_person_check():
    text = talk(first="Pacient: Peter Novák")
    cls = transcript.classify(contract(), {"institution": "NOU"}, text, doc_date=VISIT_ISO)
    assert cls.review_needed and review_codes.codes_of(cls.reasons) == ["other_person"]


# ── the runner ──────────────────────────────────────────────────────────


def _drive(*, with_folder: bool = True) -> FakeDrive:
    d = FakeDrive()
    if with_folder:
        d.items[d.find(d.root, "README.md")]["content"] = README_T.encode()
        d.folder[FOLDER] = d.add(FOLDER, d.root, folder=True)
    return d


class Model:
    """A fake classifier that counts its calls and answers like a confused model."""

    def __init__(self, answer: dict | None = None):
        self.calls = 0
        self.answer = answer or {
            "doc_type": "Advocate", "doc_date": None, "institution": "NOU",
            "doctor": "MUDr. Jana Kováčová", "hospital": "Ambulancia Testova",
            "confidence": 0.2, "multiple_documents": True, "summary": "Kontrola.",
        }  # fmt: skip

    def __call__(self, contract, text):
        self.calls += 1
        return dict(self.answer)


def _run(d: FakeDrive, model: Model, **opts):
    o = RunOptions(now=NOW, run_id="transcript-test", **{"dry_run": False, **opts})
    return run_curated(d, d.root, o, extract_fn=fake_extract, propose_fn=model)


def test_a_dated_transcript_is_filed_as_transcript():
    d = _drive()
    src = d.add(f"nahravka {VISIT_COMPACT}.txt", d.folder[INBOX], talk().encode())
    model = Model()
    r = _run(d, model)
    assert r.status == "ok", r.message
    [doc] = r.documents
    assert doc["result"] == "filed" and doc["to"] == f"{FOLDER}/{FILED}"
    assert d.items[src]["parent"] == d.folder[FOLDER] and d.items[src]["name"] == FILED
    assert not any(n.endswith(".txt.md") for n in d.names(d.folder[FOLDER]))  # no sidecar
    assert model.calls == 1


def test_a_month_and_day_named_transcript_is_filed_with_a_flag():
    d = _drive()
    modified = f"{SEEN.isoformat()}T10:00:00.000Z"
    src = d.add(MD_NAME, d.folder[INBOX], talk().encode(), modified=modified)
    r = _run(d, Model())
    [doc] = r.documents
    assert doc["result"] == "filed" and doc["to"] == f"{FOLDER}/{FILED}"
    assert d.items[src]["name"] == FILED
    assert any(transcript.MONTH_DAY_FLAG in flag for flag in r.flags)


def test_the_dry_run_plans_the_same_and_writes_nothing():
    d = _drive()
    d.add(f"{VISIT_ISO} navsteva.txt", d.folder[INBOX], talk().encode())
    r = _run(d, Model(), dry_run=True)
    assert [x["result"] for x in r.documents] == ["filed"] and d.writes == []
    assert r.vocabulary.get("outcomes", []) == []  # a transcript adds no vocabulary


def test_a_transcript_without_a_date_waits_without_a_model_call():
    d = _drive()
    src = d.add("nahravka.txt", d.folder[INBOX], talk().encode())
    model = Model()
    r = _run(d, model)
    [doc] = r.documents
    assert doc["result"] == "review_needed" and doc["stays_in"] == INBOX
    assert review_codes.codes_of(doc["reasons"]) == ["transcript_no_date"]
    assert doc["text_source"]["id"] == src  # skipped until the file changes
    assert d.items[src]["parent"] == d.folder[INBOX] and model.calls == 0


def test_a_readme_without_the_folder_keeps_it_in_the_inbox():
    d = _drive(with_folder=False)
    d.add(f"{VISIT_COMPACT}.txt", d.folder[INBOX], talk().encode())
    model = Model()
    r = _run(d, model)
    [doc] = r.documents
    assert doc["result"] == "review_needed"
    assert review_codes.codes_of(doc["reasons"]) == ["transcript_no_folder"]
    assert model.calls == 0


def test_a_normal_note_still_goes_through_validate():
    d = _drive()
    note = f"Správa z kontroly {DAY:02d}.{MONTH:02d}.{YEAR}\nStav stabilný.\n"
    src = d.add("poznamka.txt", d.folder[INBOX], note.encode())
    model = Model({"doc_type": "Report", "doc_date": VISIT_ISO, "institution": "NOU",
                   "doctor": "MUDr. Jana Kováčová", "hospital": "SampleHospital",
                   "confidence": 0.9})  # fmt: skip
    r = _run(d, model)
    [doc] = r.documents
    assert doc["result"] == "filed" and doc["to"].startswith(f"{REPORT}/")
    assert (
        d.items[src]["name"]
        == f"{VISIT_COMPACT}-JanaNovakova-NOU-Report-Kovacova-SampleHospital.txt"
    )


# ── facts: never machine ────────────────────────────────────────────────

LAB_LINE = f"Krvný obraz: Hemoglobín [HGB] ...{137.4}  [g/l] {{{111.1} - {166.6} }}"
TRANSCRIPT_WITH_LAB = "\n".join(
    [
        "---",
        'ocr_engine: "qwen-local"',  # a local engine: only the transcript rule applies
        "---",
        "",
        "Speaker 1 00:00:00",
        f"Odber: {DAY:02d}.{MONTH:02d}.{YEAR} 08:40,",
        "Hematológia,",
        LAB_LINE,
        "Speaker 2 00:00:20",
        TALK[1],
        "Speaker 1 00:00:41",
        TALK[2],
    ]
)


@pytest.fixture
def index_env():
    d = _drive()
    gdrive = MagicMock()
    with (
        patch(
            "oncofiles.server._create_patient_clients",
            AsyncMock(return_value=(gdrive, None, None, d.root)),
        ),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    ):
        yield d


async def _facts(db, doc_id: int) -> list[dict]:
    async with db.db.execute(
        "SELECT code, verification, metadata_json FROM clinical_records "
        "WHERE source_document_id = ? AND deleted_at IS NULL",
        (doc_id,),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


async def test_rule_facts_of_a_filed_transcript_are_unverified_spoken(db, index_env):
    d = index_env
    src = d.add(FILED, d.folder[FOLDER], TRANSCRIPT_WITH_LAB.encode())
    stats = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert stats["errors"] == 0
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    assert doc.category == DocumentCategory.TRANSCRIPT and doc.document_date == VISIT
    facts = await _facts(db, doc.id)
    assert facts and {f["code"] for f in facts} == {"HGB"}
    for f in facts:
        assert f["verification"] == "unverified"
        assert json.loads(f["metadata_json"])["unverified_reasons"] == ["spoken_transcript"]

    detail = json.loads(await cf.document_detail(_Ctx(db), document_id=doc.id))
    ref = detail["document"]["source_ref"]
    assert ref["label"] == {"sk": "Prepis návštevy", "en": "Visit transcript"}
    assert ref["verification"] == "unverified"


async def test_the_same_text_filed_as_labs_is_not_a_spoken_source(db, index_env):
    # a text note outside the transcript folder: not spoken, and (index v39)
    # the engine its own front matter claims is not read, so never machine
    d = index_env
    name = f"{VISIT_COMPACT}-JanaNovakova-NOU-Labs-Kovacova-Unknown.txt"
    src = d.add(name, d.folder[LABS], TRANSCRIPT_WITH_LAB.encode())
    await tool.index_patient(db, PRIMARY_TEST_UUID)
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    facts = await _facts(db, doc.id)
    assert {f["verification"] for f in facts} == {"unverified"}
    assert all(
        json.loads(f["metadata_json"])["unverified_reasons"] == ["cowork_ocr"] for f in facts
    )


def test_source_reason_is_one_rule_for_every_extraction_path():
    local = {"ocr_engine": "qwen-local"}
    assert tool._source_reason(local, "transcript") == transcript.SOURCE_REASON
    assert tool._source_reason(local, DocumentCategory.TRANSCRIPT) == "spoken_transcript"
    assert tool._source_reason({"ocr_engine": "qwen-local", "handwritten": True},
                               "transcript") == "spoken_transcript"  # fmt: skip
    assert tool._source_reason(local, "labs") is None
    assert tool._source_reason(local) is None
    assert tool._source_reason({}, "labs") == "cowork_ocr"


def test_every_source_reason_call_passes_the_document_category():
    tree = ast.parse((SRC / "tools" / "curated.py").read_text(encoding="utf-8"))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "_source_reason"
    ]
    assert len(calls) >= 5
    assert all(len(c.args) == 2 for c in calls), [c.lineno for c in calls if len(c.args) != 2]


def test_llm_lab_and_clinical_facts_of_a_transcript_are_never_machine():
    assert "spoken_transcript" in verifier.TRANSCRIPTION_REASONS
    assert "spoken_transcript" in vc.REASONS
    assert check(cand())["verification"] == "machine"  # the same candidate, a printed page
    lab = check(cand(), source_reason="spoken_transcript")
    assert lab["verification"] == "unverified"
    assert "spoken_transcript" in lab["metadata"]["unverified_reasons"]
    # a re-read never confirms speech: every page counts as a transcription
    assert verifier.transcription_pages([], "spoken_transcript", PAGES) == set(PAGES)


async def test_llm_clinical_items_of_a_transcript_are_never_machine(db):
    page = f"Testoplatina 70 mg i.v. podaná {DAY}.{MONTH}.{YEAR}"
    item = {"kind": "medications", "drug_as_printed": "Testoplatina", "dose_as_printed": "70",
            "unit_as_printed": "mg", "route_as_printed": "i.v.", "start_date_as_printed": None,
            "end_date_as_printed": None, "status": "administered", "cycle_as_printed": None,
            "evidence": page, "page_number": 1}  # fmt: skip
    words = Vocabulary.from_rows(await db.fact_code_vocabulary())
    kw = {"page_text": page, "vocab": words, "report_date": VISIT_ISO}
    assert vc.verify_item(item, **kw)["verification"] == "machine"
    spoken = vc.verify_item(item, source_reason="spoken_transcript", **kw)
    assert spoken["verification"] == "unverified" and "spoken_transcript" in spoken["reasons"]


def test_index_version_bumped_for_the_new_category():
    assert indexer.INDEX_VERSION >= 29
    assert indexer.category_for("Transcript") == DocumentCategory.TRANSCRIPT


# ── read side: labels and the unverified marking ────────────────────────


def test_source_ref_of_a_transcript_is_labelled_and_unverified():
    row = {"id": 7, "category": "transcript", "document_date": VISIT_ISO}
    ref = source_refs.build(row)
    assert ref["label"] == {"sk": "Prepis návštevy", "en": "Visit transcript"}
    assert ref["verification"] == "unverified" and ref["verification_label"]["en"]
    machine = source_refs.build(row, verification="machine", verification_label={"en": "x"})
    assert machine["verification"] == "unverified" and machine["verification_label"]["en"] != "x"
    assert source_refs.build(row, verification="verified")["verification"] == "verified"
    labs = source_refs.build({**row, "category": "labs"})
    assert labs["verification"] is None  # any other category is unchanged


async def test_chat_citation_of_a_transcript_carries_label_and_unverified(db):
    doc_id = 53101
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, "
        "document_date, mime_type, size_bytes, patient_id) "
        "VALUES (?, 'gdrive:synthTranscript1', ?, 'x', 'transcript', ?, 'text/plain', 1, ?)",
        (doc_id, FILED, VISIT_ISO, PRIMARY_TEST_UUID),
    )
    await db.db.commit()
    cites = [{"kind": "document", "document_id": doc_id, "page": 1, "label": None,
              "date": None, "evidence": None, "verification": None,
              "verification_label": None, "unverified": False, "fact_id": None,
              "date_kind": None, "date_precision": None, "drive_url": None,
              "dashboard_url": None},
             {"kind": "document", "document_id": doc_id, "page": 1, "label": "HGB",
              "date": VISIT_ISO, "evidence": None, "verification": "verified",
              "verification_label": None, "unverified": False, "fact_id": None,
              "date_kind": None, "date_precision": None, "drive_url": None,
              "dashboard_url": None}]  # fmt: skip
    frame = core.Frame(patient_name="Jana", vocab=None, patient_tokens={"jana", "novakova"})
    await core._label_citations(db, PRIMARY_TEST_UUID, cites, frame)
    spoken, verified = cites
    assert spoken["unverified"] is True and spoken["verification"] == "unverified"
    assert spoken["doc_label"] == "Prepis návštevy" and spoken["doc_label_en"] == "Visit transcript"
    assert spoken["source"]["verification"] == "unverified"
    assert verified["unverified"] is False and verified["verification"] == "verified"


# ── vocabulary, tokens, folders, templates, dashboard ───────────────────


def test_category_labels_and_filename_token():
    assert DocumentCategory("transcript") is DocumentCategory.TRANSCRIPT
    assert vocab.label("document_category", "transcript", "sk") == "Prepis návštevy"
    assert vocab.label("document_category", "transcript", "en") == "Visit transcript"
    assert CATEGORY_FILENAME_TOKENS[DocumentCategory.TRANSCRIPT] == "Transcript"
    assert _TOKEN_TO_CATEGORY["transcript"] == DocumentCategory.TRANSCRIPT


def test_folder_name_is_known_but_never_created_in_a_legacy_layout():
    assert bilingual_name("transcript") == FOLDER
    assert "transcript" in ALL_FOLDERS and en_key_from_folder_name(FOLDER) == "transcript"
    for ptype in ("oncology", "general"):
        assert "transcript" not in _folders_for_patient_type(ptype)


@pytest.mark.parametrize("ptype", ["oncology", "general"])
def test_templates_carry_the_transcript_folder(ptype):
    text = (SRC / "curated" / "templates" / f"README_{ptype}.md").read_text(encoding="utf-8")
    filled = (
        text.replace("${display}", "Alma Vzorova")
        .replace("${token}", "AlmaVzorova")
        .replace("${dob}", "01.01.1990")
        .replace("${created}", VISIT_ISO)
    )
    c = parse_contract(filled)
    assert c.folder_for("Transcript") == FOLDER
    assert "**Standard version:**" in text and "\n## 3." in text


def test_dashboard_labels_the_category_and_explains_both_review_codes():
    js = (SRC / "dashboard.js").read_text(encoding="utf-8")
    assert "transcript: ['Prepis návštevy', 'Visit transcript']" in js
    for code in ("transcript_no_folder", "transcript_no_date"):
        assert code in review_codes.KNOWN_CODES and f"      {code}: [" in js
    assert review_codes.code_of(transcript.NO_FOLDER_NOTE) == "transcript_no_folder"
    for note in (transcript.NO_DATE_NOTE, transcript.SEVERAL_NAME_DATES_NOTE,
                 transcript.SEVERAL_LINE_DATES_NOTE, transcript.DATES_DISAGREE_NOTE):  # fmt: skip
        assert review_codes.code_of(note) == "transcript_no_date"
