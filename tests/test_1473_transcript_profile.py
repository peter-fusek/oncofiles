"""Clinical extraction from visit transcripts: the ``transcript`` request (#1473).

A recorded doctor's visit (DocumentType ``Transcript``) is read with its own
request: turn lines, worked examples of invented dialogue, evidence verbatim
from the spoken words (one passage or up to four pieces joined by " ... "), a
relative time copied as said and never turned into a day. The verifier holds
it to the printed-document bar (every returned token and every kept date
inside the evidence, numbers whole, no birth date, no document date lent) and
every item stays ``unverified`` with ``spoken_transcript``.

Synthetic data only: invented speakers, drugs, regimens, values and dates
(2027+); the local model is always mocked.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated import verifier_exercise as vx
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import PRIMARY_TEST_UUID, request_page

DOB = "2027-01-02"  # invented
DAY = "2027-12-01"  # the visit date (file name) of the seeded transcript
DOC_T = 14731
ANSWERS = dict(lx.TRANSCRIPT_EXAMPLES)
SPOKEN = "spoken_transcript"

# The transcript request, locked like the others (digits spelled as letters,
# 0-9 -> g-p, so the lock carries no digit runs).
_HEX = str.maketrans("0123456789", "ghijklmnop")
V22_TRANSCRIPT_PROMPT_SHA256 = "ccceocniepmfebepmbidcgdjfhjamomkpfbnmgdfionopleoldadiajegeobacni"
V22_TRANSCRIPT_FORMAT_SHA256 = "jfaabbbndagdpjjdmbdenhnmghifnmehpibalghfjgbfllfgofomlhjafoiidadk"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().translate(_HEX)


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


def _spoken(cand: dict, page: str, vocab, **kw):
    return vc.verify_spoken_item(
        {**cand, "page_number": 1}, index=vx.PageIndex(page), vocab=vocab,
        birth_dates={DOB}, **kw,
    )  # fmt: skip


def _cand(kind: str, **raw) -> dict:
    cand, why = lx.normalize_item(kind, raw, lx.TRANSCRIPT)
    assert why is None, why
    return cand


# ── profile, request, schema ────────────────────────────────────────────


@pytest.mark.parametrize("patient_type", [None, "oncology", "general"])
def test_a_transcript_gets_the_transcript_profile_for_any_patient(patient_type):
    assert lx.profile_for(patient_type, "transcript") == lx.TRANSCRIPT
    assert lx.profile_for(patient_type, "report") != lx.TRANSCRIPT
    assert lx.page_profiles(lx.TRANSCRIPT, "[00:00:01] Speaker 1: CT 3.4.2027:") == (lx.TRANSCRIPT,)


def test_the_transcript_request_is_locked_and_reads_turn_lines():
    prompt = lx.TRANSCRIPT_SYSTEM_PROMPT
    assert _digest(prompt.encode()) == V22_TRANSCRIPT_PROMPT_SHA256
    fmt = json.dumps(lx.RESPONSE_FORMATS[lx.TRANSCRIPT], sort_keys=True).encode()
    assert _digest(fmt) == V22_TRANSCRIPT_FORMAT_SHA256
    assert "[hh:mm:ss] Speaker N: words" in prompt and '" ... "' in prompt
    assert "when_as_spoken" in prompt
    assert lx.SYSTEM_PROMPTS[lx.TRANSCRIPT] is prompt
    assert "lesions" not in lx.PROFILE_KINDS[lx.TRANSCRIPT]
    assert lx.extractor_version(False) == lx.CLINICAL_V28 == "llm-clinical-v28"
    assert lx.extractor_version(True) == lx.CLINICAL_V29 == "llm-clinical-v29"
    assert lx.EXTRACTOR_VERSION == lx.CLINICAL_V28  # tests run without the crop env


def test_only_the_transcript_request_asks_for_a_relative_time():
    for profile, fmt in lx.RESPONSE_FORMATS.items():
        props = fmt["json_schema"]["schema"]["properties"]
        has = any("when_as_spoken" in k["items"]["properties"] for k in props.values())
        assert has == (profile == lx.TRANSCRIPT), profile
    for profile, prompt in lx.SYSTEM_PROMPTS.items():
        assert ("when_as_spoken" in prompt) == (profile == lx.TRANSCRIPT), profile
    raw = {"description_as_printed": "Kontrola", "when_as_spoken": "o týždeň",
           "evidence": "Kontrola o týždeň"}  # fmt: skip
    # another request never keeps the field, so its planned item has no date
    assert lx.normalize_item("planned", raw)[1] == "missing_required"
    cand, why = lx.normalize_item("planned", raw, lx.TRANSCRIPT)
    assert why is None and cand["when_as_spoken"] == "o týždeň"


def test_every_transcript_example_is_spoken_turn_lines():
    for page, _ in lx.TRANSCRIPT_EXAMPLES:
        turns = vx.parse_turns(page)
        assert turns and all(t.seconds is not None for t in turns)
        assert vx.model_text(turns) == page  # the model reads exactly the example's shape


# ── the worked examples verify ──────────────────────────────────────────


async def test_every_transcript_example_verifies_without_a_drop(db):
    """Each example item passes every printed-document check; what is left is
    the transcript source reason, plus ``date_missing`` where no day is said
    (a biomarker never takes a document date; a relative time)."""
    vocab = await _vocab(db)
    seen = 0
    for page, answer in lx.TRANSCRIPT_EXAMPLES:
        for kind, raws in answer.items():
            for raw in raws:
                item, why = _spoken(_cand(kind, **raw), page, vocab)
                assert why is None, (kind, why)
                seen += 1
                undated = kind == "biomarkers" and not raw.get("date_as_printed")
                expected = [SPOKEN, "date_missing"] if undated else [SPOKEN]
                if raw.get("when_as_spoken"):
                    expected = ["date_missing", SPOKEN]
                assert sorted(item["reasons"]) == sorted(expected), (kind, item["reasons"])
                assert item["verification"] == "unverified"
                if raw.get("date_as_printed"):
                    assert item["dates"], kind  # a said full date is kept
    assert seen >= 14


# ── the verifier's transcript rules ─────────────────────────────────────


async def test_a_relative_time_stays_undated(db):
    vocab = await _vocab(db)
    page = lx._TEX1
    item, _ = _spoken(_cand("planned", what="cycle", description_as_printed="Ďalší cyklus",
                            when_as_spoken="o dva týždne",
                            evidence="Ďalší cyklus o dva týždne"), page, vocab)  # fmt: skip
    assert item["dates"] == {} and "date_missing" in item["reasons"]
    # a model that puts the relative words into the date field gets no day either
    item, _ = _spoken(_cand("planned", what="cycle", description_as_printed="Ďalší cyklus",
                            date_as_printed="o dva týždne",
                            evidence="Ďalší cyklus o dva týždne"), page, vocab)  # fmt: skip
    assert item["dates"] == {} and "date_unparsed" in item["reasons"]


async def test_a_date_not_said_inside_the_evidence_is_not_kept(db):
    vocab = await _vocab(db)
    item, _ = _spoken(_cand("procedures", type="surgery",
                            description_as_printed="resekcia pečene",
                            date_as_printed="2.8.2027",
                            evidence="Operácia, tá resekcia pečene"), lx._TEX2, vocab)  # fmt: skip
    assert item["dates"] == {} and "date_not_in_evidence" in item["reasons"]


async def test_a_birth_date_is_never_kept(db):
    vocab = await _vocab(db)
    page = "[00:00:05] Speaker 1: Operácia slepého čreva bola 2.1.2027 v nemocnici."
    cand = _cand(
        "procedures",
        type="surgery",
        description_as_printed="Operácia slepého čreva",
        date_as_printed="2.1.2027",
        evidence="Operácia slepého čreva bola 2.1.2027",
    )
    item, _ = _spoken(cand, page, vocab)
    assert item["dates"] == {} and "birth_date" in item["reasons"]


async def test_no_document_date_is_lent(db):
    """A biomarker on a pathology report takes the document date; said in a
    visit it never does, even when the caller knows the visit date."""
    vocab = await _vocab(db)
    raw = dict(ANSWERS[lx._TEX3]["biomarkers"][0])
    with local_only("test"):
        out = lx.extract_document(
            [(1, lx._TEX3)], vocab=vocab, report_date=DAY, birth_dates={DOB},
            chat=_model_chat, profile=lx.ONCOLOGY, document_category="transcript",
        )  # fmt: skip
    marker = next(it for it in out["items"] if it["kind"] == "biomarkers")
    assert marker["fields"]["marker_as_printed"] == raw["marker_as_printed"]
    assert marker["dates"] == {} and "date_missing" in marker["reasons"]
    assert all(not it["dates"] or it["dates"]["date"]["printed"] for it in out["items"])


async def test_a_paraphrased_evidence_is_dropped(db):
    vocab = await _vocab(db)
    for evidence in (
        "dnes dostanete šiestu dávku Kalvoridínu",  # reworded
        "dnes bude šiesty cyklus ... štvrtý cyklus",  # a piece too short / not said
        "Ďalší cyklus o dva týždne ... dnes bude šiesty cyklus, Kalvoridín",  # wrong order
    ):
        item, why = _spoken(_cand("cycles", cycle_as_printed="šiesty cyklus",
                                  evidence=evidence), lx._TEX1, vocab)  # fmt: skip
        assert item is None and why in ("evidence_not_on_page", "evidence_piece_too_short"), (
            evidence,
            why,
        )


async def test_copied_times_and_speaker_labels_are_stripped(db):
    vocab = await _vocab(db)
    for evidence in (
        "[00:02:15] Speaker 1: Áno, dnes bude šiesty cyklus",
        "Speaker 1: Áno, dnes bude šiesty cyklus",
    ):
        item, why = _spoken(_cand("cycles", cycle_as_printed="šiesty cyklus",
                                  status="administered", evidence=evidence),
                            lx._TEX1, vocab)  # fmt: skip
        assert why is None and item["evidence"] == "Áno, dnes bude šiesty cyklus"
        assert item["reasons"] == [SPOKEN]


async def test_evidence_of_pieces_from_nearby_turns(db):
    vocab = await _vocab(db)
    raw = ANSWERS[lx._TEX3]["cycles"][0]
    item, why = _spoken(_cand("cycles", **raw), lx._TEX3, vocab)
    assert why is None
    assert item["derived"]["evidence_pieces"] == 2
    assert item["derived"]["evidence_match"] == "spoken"
    assert item["reasons"] == [SPOKEN]  # regimen and reason each inside one piece
    pieces = " ... ".join(["Áno, HER2 vyšiel negatívny"] * (vx.MAX_EVIDENCE_PIECES + 1))
    item, why = _spoken(_cand("cycles", cycle_as_printed="x", evidence=pieces), lx._TEX3, vocab)
    assert item is None and why == "evidence_too_many_pieces"


async def test_a_token_not_said_in_the_evidence_is_flagged(db):
    vocab = await _vocab(db)
    item, _ = _spoken(_cand("medications", drug_as_printed="Kalvoridín", dose_as_printed="58",
                            evidence="Kalvoridín 85 miligramov"), lx._TEX1, vocab)  # fmt: skip
    assert "dose_not_in_evidence" in item["reasons"]
    item, _ = _spoken(_cand("treatment_courses", regimen_as_printed="DORVEX",
                            evidence="pokračujeme v liečbe KALTREM"), lx._TEX1, vocab)  # fmt: skip
    assert "regimen_not_in_evidence" in item["reasons"]


async def test_spoken_transcript_is_always_a_reason(db):
    vocab = await _vocab(db)
    for source_reason in (None, "handwritten"):
        item, _ = _spoken(_cand("diagnoses", text_as_printed="adenokarcinóm hrubého čreva",
                                evidence="Je to adenokarcinóm hrubého čreva"),
                          lx._TEX2, vocab, source_reason=source_reason)  # fmt: skip
        assert SPOKEN in item["reasons"] and item["verification"] == "unverified"


# ── the document path ───────────────────────────────────────────────────

_seen_systems: list[str] = []
_seen_texts: list[str] = []


def _model_chat(system, user, info=None, **kw):
    """The mocked local model: the worked-example answer of the page it reads."""
    _seen_systems.append(system)
    page = request_page(user, ANSWERS)
    _seen_texts.append(page)
    if info is not None:
        info["finish_reason"] = "stop"
    return json.dumps(ANSWERS.get(page, {k: [] for k in lx.PROFILE_KINDS[lx.TRANSCRIPT]}),
                      ensure_ascii=False)  # fmt: skip


def _exported(page: str) -> str:
    """The example as a speech-to-text app exports it: a speaker / time marker
    alone on its line (``Speaker 2 0:10:07``, or ``00:10:02 Jana`` for a
    renamed speaker), the words on the next line."""
    lines = []
    for t in vx.parse_turns(page):
        h, rest = divmod(t.seconds, 3600)
        m, s = divmod(rest, 60)
        if t.speaker is not None:
            lines += [f"Speaker {t.speaker} {h}:{m:02d}:{s:02d}", t.text, ""]
        else:  # "[00:10:02] Jana: words" -> a renamed speaker's marker line
            name, _, words = t.text.partition(": ")
            lines += [f"{h:02d}:{m:02d}:{s:02d} {name}", words, ""]
    return "\n".join(lines)


async def test_a_transcript_document_is_read_as_turn_lines_with_its_request(db):
    vocab = await _vocab(db)
    _seen_systems.clear()
    _seen_texts.clear()
    visit = [lx._TEX1, lx._TEX3]
    pages = list(enumerate((_exported(p) for p in visit), start=1))
    with local_only("test"):
        out = lx.extract_document(
            pages, vocab=vocab, report_date=DAY, birth_dates={DOB}, chat=_model_chat,
            profile=lx.GENERAL, source_reason=SPOKEN, document_category="transcript",
        )  # fmt: skip
    assert out["profile"] == lx.TRANSCRIPT
    assert set(_seen_systems) == {lx.TRANSCRIPT_SYSTEM_PROMPT}
    assert _seen_texts == visit  # the model saw one line per turn
    want = sum(len(v) for p in visit for v in ANSWERS[p].values())
    assert len(out["items"]) == want and not out["dropped"]
    assert all(it["verification"] == "unverified" for it in out["items"])
    assert all(SPOKEN in it["reasons"] for it in out["items"])
    assert out["pages_not_assessed"] == []


async def test_two_parts_returning_one_item_keep_it_once(db):
    vocab = await _vocab(db)
    raw = ANSWERS[lx._TEX2]["diagnoses"][0]
    cand = {**_cand("diagnoses", **raw), "page_number": 1}
    dropped = Counter()

    def verify(c, index, number):
        return vc.verify_spoken_item(c, index=index, vocab=vocab, birth_dates={DOB})

    items = lx._verify_spoken([cand, dict(cand)], lx._TEX2, 1, verify, dropped)
    assert len(items) == 1 and dropped == {"diagnoses:duplicate": 1}


async def test_a_cycle_named_only_by_a_spoken_regimen_gets_a_derived_course(db):
    """#799: a postponed cycle said with its regimen and no course elsewhere in
    the visit links to a course derived from that spoken name (unverified)."""
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, 'transcript', 'text/plain', 1, ?, ?, '{}', ?)",
        (DOC_T, f"gdrive:g{DOC_T}", "t.txt", "t.txt", PRIMARY_TEST_UUID, f"g{DOC_T}", DAY),
    )
    await db.db.commit()
    vocab = await _vocab(db)
    with local_only("test"):
        out = lx.extract_document(
            [(1, lx._TEX3)], vocab=vocab, report_date=DAY, birth_dates={DOB},
            chat=_model_chat, source_reason=SPOKEN, document_category="transcript",
        )  # fmt: skip
    res = await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_T, items=out["items"],
        document_date=DAY, birth_dates={DOB}, model="mock-model",
    )  # fmt: skip
    assert "cycle_without_course" not in res.get("dropped", {})
    async with db.db.execute(
        "SELECT regimen_printed, verification, metadata_json FROM treatment_courses "
        "WHERE patient_id = ? AND source_document_id = ? AND deleted_at IS NULL",
        (PRIMARY_TEST_UUID, DOC_T),
    ) as cur:
        courses = [dict(r) for r in await cur.fetchall()]
    assert [c["regimen_printed"] for c in courses] == ["DORVEX"]
    assert courses[0]["verification"] == "unverified"
    assert (
        clinical_store.DERIVED_REASON
        in json.loads(courses[0]["metadata_json"])["unverified_reasons"]
    )
