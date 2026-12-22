"""A filed text source carries no pipeline state.

A text source (``.md`` / ``.txt`` / ``.csv`` / ``.json``) is indexed as its
own text and has no sidecar. Its front matter is the author's, not the
pipeline's: only the descriptive keys of ``indexer.TEXT_SOURCE_FRONT_KEYS``
are read from it. Review journals, review state and a transcription engine
come from a real sidecar file only.

Synthetic data only: invented names, values and dates (2027+).
"""

from __future__ import annotations

import json

import pytest

from oncofiles import document_stage
from oncofiles.curated import indexer
from oncofiles.models import DocumentCategory
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_curated_runner import LABS
from tests.test_transcript_document_type import (
    DAY,
    FILED,
    FOLDER,
    LAB_LINE,
    MONTH,
    TRANSCRIPT_WITH_LAB,
    VISIT_COMPACT,
    VISIT_ISO,
    YEAR,
)
from tests.test_transcript_document_type import (  # noqa: F401 (fixtures)
    _no_file_day_fallback as _nofd_fixture,
)
from tests.test_transcript_document_type import (  # noqa: F401 (fixtures)
    index_env as _index_env_fixture,
)

BODY = "\n".join([f"Odber: {DAY:02d}.{MONTH:02d}.{YEAR} 08:40,", "Hematológia,", LAB_LINE])
PRINTED = 137.4
OTHER = 61.5  # a value printed nowhere in BODY
AT = f"{YEAR + 1}-02-17T07:13:29Z"
FACT_ID = "00000000-0000-4000-8000-000000000001"
LINK_ID = "00000000-0000-4000-8000-000000000002"


def _journal(action: str, value: float) -> str:
    entry = {"fact_id": FACT_ID, "code": "HGB", "day": VISIT_ISO, "family": "rule",
             "action": action, "value_num": value, "unit": "g/l", "at": AT,
             "by": "dash-0123456789ab"}  # fmt: skip
    return "fact_review: " + json.dumps([entry], separators=(",", ":"))


LESION = "lesion_link_review: " + json.dumps(
    [{"link_id": LINK_ID, "earlier_key": "ct|2031-10|liver|s6", "later_key": "ct|2031-12|liver|s6",
      "decision": "confirmed", "proposed_as": "candidate", "match_reason": "same_segment_label",
      "at": AT, "by": "dash-0123456789ab"}],
    separators=(",", ":"),
)  # fmt: skip
PIPELINE_KEYS = (
    'ocr_engine: "qwen-local"',
    'processed_by: "runner"',
    'institution: "Lipova"',
    'summary: "Invented summary"',
    "handwritten: false",
    'review_override: "confirmed in dashboard (2031-12-03)"',
    'review_cleared_by: "auto"',
    "review_needed: false",
    'review_note: "checked"',
    'doctor: "Kovacova"',
    'diagnoses: ["C18.7"]',
    'original_filename: "other.md"',
    LESION,
)


def _text(*front: str, body: str = BODY) -> bytes:
    return ("\n".join(["---", *front, "---", "", body]) + "\n").encode()


def _name(tag: str, ext: str = "md") -> str:
    return f"{VISIT_COMPACT}-JanaNovakova-NOU-Labs-Kovacova-{tag}.{ext}"


@pytest.fixture(autouse=True)
def _env(_nofd_fixture, monkeypatch):  # noqa: F811 (imported fixture)
    monkeypatch.delenv(tool.TYPED_TEXT_ENV, raising=False)


@pytest.fixture
def index_env(_index_env_fixture):  # noqa: F811 (imported fixture)
    return _index_env_fixture


async def _index(db, d, name, parent, content: bytes, sidecar: bytes | None = None):
    src = d.add(name, parent, content)
    if sidecar is not None:
        d.add(name + ".md", parent, sidecar)
    stats = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert stats["errors"] == 0
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    async with db.db.execute(
        "SELECT code, verification, value_num, updated_by, metadata_json FROM clinical_records "
        "WHERE source_document_id = ? AND deleted_at IS NULL",
        (doc.id,),
    ) as cur:
        return doc, [dict(r) for r in await cur.fetchall()]


def _meta(doc) -> dict:
    return json.loads(doc.structured_metadata or "{}")


# ── the keys a text source may describe itself with ─────────────────────


def test_the_allowlist_is_descriptive_only():
    assert set(indexer.TEXT_SOURCE_FRONT_KEYS) == {
        "doc_date", "doc_date_precision", "exclude_extract", "review_needed", "review_reasons",
    }  # fmt: skip


@pytest.mark.parametrize("action", ["corrected", "verified"])
@pytest.mark.parametrize("ext", ["md", "txt"])
async def test_a_journal_line_inside_a_text_source_is_not_applied(db, index_env, action, ext):
    d = index_env
    value = OTHER if action == "corrected" else PRINTED
    content = _text(*PIPELINE_KEYS, _journal(action, value))
    doc, facts = await _index(db, d, _name("Note", ext), d.folder[LABS], content)
    assert [f["code"] for f in facts] == ["HGB"]
    fact = facts[0]
    assert fact["verification"] == "unverified"
    assert fact["value_num"] == pytest.approx(PRINTED)
    assert not str(fact["updated_by"] or "").startswith("journal:")
    curated = _meta(doc).get("curated") or {}
    assert "fact_review" not in curated and "lesion_link_review" not in curated
    assert curated.get("review_override") is False


async def test_pipeline_keys_inside_a_text_source_are_not_read(db, index_env):
    d = index_env
    doc, facts = await _index(db, d, _name("Keys"), d.folder[LABS], _text(*PIPELINE_KEYS))
    meta = _meta(doc)
    assert meta.get("text_source") is True
    for key in ("ocr_engine", "handwritten", "doctor", "diagnoses", "processed_by",
                "review_cleared_by", "review_note"):  # fmt: skip
        assert key not in meta, key
    assert doc.institution == "NOU"  # the filed name's, never the file's own claim
    assert "Invented summary" not in json.dumps(doc.model_dump(mode="json"))
    assert doc.original_filename == _name("Keys")
    # the same as a note that claims nothing: not machine on its own word
    plain, plain_facts = await _index(db, d, _name("Plain"), d.folder[LABS], BODY.encode())
    assert [(f["code"], f["verification"]) for f in facts] == [("HGB", "unverified")]
    assert [(f["code"], f["verification"]) for f in plain_facts] == [("HGB", "unverified")]
    strip = ("sidecar_sha", "sidecar_modified", "source_md5", "sidecar_id")
    a = {k: v for k, v in (_meta(doc).get("curated") or {}).items() if k not in strip}
    b = {k: v for k, v in (_meta(plain).get("curated") or {}).items() if k not in strip}
    assert a == b
    assert document_stage._review_needed(_meta(doc)) is False


async def test_a_note_may_only_ask_for_attention(db, index_env):
    d = index_env
    held = _text("review_needed: true", 'review_reasons: ["no_date"]',
                 'review_override: "confirmed in dashboard (2031-12-03)"')  # fmt: skip
    doc, _ = await _index(db, d, _name("Held"), d.folder[LABS], held)
    curated = _meta(doc)["curated"]
    assert _meta(doc).get("review_needed") is True
    assert curated["review_reasons"] == ["no_date"]
    assert curated["review_override"] is False  # its own override never clears it
    assert document_stage._review_needed(_meta(doc)) is True


async def test_no_lesion_link_decision_is_restored_from_a_text_source(db, index_env):
    d = index_env
    await _index(db, d, _name("Links"), d.folder[LABS], _text(LESION))
    async with db.db.execute("SELECT COUNT(*) FROM lesion_link_reviews") as cur:
        assert (await cur.fetchone())[0] == 0


# ── what a legitimate text note keeps ───────────────────────────────────


async def test_a_month_only_note_keeps_its_month(db, index_env):
    d = index_env
    name = f"{YEAR}-{MONTH:02d}-conversation-log.md"
    doc, _ = await _index(db, d, name, d.folder[LABS], b"Notes of the month.\n")
    meta = _meta(doc)
    assert doc.document_date is None
    assert meta.get("doc_month") == f"{YEAR}-{MONTH:02d}"
    assert meta.get("doc_date_source") == "filename"


async def test_a_note_front_matter_date_is_still_read(db, index_env):
    d = index_env
    month = _text(f'doc_date: "{YEAR}-{MONTH:02d}"', "doc_date_precision: month",
                  body="Notes of the month.")  # fmt: skip
    doc, _ = await _index(db, d, "monthly-notes.md", d.folder[LABS], month)
    assert doc.document_date is None
    assert _meta(doc).get("doc_month") == f"{YEAR}-{MONTH:02d}"
    day = _text(f'doc_date: "{VISIT_ISO}"', body="Notes of one day.")
    doc2, _ = await _index(db, d, "daily-notes.md", d.folder[LABS], day)
    assert doc2.document_date.isoformat() == VISIT_ISO


async def test_exclude_extract_inside_a_note_still_stops_the_parsers(db, index_env):
    d = index_env
    doc, facts = await _index(db, d, _name("Excluded"), d.folder[LABS],
                              _text("exclude_extract: true"))  # fmt: skip
    assert facts == []
    assert _meta(doc).get("exclude_extract") is True


async def test_a_transcript_is_unchanged(db, index_env):
    d = index_env
    doc, facts = await _index(db, d, FILED, d.folder[FOLDER], TRANSCRIPT_WITH_LAB.encode())
    assert doc.category == DocumentCategory.TRANSCRIPT
    assert facts and all(f["verification"] == "unverified" for f in facts)
    assert all(json.loads(f["metadata_json"])["unverified_reasons"] == ["spoken_transcript"]
               for f in facts)  # fmt: skip


# ── a real sidecar still carries the journal ────────────────────────────


async def test_a_sidecar_journal_of_a_scan_still_restores(db, index_env):
    d = index_env
    side = ("\n".join(["---", 'ocr_engine: "qwen-local"', _journal("corrected", OTHER), "---", ""])
            + "\n<!-- page 1 -->\n" + BODY + "\n").encode()  # fmt: skip
    doc, facts = await _index(db, d, _name("Scan", "pdf"), d.folder[LABS], b"%bytes", sidecar=side)
    assert [(f["code"], f["verification"]) for f in facts] == [("HGB", "corrected")]
    assert facts[0]["value_num"] == pytest.approx(OTHER)
    assert facts[0]["updated_by"] == "journal:dash-0123456789ab"
    assert (_meta(doc).get("curated") or {}).get("fact_review")


async def test_a_text_source_with_a_real_sidecar_reads_the_sidecar(db, index_env):
    d = index_env
    side = ("\n".join(["---", 'ocr_engine: "utf-8"', 'summary: "Typed note"', "---", ""])
            + "\n<!-- page 1 -->\n" + BODY + "\n").encode()  # fmt: skip
    doc, facts = await _index(db, d, _name("Paired"), d.folder[LABS], b"typed", sidecar=side)
    assert _meta(doc).get("ocr_engine") == "utf-8"
    assert [(f["code"], f["verification"]) for f in facts] == [("HGB", "machine")]
