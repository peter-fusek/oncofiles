"""Typed text is never a printed fact (#1554).

With ``CURATED_TYPED_TEXT_UNVERIFIED=true`` a typed text source (a ``.md`` /
``.txt`` read as UTF-8, engine ``utf-8``, or a text note indexed as its own
text) that is not a visit transcript gets the source reason ``typed_text``:
every rule, LLM lab and LLM clinical fact from it stays ``unverified``. With
the flag off (unset or any other value) nothing changes. ``exclude_extract``
also stops the rule parsers (unflagged).

Synthetic data only: invented names, values and dates (2027+); the local
model is always mocked.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import indexer, llm_extract, verifier
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.models import DocumentCategory
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import LABS
from tests.test_llm_extract import PAGE as LLM_PAGE
from tests.test_llm_extract import VOCAB as LLM_VOCAB
from tests.test_llm_extract import cand, check, model_answer
from tests.test_transcript_document_type import DAY as VISIT_DAY
from tests.test_transcript_document_type import (
    FILED,
    FOLDER,
    LAB_LINE,
    MONTH,
    TRANSCRIPT_WITH_LAB,
    VISIT_COMPACT,
    VISIT_ISO,
    YEAR,
    _facts,
)
from tests.test_transcript_document_type import (  # noqa: F401 (fixtures)
    _no_file_day_fallback as _nofd_fixture,
)
from tests.test_transcript_document_type import (  # noqa: F401 (fixtures)
    index_env as _index_env_fixture,
)

ENV = tool.TYPED_TEXT_ENV
TYPED = tool.TYPED_TEXT_REASON

# a typed note with lab-shaped lines; its front matter even claims a local engine
TYPED_NOTE = TRANSCRIPT_WITH_LAB
NOTE_NAME = f"{VISIT_COMPACT}-JanaNovakova-NOU-Labs-Kovacova-Unknown.txt"
SIDECAR_BODY = "\n".join(
    [
        f"Odber: {VISIT_DAY:02d}.{MONTH:02d}.{YEAR} 08:40,",
        "Hematológia,",
        LAB_LINE,
    ]
)


def _sidecar(engine: str, *extra: str) -> bytes:
    front = ["---", f'ocr_engine: "{engine}"', *extra, "---", ""]
    return ("\n".join(front) + "\n<!-- page 1 -->\n" + SIDECAR_BODY + "\n").encode()


@pytest.fixture(autouse=True)
def _no_file_day(_nofd_fixture):  # noqa: F811 (imported fixture)
    return _nofd_fixture


@pytest.fixture
def index_env(_index_env_fixture):  # noqa: F811 (imported fixture)
    return _index_env_fixture


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setenv(ENV, "true")


async def _index_one(db, d, name: str, parent: str, content: bytes, sidecar: bytes | None = None):
    src = d.add(name, parent, content)
    if sidecar is not None:
        d.add(name + ".md", parent, sidecar)
    stats = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert stats["errors"] == 0
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    return doc, await _facts(db, doc.id)


def _reasons(f: dict) -> list[str]:
    return json.loads(f["metadata_json"]).get("unverified_reasons") or []


# ── the rule ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "false", "TRUE", "1", "yes", " true"])
def test_the_flag_is_off_unless_exactly_true(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(ENV, raising=False)
    else:
        monkeypatch.setenv(ENV, value)
    assert tool.typed_text_unverified() is False
    for meta in ({"ocr_engine": "utf-8"}, {"text_source": True, "ocr_engine": "qwen-local"}):
        assert tool._source_reason(meta, "labs") is None  # as before #1554
    assert tool._source_reason({}, "labs") == "cowork_ocr"
    assert tool._source_reason({"ocr_engine": "qwen-local"}, "transcript") == "spoken_transcript"


def test_source_reason_with_the_flag_on(flag_on):
    assert tool._source_reason({"ocr_engine": "utf-8"}, "labs") == TYPED
    assert tool._source_reason({"ocr_engine": "UTF-8"}, "report") == TYPED
    # a text note indexed as its own text, whatever engine a stored row may still hold
    assert tool._source_reason({"text_source": True, "ocr_engine": "qwen-local"}, "labs") == TYPED
    assert tool._source_reason({"text_source": True}, "labs") == TYPED
    # a visit transcript keeps its own reason
    assert tool._source_reason({"ocr_engine": "utf-8"}, "transcript") == "spoken_transcript"
    assert tool._source_reason({"text_source": True}, "transcript") == "spoken_transcript"
    # printed sources unchanged
    assert tool._source_reason({"ocr_engine": "qwen-local"}, "labs") is None
    assert tool._source_reason({"ocr_engine": "pymupdf"}, "labs") is None
    assert tool._source_reason({"ocr_engine": "google-export"}, "labs") is None
    assert tool._source_reason({"ocr_engine": "qwen-local", "handwritten": True}) == "handwritten"
    assert tool._source_reason({}, "labs") == "cowork_ocr"


def test_typed_text_is_a_transcription_reason_of_both_verifiers():
    assert TYPED in verifier.TRANSCRIPTION_REASONS
    assert TYPED in vc.REASONS
    assert TYPED in llm_extract.diag_reason_codes()
    pages = (1, 2)
    assert verifier.transcription_pages([], TYPED, pages) == set(pages)


def test_index_version_bumped():
    assert indexer.INDEX_VERSION >= 38


# ── rule parsers (through the curated index) ────────────────────────────


async def test_a_typed_note_with_the_flag_off(db, index_env, monkeypatch):
    # the engine its own front matter claims is not read (index v39): the note
    # is as unverified as one that claims nothing; the flag only names the reason
    monkeypatch.delenv(ENV, raising=False)
    d = index_env
    _doc, facts = await _index_one(db, d, NOTE_NAME, d.folder[LABS], TYPED_NOTE.encode())
    assert facts and {f["verification"] for f in facts} == {"unverified"}
    assert all(_reasons(f) == ["cowork_ocr"] for f in facts)


async def test_a_typed_note_is_unverified_typed_text_with_the_flag_on(db, index_env, flag_on):
    d = index_env
    doc, facts = await _index_one(db, d, NOTE_NAME, d.folder[LABS], TYPED_NOTE.encode())
    assert doc.category == DocumentCategory.LABS
    assert facts and {f["code"] for f in facts} == {"HGB"}
    for f in facts:
        assert f["verification"] == "unverified"
        assert _reasons(f) == [TYPED]


async def test_a_text_source_with_a_utf8_sidecar_is_typed_text(db, index_env, flag_on):
    d = index_env
    name = f"{VISIT_COMPACT}-JanaNovakova-NOU-Labs-Kovacova-Unknown.md"
    _doc, facts = await _index_one(db, d, name, d.folder[LABS], b"typed",
                                   sidecar=_sidecar("utf-8"))  # fmt: skip
    assert facts and {f["verification"] for f in facts} == {"unverified"}
    assert all(_reasons(f) == [TYPED] for f in facts)


@pytest.mark.parametrize("engine", ["qwen-local", "pymupdf"])
async def test_printed_sources_are_unchanged_with_the_flag_on(db, index_env, flag_on, engine):
    d = index_env
    for ext in ("pdf", "jpg"):  # a scan and a photo, read by the local model / text layer
        name = f"{VISIT_COMPACT}-JanaNovakova-NOU-Labs-Kovacova-{ext.upper()}.{ext}"
        _doc, facts = await _index_one(db, d, name, d.folder[LABS], b"%bytes",
                                       sidecar=_sidecar(engine))  # fmt: skip
        assert facts and {f["verification"] for f in facts} == {"machine"}, (engine, ext)


async def test_a_transcript_is_unchanged_with_the_flag_on(db, index_env, flag_on):
    d = index_env
    doc, facts = await _index_one(db, d, FILED, d.folder[FOLDER], TRANSCRIPT_WITH_LAB.encode())
    assert doc.category == DocumentCategory.TRANSCRIPT
    assert facts and all(_reasons(f) == ["spoken_transcript"] for f in facts)


# ── exclude_extract stops the rule parsers (unflagged) ──────────────────


async def test_exclude_extract_gets_no_rule_facts(db, index_env, monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    d = index_env
    name = f"{VISIT_COMPACT}-JanaNovakova-NOU-Labs-Kovacova-Excluded.pdf"
    side = _sidecar("qwen-local", "exclude_extract: true")
    doc, facts = await _index_one(db, d, name, d.folder[LABS], b"%bytes", sidecar=side)
    assert facts == []
    assert json.loads(doc.structured_metadata or "{}").get("exclude_extract") is True
    # the same sidecar without the opt-out has facts
    kept = name.replace("Excluded", "Kept")
    _doc2, facts2 = await _index_one(
        db, d, kept, d.folder[LABS], b"%bytes", sidecar=_sidecar("qwen-local")
    )
    assert facts2 and {f["verification"] for f in facts2} == {"machine"}


def test_exclude_extract_set_reads_both_places():
    from oncofiles.curated.llm_input import exclude_extract_set

    assert exclude_extract_set({"exclude_extract": True})
    assert exclude_extract_set({"curated": {"exclude_extract": "yes"}})
    assert not exclude_extract_set({"exclude_extract": False})
    assert not exclude_extract_set({"curated": "x"})
    assert not exclude_extract_set(None)


# ── LLM lab extractor (fake model) ──────────────────────────────────────


@pytest.mark.parametrize("on", [False, True])
def test_llm_lab_facts_of_a_typed_note(monkeypatch, on):
    if on:
        monkeypatch.setenv(ENV, "true")
    else:
        monkeypatch.delenv(ENV, raising=False)
    reason = tool._source_reason({"ocr_engine": "utf-8"}, "labs")
    with local_only("test"):
        out = llm_extract.extract_document(
            [(1, LLM_PAGE)], vocab=LLM_VOCAB, report_date="2027-06-14", birth_dates=(),
            source_reason=reason, chat=model_answer, document_category="labs",
        )  # fmt: skip
    alt = [f for f in out["facts"] if f.get("code") == "ALT"]
    assert alt
    if on:
        assert all(f["verification"] == "unverified" for f in out["facts"])
        assert all(TYPED in f["metadata"]["unverified_reasons"] for f in out["facts"])
    else:
        assert alt[0]["verification"] == "machine"
        assert all(TYPED not in (f["metadata"].get("unverified_reasons") or [])
                   for f in out["facts"])  # fmt: skip


def test_llm_lab_verifier_never_machine_for_typed_text():
    assert check(cand())["verification"] == "machine"
    typed = check(cand(), source_reason=TYPED)
    assert typed["verification"] == "unverified"
    assert TYPED in typed["metadata"]["unverified_reasons"]


# ── LLM clinical extractor (fake model) ─────────────────────────────────

DRUG_PAGE = "Testoplatina 70 mg i.v. podaná 3.5.2027"
DRUG_ITEM = {
    "drug_as_printed": "Testoplatina", "dose_as_printed": "70", "unit_as_printed": "mg",
    "route_as_printed": "i.v.", "start_date_as_printed": "3.5.2027", "end_date_as_printed": None,
    "status": "administered", "cycle_as_printed": None, "evidence": DRUG_PAGE,
}  # fmt: skip


def _clinical_chat(system, user, **kw):
    return json.dumps({"medications": [DRUG_ITEM]})


@pytest.mark.parametrize("on", [False, True])
async def test_llm_clinical_items_of_a_typed_note(db, monkeypatch, on):
    if on:
        monkeypatch.setenv(ENV, "true")
    else:
        monkeypatch.delenv(ENV, raising=False)
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    reason = tool._source_reason({"ocr_engine": "utf-8"}, "report")
    with local_only("test"):
        out = lx.extract_document(
            [(1, DRUG_PAGE)], vocab=vocab, report_date="2027-05-03", birth_dates={"1970-01-01"},
            source_reason=reason, chat=_clinical_chat, document_category="report",
        )  # fmt: skip
    meds = [i for i in out["items"] if i["kind"] == "medications"]
    assert meds, out
    if on:
        assert all(i["verification"] == "unverified" and TYPED in i["reasons"] for i in meds)
    else:
        assert meds[0]["verification"] == "machine", meds[0]["reasons"]


async def test_llm_clinical_verifier_never_machine_for_typed_text(db):
    item = {**DRUG_ITEM, "kind": "medications", "page_number": 1}
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    kw = {"page_text": DRUG_PAGE, "vocab": vocab, "report_date": "2027-05-03"}
    assert vc.verify_item(item, **kw)["verification"] == "machine"
    typed = vc.verify_item(item, source_reason=TYPED, **kw)
    assert typed["verification"] == "unverified" and TYPED in typed["reasons"]


# ── the job paths pass the row's metadata through the same rule ─────────


def test_job_paths_read_the_stored_text_source_marker(flag_on):
    # tools.curated._doc_work / _clinical_work read the documents row's
    # structured_metadata; a curated text note carries ``text_source: true``
    stored = {"source": "curated", "text_source": True, "curated": {"sidecar_id": None}}
    assert tool._source_reason(stored, "labs") == TYPED
    assert VISIT_ISO.startswith(str(YEAR))


# ── index_diff mirrors the flag (offline, counts only) ──────────────────


async def test_index_diff_mirrors_the_flag_and_is_unchanged_without_typed_text(
    tmp_path, monkeypatch
):
    from oncofiles import index_diff
    from tests.test_index_diff import _build_db

    path = await _build_db(tmp_path, monkeypatch)
    off = index_diff.run(path)
    on = index_diff.run(path, typed_text=True)
    assert off.pop("typed_text_unverified") is False
    assert on.pop("typed_text_unverified") is True
    assert on == off  # no typed text in this copy: the same counts
