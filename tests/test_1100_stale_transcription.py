# ruff: noqa: F811  (pytest fixtures imported from test_clinical_extract)
"""#1100: a re-extraction no longer keeps rows whose transcription reason is gone.

The #819 union keeps an unprotected ``llm-clinical*`` row the re-run did not
return. When the row was unverified only because of the source's
transcription (``handwritten``, ``cowork_ocr``, ``ocr_uncertain``) and the
current source no longer reports that reason for the row's page, the row is
stale: it goes, counted ``removed_stale_transcription``. Verified rows stay.

Synthetic data only: the documents are the worked examples of the extractor
prompt (invented values, dates 2027+); the local model is always mocked.
"""

from __future__ import annotations

import ast
import inspect
import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_extract import (  # noqa: F401  (fixtures)
    CATEGORY,
    DAY,
    DOB,
    DOC_A,
    PAGES_A,
    _vocab,
    model_chat,
    seeded,
)
from tests.test_clinical_rerun_union import _kind, _llm

PAGES = list(enumerate(PAGES_A, 1))


async def _extract(db, reason, reason_pages=None):
    with local_only("test"):
        return lx.extract_document(
            PAGES, vocab=await _vocab(db), report_date=DAY, birth_dates={DOB}, chat=model_chat,
            document_category=CATEGORY, source_reason=reason, source_reason_pages=reason_pages,
        )  # fmt: skip


async def _store(db, items, source):
    return await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_A, items=items, document_date=DAY,
        birth_dates={DOB}, model="mock-model", source=source,
    )  # fmt: skip


def _reasons(row) -> list:
    return json.loads(row.get("metadata_json") or "{}").get("unverified_reasons") or []


async def _records(db):
    return [r for r in await _llm(db, "clinical_records") if r["code"]]


# ── the case of the issue: handwritten → printed ───────────────────────


async def test_flipped_sidecar_removes_the_stale_row_and_keeps_the_verified_one(seeded):
    db = seeded
    old = (await _extract(db, "handwritten"))["items"]
    await _store(db, old, clinical_store.source_state("handwritten", None, PAGES))
    rows = await _records(db)
    assert len(rows) >= 3 and all("handwritten" in _reasons(r) for r in rows)
    verified, stale = rows[0], rows[1]
    await db.db.execute(
        "UPDATE clinical_records SET verification = 'verified' WHERE id = ?", (verified["id"],)
    )
    await db.db.commit()

    # the sidecar now says printed: the re-run returns everything except the
    # two rows above (sampling), now without the handwritten reason
    new = (await _extract(db, None))["items"]
    omit = {clinical_store.UNION_KEYS["record"](r) for r in (verified, stale)}
    rerun = [i for i in new if not omit & set(clinical_store._item_keys(i))]
    assert len(rerun) < len(new)
    res = await _store(db, rerun, clinical_store.source_state(None, None, PAGES))

    active = {r["id"]: r for r in await _llm(db, "clinical_records")}
    assert verified["id"] in active  # protected rows are never touched
    assert stale["id"] not in active  # the stale unverified row went
    assert not [r for r in active.values()
                if r["id"] != verified["id"] and "handwritten" in _reasons(r)]  # fmt: skip
    stat = clinical_store._record_stat(stale)  # biomarkers or lesions
    counts = res["stored"][stat]
    assert counts["removed_stale_transcription"] >= 1
    assert counts["removed_stale_transcription"] <= counts["removed"]
    assert not counts.get("kept_missing_in_rerun")
    assert res["rerun"][stat]["removed_stale_transcription"] >= 1
    assert res["warnings"] == []
    gone = await db.db.execute(
        "SELECT deleted_at, deleted_by FROM clinical_records WHERE id = ?", (stale["id"],)
    )
    deleted_at, deleted_by = await gone.fetchone()
    assert deleted_at and deleted_by  # soft delete only, never a hard delete


async def test_an_empty_rerun_after_the_flip_removes_every_stale_row(seeded):
    db = seeded
    old = (await _extract(db, "handwritten"))["items"]
    await _store(db, old, clinical_store.source_state("handwritten", None, PAGES))
    before = await _records(db)
    res = await _store(db, [], clinical_store.source_state(None, None, PAGES))
    assert await _records(db) == []
    stale = sum(c.get("removed_stale_transcription", 0) for c in res["stored"].values())
    assert stale >= len(before)
    assert not sum(c.get("kept_missing_in_rerun", 0) for c in res["stored"].values())


# ── the #819 rule still holds where the reason is unchanged or unknown ──


async def test_unchanged_source_still_keeps_missing_rows(seeded):
    db = seeded
    old = (await _extract(db, "handwritten"))["items"]
    source = clinical_store.source_state("handwritten", None, PAGES)
    await _store(db, old, source)
    before = {r["id"] for r in await _records(db)}
    res = await _store(db, [], source)
    assert {r["id"] for r in await _records(db)} == before
    assert not sum(c.get("removed_stale_transcription", 0) for c in res["stored"].values())


async def test_without_a_source_every_missing_row_is_kept_as_before(seeded):
    db = seeded
    await _store(db, (await _extract(db, "handwritten"))["items"], None)
    before = {r["id"] for r in await _records(db)}
    await _store(db, [], None)
    assert {r["id"] for r in await _records(db)} == before


async def test_handwritten_pages_decide_per_page(seeded):
    db = seeded
    old = (await _extract(db, "handwritten"))["items"]
    await _store(db, old, clinical_store.source_state("handwritten", None, PAGES))
    by_page = {}
    for r in await _llm(db, "clinical_records"):
        by_page.setdefault(r["page_number"], set()).add(r["id"])
    assert set(by_page) >= {1, 2}
    # the corrected sidecar: handwritten on page 2 only
    await _store(db, [], clinical_store.source_state("handwritten", [2], PAGES))
    active = {r["id"] for r in await _llm(db, "clinical_records")}
    assert by_page[2] <= active  # still handwritten there: kept as missing
    assert not (by_page[1] & active)  # page 1 is printed now: stale rows went


async def test_rows_without_a_transcription_reason_are_untouched(seeded):
    db = seeded
    items = (await _extract(db, None))["items"]
    source = clinical_store.source_state(None, None, PAGES)
    await _store(db, items, source)
    before = {r["id"] for r in await _llm(db, "clinical_records")}
    keep = _kind(items, "diagnoses")
    res = await _store(db, keep, source)
    assert before <= {r["id"] for r in await _llm(db, "clinical_records")}
    assert not sum(c.get("removed_stale_transcription", 0) for c in res["stored"].values())


# ── the rule itself ─────────────────────────────────────────────────────


def _row(reasons, page=1, evidence="Zentrolux 5 mg", verification="unverified"):
    return {"page_number": page, "evidence": evidence, "verification": verification,
            "metadata_json": json.dumps({"unverified_reasons": reasons})}  # fmt: skip


def test_stale_transcription_rule():
    printed = clinical_store.source_state(None, None, [(1, "Zentrolux 5 mg denne")])
    hand = clinical_store.source_state("handwritten", None, [(1, "x")])
    assert clinical_store.stale_transcription(_row(["handwritten"]), printed)
    assert clinical_store.stale_transcription(_row(["cowork_ocr", "handwritten"]), printed)
    assert not clinical_store.stale_transcription(_row(["handwritten"]), hand)
    assert not clinical_store.stale_transcription(_row(["handwritten"]), None)  # unknown source
    assert not clinical_store.stale_transcription(_row(["date_not_printed"]), printed)
    assert not clinical_store.stale_transcription(_row([]), printed)
    # verified / corrected rows are never stale
    for v in ("verified", "corrected"):
        assert not clinical_store.stale_transcription(_row(["handwritten"], verification=v),
                                                      printed)  # fmt: skip
    # one reason still holding keeps the row
    assert not clinical_store.stale_transcription(
        _row(["handwritten", "cowork_ocr"]), clinical_store.source_state("cowork_ocr")
    )
    # an unreadable page keeps a page-limited reason (fail closed)
    limited = clinical_store.source_state("handwritten", [2])
    assert not clinical_store.stale_transcription(_row(["handwritten"], page=None), limited)
    assert clinical_store.stale_transcription(_row(["handwritten"], page=1), limited)


def test_ocr_uncertain_goes_only_when_its_evidence_left_the_page():
    row = _row(["ocr_uncertain"], evidence="Zentrolux [?] mg")
    still = clinical_store.source_state(None, None, [(1, "a\nZentrolux [?] mg\nb")])
    reread = clinical_store.source_state(None, None, [(1, "a\nZentrolux 5 mg\nb")])
    assert not clinical_store.stale_transcription(row, still)
    assert clinical_store.stale_transcription(row, reread)
    # unknown page text, or a page the text does not hold: kept
    assert not clinical_store.stale_transcription(row, clinical_store.source_state(None))
    assert not clinical_store.stale_transcription(
        row, clinical_store.source_state(None, None, [(2, "Zentrolux 5 mg")])
    )


def test_the_write_job_passes_the_current_source():
    """Lock: the clinical write job hands ``store_document`` the document's
    current source (#1100), built from the same helpers as the extraction."""
    tree = ast.parse(inspect.getsource(tool._clinical_job))
    calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "store_document"
    ]  # fmt: skip
    assert len(calls) == 1
    [source] = [k.value for k in calls[0].keywords if k.arg == "source"]
    text = ast.unparse(source)
    assert "source_state" in text and "_source_reason(" in text
    assert "_source_reason_pages(" in text


def test_totals_fields_equal_the_store_fields():
    assert tool._RERUN_TOTAL_FIELDS == clinical_store.RERUN_FIELDS
