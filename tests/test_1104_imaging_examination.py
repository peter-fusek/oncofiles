"""The imaging examination is the anchor (#1104, llm-clinical-v13, verifier 7).

* an examination is identified by modality + body region as printed + date as
  printed (day or month); a less specific mention resolves to the one
  examination it can only mean, never a pick (``curated.imaging_exam``);
* a lesion / finding / conclusion is dated by its examination: the date must
  be printed in its ``date_evidence`` (the block heading counts); the visit's
  date is never lent to a quoted examination;
* ``context`` = this_examination | quoted_examination | history follows the
  document category (a request is history);
* one imaging procedure row per examination and document; every imaging fact
  links to it (``metadata.imaging_procedure_id``);
* read time only, nothing deleted: radiology report > visit-report quote >
  request epicrisis; identical quotes collapse into one with ``sources``;
* ``imaging_overview``: one entry per examination, documents by role, flags
  ``result_only_quoted`` and ``remeasured_prior``.

Synthetic data only: invented pages dated 2031, built from named constants.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store, imaging_exam, scorecard
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import clinical_facts as cf
from tests.helpers import PRIMARY_TEST_UUID

DOB = "2030-01-02"  # invented
EXAM_DAY, EXAM_PRINTED = "2031-01-09", "9.1.2031"
LATER_DAY, LATER_PRINTED = "2031-04-02", "2.4.2031"
ORGAN, SEGMENT, SIZE, LATER_SIZE, PRIOR = "Hepar", "S6", "24", "18", "20"
REPORT_EXAM, QUOTE_EXAM, REQUEST_EXAM = "CT hrudníka a brucha", "CT reštaging", "CT staging"
LESION_LINE = f"{ORGAN}: v {SEGMENT} uzol {SIZE} mm."
CONCLUSION = "stacionárny nález"

REPORT = "\n".join([
    f"{REPORT_EXAM} zo dňa {EXAM_PRINTED}",
    LESION_LINE,
    f"Záver: {CONCLUSION}.",
])  # fmt: skip
REPORT_LINES = REPORT.splitlines()


def _quote(visit: str) -> str:
    return "\n".join([
        f"Ambulantná kontrola {visit}",
        f"{QUOTE_EXAM} {EXAM_PRINTED}:",
        "Pľúca bez ložísk.",
        LESION_LINE,
        "Pokračovať v liečbe.",
    ])  # fmt: skip


QUOTE_A, QUOTE_B = _quote("3.2.2031"), _quote("3.3.2031")
REQUEST = "\n".join([
    "Žiadanka o vyšetrenie: CT hrudníka a brucha",
    f"Epikríza: {REQUEST_EXAM} {EXAM_PRINTED} - {LESION_LINE}",
])  # fmt: skip
LATER = "\n".join([
    f"{REPORT_EXAM} zo dňa {LATER_PRINTED}",
    f"{ORGAN}: v {SEGMENT} uzol {LATER_SIZE} mm (pri CT {EXAM_PRINTED} {PRIOR} mm).",
])  # fmt: skip
LATER_LINES = LATER.splitlines()

DOC_REPORT, DOC_QA, DOC_QB, DOC_REQ, DOC_LATER = 11041, 11042, 11043, 11044, 11045
CATEGORY = {DOC_REPORT: "imaging", DOC_QA: "report", DOC_QB: "report", DOC_REQ: "referral",
            DOC_LATER: "imaging"}  # fmt: skip
DOC_DATE = {DOC_REPORT: "2031-01-10", DOC_QA: "2031-02-03", DOC_QB: "2031-03-03",
            DOC_REQ: "2031-04-01", DOC_LATER: "2031-04-03"}  # fmt: skip
PAGE = {DOC_REPORT: REPORT, DOC_QA: QUOTE_A, DOC_QB: QUOTE_B, DOC_REQ: REQUEST, DOC_LATER: LATER}


def _lesion(exam, line, context, evidence, **extra):
    return lx._item(
        "lesions", lesion_as_printed=f"{ORGAN} {SEGMENT}", organ_as_printed=ORGAN,
        segment_as_printed=SEGMENT, size_as_printed=SIZE, unit_as_printed="mm",
        description_as_printed="uzol", exam_as_printed=exam,
        exam_date_as_printed=EXAM_PRINTED, date_evidence=line, context=context,
        evidence=evidence, **extra,
    )  # fmt: skip


def _answer(**lists):
    return {k: lists.get(k, []) for k in lx.ONCOLOGY_DOCUMENT_KINDS}


def _quote_answer(page):
    lines = page.splitlines()
    return _answer(
        lesions=[_lesion(QUOTE_EXAM, lines[1], "quoted_examination", lines[3])],
        findings=[lx._item("findings", site_as_printed="Pľúca", finding_as_printed="bez ložísk",
                           presence="absent", exam_as_printed=QUOTE_EXAM,
                           exam_date_as_printed=EXAM_PRINTED, date_evidence=lines[1],
                           context="quoted_examination", evidence=lines[2])],
    )  # fmt: skip


ANSWERS = {
    REPORT: _answer(
        procedures=[
            lx._item(
                "procedures",
                type="imaging",
                description_as_printed=REPORT_EXAM,
                date_as_printed=EXAM_PRINTED,
                evidence=REPORT_LINES[0],
            )
        ],
        lesions=[_lesion(REPORT_EXAM, REPORT_LINES[0], "this_examination", REPORT_LINES[1])],
        conclusions=[
            lx._item(
                "conclusions",
                text_as_printed=CONCLUSION,
                exam_as_printed=REPORT_EXAM,
                exam_date_as_printed=EXAM_PRINTED,
                date_evidence=REPORT_LINES[0],
                context="this_examination",
                evidence=REPORT_LINES[2],
            )
        ],
    ),  # fmt: skip
    QUOTE_A: _quote_answer(QUOTE_A),
    QUOTE_B: _quote_answer(QUOTE_B),
    REQUEST: _answer(
        lesions=[
            _lesion(
                REQUEST_EXAM, REQUEST.splitlines()[1], "quoted_examination", REQUEST.splitlines()[1]
            ),
        ]
    ),  # fmt: skip
    LATER: _answer(
        lesions=[
            lx._item(
                "lesions",
                lesion_as_printed=f"{ORGAN} {SEGMENT}",
                organ_as_printed=ORGAN,
                segment_as_printed=SEGMENT,
                size_as_printed=LATER_SIZE,
                unit_as_printed="mm",
                description_as_printed="uzol",
                previous_size_as_printed=PRIOR,
                compared_to=f"CT {EXAM_PRINTED}",
                exam_as_printed=REPORT_EXAM,
                exam_date_as_printed=LATER_PRINTED,
                date_evidence=LATER_LINES[0],
                context="this_examination",
                evidence=LATER_LINES[1],
            ),
        ]
    ),  # fmt: skip
}


def chat(system, user, info=None, **kw):
    assert system in lx.SYSTEM_PROMPTS.values()
    if info is not None:
        info["finish_reason"] = "stop"
    # v16: an imaging document's examination request reads the head of the
    # first page; these pages print the examination only in a block heading
    answer = {"examinations": [], **ANSWERS[user.split("\n", 1)[1]]}
    return json.dumps(answer, ensure_ascii=False)


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


async def _store(db, doc_id):
    page, category, day = PAGE[doc_id], CATEGORY[doc_id], DOC_DATE[doc_id]
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{doc_id}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", category,
         PRIMARY_TEST_UUID, f"g{doc_id}", json.dumps(meta), day),
    )  # fmt: skip
    await db.save_ocr_page(doc_id, 1, page, "curated-sidecar")
    await db.db.commit()
    with local_only("test"):
        out = lx.extract_document(
            [(1, page)], vocab=await _vocab(db), report_date=day, birth_dates={DOB}, chat=chat,
            document_category=category,
        )  # fmt: skip
    assert all(i["verification"] == "machine" for i in out["items"]), [
        (i["kind"], i["reasons"]) for i in out["items"]
    ]
    await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=doc_id, items=out["items"],
        document_date=day, birth_dates={DOB}, model="mock-model",
    )  # fmt: skip
    return out


async def _rows(db, table, where=""):
    sql = f"SELECT * FROM {table} WHERE patient_id = ? AND deleted_at IS NULL"
    async with db.db.execute(sql + (f" AND {where}" if where else "") + " ORDER BY id",
                             (PRIMARY_TEST_UUID,)) as cur:  # fmt: skip
        return [dict(r) for r in await cur.fetchall()]


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


def _cand(kind, **fields):
    return {"kind": kind, **dict.fromkeys(lx.KINDS[kind]), "page_number": 1, **fields}


def _verify(vocab, cand, page, category, report_date="2031-02-03"):
    return vc.verify_item(cand, page_text=page, vocab=vocab, report_date=report_date,
                          birth_dates={DOB}, document_category=category)  # fmt: skip


# ── identity ────────────────────────────────────────────────────────────


def test_identity_is_modality_region_and_printed_date():
    ident = imaging_exam.identity(f"{REPORT_EXAM} zo dňa", EXAM_DAY, "day")
    assert (ident["modality"], ident["region"], ident["date"]) == ("CT", "hrudnika brucha",
                                                                   EXAM_DAY)  # fmt: skip
    assert imaging_exam.identity(QUOTE_EXAM, EXAM_DAY, "day")["region"] == ""
    assert imaging_exam.identity("PET/CT", EXAM_DAY, "day")["modality"] == "PET-CT"
    assert imaging_exam.identity("MRI mozgu", EXAM_DAY[:7], "month")["date"] == EXAM_DAY[:7]
    assert imaging_exam.identity("Kontrolné vyšetrenie", EXAM_DAY, "day") is None  # no modality
    assert imaging_exam.identity("CT", EXAM_DAY[:4], "year") is None  # a year is too coarse
    key = imaging_exam.identity(REPORT_EXAM, EXAM_DAY, "day")["key"]
    assert imaging_exam.parse_key(key)["region"] == "hrudnika brucha"


def test_a_less_specific_mention_resolves_only_to_one_examination():
    def ident(name, day, precision="day"):
        return imaging_exam.identity(name, day, precision)

    chest = ident("CT hrudníka", EXAM_DAY)
    bare = ident("CT", EXAM_DAY)
    month = ident("CT", EXAM_DAY[:7], "month")
    canon = imaging_exam.canonical_keys([chest, bare, month])
    assert canon[bare["key"]] == canon[month["key"]] == chest["key"]
    # two examinations of that day with a region: the bare mention stays its own
    head = ident("CT mozgu", EXAM_DAY)
    canon = imaging_exam.canonical_keys([chest, head, bare])
    assert canon[bare["key"]] == bare["key"] and canon[head["key"]] == head["key"]
    # another modality never resolves
    usg = ident("USG", EXAM_DAY)
    assert imaging_exam.canonical_keys([chest, usg])[usg["key"]] == usg["key"]
    a = imaging_exam.examination_id(PRIMARY_TEST_UUID, chest["key"])
    assert a == imaging_exam.examination_id(PRIMARY_TEST_UUID, chest["key"])
    assert a != imaging_exam.examination_id("another-patient", chest["key"])


# ── verifier 7 ──────────────────────────────────────────────────────────


async def test_a_quoted_block_is_dated_by_its_heading_never_by_the_visit(db):
    vocab = await _vocab(db)
    lines = QUOTE_A.splitlines()
    good = _cand("lesions", **{k: v for k, v in ANSWERS[QUOTE_A]["lesions"][0].items()})
    item = _verify(vocab, good, QUOTE_A, "report")
    assert item["verification"] == "machine", item["reasons"]
    assert item["dates"]["date"]["iso"] == EXAM_DAY
    assert item["derived"]["date_source"] == "examination"
    assert item["derived"]["context"] == "quoted_examination"
    assert item["derived"]["examination"]["key"] == f"CT|{EXAM_DAY}|"
    # the date evidence is the visit line: the page's ONE heading naming the
    # examination with that date stands for it (v16, a heading only in Context)
    wrong = {**good, "date_evidence": lines[0]}
    fixed = _verify(vocab, wrong, QUOTE_A, "report")
    assert fixed["verification"] == "machine", fixed["reasons"]
    assert fixed["derived"]["date_evidence_from"] == "page_heading"
    assert fixed["dates"]["date"]["iso"] == EXAM_DAY  # the examination's, never the visit's
    # a date evidence line that is not on the page: the same
    gone = {**good, "date_evidence": f"{QUOTE_EXAM} {EXAM_PRINTED}: extra"}
    assert _verify(vocab, gone, QUOTE_A, "report")["reasons"] == []
    # a date that no heading of that name prints: never rescued
    other_day = {**wrong, "exam_date_as_printed": "2.2.2031"}
    assert "exam_date_not_printed" in _verify(vocab, other_day, QUOTE_A, "report")["reasons"]
    # the examination named without a date: the date of its heading line
    named = {**good, "exam_date_as_printed": None, "date_evidence": None}
    # ... unless two headings of that name print different dates: never a pick
    two = QUOTE_A + f"\n{QUOTE_EXAM} 2.2.2031:"
    out = _verify(vocab, named, two, "report")
    assert "date" not in out["dates"] and "date_missing" in out["reasons"]
    # with its own date given, the one heading of that date stands for it
    assert _verify(vocab, wrong, two, "report")["dates"]["date"]["iso"] == EXAM_DAY
    for category in ("report", "imaging", "referral"):
        out = _verify(vocab, {**named, "context": "quoted_examination"}, QUOTE_A, category)
        assert out["dates"]["date"]["iso"] == EXAM_DAY, category
    # no examination named at all: never the visit date, whatever the category
    undated = {**named, "exam_as_printed": None}
    for category in ("report", "imaging", "referral"):
        cand = {**undated, "context": "quoted_examination"}
        out = _verify(vocab, cand, QUOTE_A, category)
        assert "date" not in out["dates"] and "date_missing" in out["reasons"], category
    # a printed date of its own that contradicts the examination's
    other = {**good, "date_as_printed": "3.2.2031", "evidence": "\n".join(lines[:4])}
    assert "exam_date_conflict" in _verify(vocab, other, QUOTE_A, "report")["reasons"]


async def test_context_follows_the_document_category(db):
    vocab = await _vocab(db)
    report_item = _cand("lesions", **ANSWERS[REPORT]["lesions"][0])
    for category, said, expected in (
        ("imaging", "this_examination", "this_examination"),
        ("imaging", None, "this_examination"),
        ("imaging", "quoted_examination", "quoted_examination"),
        ("report", "this_examination", "quoted_examination"),  # a visit report never reports it
        ("report", "history", "history"),
        ("referral", "this_examination", "history"),  # a request restates history
    ):
        out = _verify(vocab, {**report_item, "context": said}, REPORT, category)
        assert out["derived"]["context"] == expected, (category, said)
    # the report's own undated item still takes the report's date (v12 rule)
    here = {**report_item, "exam_as_printed": None, "exam_date_as_printed": None,
            "date_evidence": None}  # fmt: skip
    out = _verify(vocab, here, REPORT, "imaging", report_date=DOC_DATE[DOC_REPORT])
    assert out["derived"]["date_source"] == "document" and out["verification"] == "machine"
    quoted = _verify(vocab, {**here, "context": "quoted_examination"}, REPORT, "imaging")
    assert "date_missing" in quoted["reasons"]  # a quote in a report: no lent date


async def test_imaging_procedures_get_context_and_identity(db):
    vocab = await _vocab(db)
    proc = _cand("procedures", **ANSWERS[REPORT]["procedures"][0])
    own = _verify(vocab, proc, REPORT, "imaging", report_date=DOC_DATE[DOC_REPORT])
    assert own["derived"]["context"] == "this_examination"
    assert own["derived"]["examination"]["key"] == f"CT|{EXAM_DAY}|hrudnika brucha"
    compared = _verify(vocab, proc, REPORT, "imaging", report_date=DOC_DATE[DOC_LATER])
    assert compared["derived"]["context"] == "quoted_examination"  # outside the report window
    assert _verify(vocab, proc, REPORT, "referral")["derived"]["context"] == "history"


# ── store: one procedure per examination and document ───────────────────


async def test_items_link_to_the_procedure_of_their_examination(db):
    await _store(db, DOC_REPORT)
    await _store(db, DOC_QA)
    procs = await _rows(db, "procedures", "kind = 'imaging'")
    by_doc = {p["source_document_id"]: p for p in procs}
    assert len(procs) == 2 and set(by_doc) == {DOC_REPORT, DOC_QA}
    quote_proc = by_doc[DOC_QA]
    qmeta = json.loads(quote_proc["metadata_json"])
    assert quote_proc["printed_text"] == QUOTE_EXAM and quote_proc["performed_at"] == EXAM_DAY
    assert qmeta["derived_from"] == "examination_block" and qmeta["context"] == "quoted_examination"
    records = await _rows(db, "clinical_records", "record_type = 'imaging'")
    for r in records:
        meta = json.loads(r["metadata_json"])
        assert meta["imaging_procedure_id"] == by_doc[r["source_document_id"]]["id"], r["code"]
        assert meta["examination_key"].startswith(f"CT|{EXAM_DAY}|")
        assert r["occurred_at"] == EXAM_DAY  # the examination's date, never the visit's
    # re-extracting the quote replaces its rows, never duplicates the procedure
    await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_QA,
        items=(await _extract_only(db, DOC_QA))["items"], document_date=DOC_DATE[DOC_QA],
        birth_dates={DOB}, model="mock-model",
    )  # fmt: skip
    assert len(await _rows(db, "procedures", "kind = 'imaging'")) == 2
    assert len(await _rows(db, "clinical_records", "record_type = 'imaging'")) == len(records)


async def _extract_only(db, doc_id):
    with local_only("test"):
        return lx.extract_document(
            [(1, PAGE[doc_id])], vocab=await _vocab(db), report_date=DOC_DATE[doc_id],
            birth_dates={DOB}, chat=chat, document_category=CATEGORY[doc_id],
        )  # fmt: skip


# ── read side: the report wins, quotes are hidden, nothing deleted ──────


async def test_the_radiology_report_hides_its_quotes_and_the_request(db):
    for doc in (DOC_REPORT, DOC_QA, DOC_QB, DOC_REQ):
        await _store(db, doc)
    before = len(await _rows(db, "clinical_records"))
    ctx = _ctx(db)
    feed = json.loads(await cf.dashboard_feed(ctx, kinds=["imaging"]))
    lesions = [f for f in feed["facts"] if f["code"] == "LESION_SIZE"]
    assert [f["document_id"] for f in lesions] == [DOC_REPORT]
    (shown,) = lesions
    assert shown["source_role"] == "result" and shown["at"] == EXAM_DAY
    hidden = {d["document_id"]: d for d in feed["duplicates"] if d["code"] == "LESION_SIZE"}
    assert set(hidden) == {DOC_QA, DOC_QB, DOC_REQ}
    assert {d["reason"] for d in hidden.values()} == {"quoted_examination"}
    assert all(d["kept"]["id"] == shown["id"] for d in hidden.values())
    assert len({d["examination_id"] for d in hidden.values()} | {shown["examination_id"]}) == 1
    # a quote finding the report does not hold stays, its copies collapse to one
    (lung,) = [f for f in feed["facts"] if f["code"] == "IMAGING_FINDING"]
    assert {s["document_id"] for s in lung["sources"]} == {DOC_QA, DOC_QB}
    copies = [d for d in feed["duplicates"] if d["code"] == "IMAGING_FINDING"]
    assert [d["reason"] for d in copies] == ["quote_copy"]
    assert len(await _rows(db, "clinical_records")) == before  # read time only

    timeline = json.loads(await cf.timeline(ctx))
    shown_lesions = [r for r in timeline["rows"] if r.get("title") == "Lesion size"]
    assert len(shown_lesions) == 1 and shown_lesions[0]["source_role"] == "result"
    procedures = [r for r in timeline["rows"] if r.get("entity") == "procedure"]
    assert [r["source_document_id"] for r in procedures] == [DOC_REPORT]
    reasons = {(d.get("entity", "fact"), d["reason"]) for d in timeline["duplicates"]}
    assert ("fact", "quoted_examination") in reasons
    assert ("procedure", "quoted_examination") in reasons

    detail = json.loads(await cf.document_detail(ctx, DOC_QA))
    quoted = next(f for f in detail["facts"] if f["code"] == "LESION_SIZE")
    assert quoted["source_role"] == "quote" and quoted["context"] == "quoted_examination"
    assert quoted["hidden_by"]["reason"] == "quoted_examination"
    assert quoted["hidden_by"]["kept"]["document_id"] == DOC_REPORT
    assert quoted["value"] == float(SIZE)  # existing keys unchanged, the fact is still listed
    report = json.loads(await cf.document_detail(ctx, DOC_REPORT))
    assert all("hidden_by" not in f for f in report["facts"])

    overview = json.loads(await cf.imaging_overview(ctx))
    (exam,) = overview["examinations"]
    assert (exam["modality"], exam["region"], exam["date"], exam["date_precision"]) == (
        "CT", "hrudnika brucha", EXAM_DAY, "day",
    )  # fmt: skip
    assert exam["counts"]["result"] == 1 and exam["counts"]["quote"] == 2
    assert exam["counts"]["request"] == 1 and exam["shown_from"] == "result"
    assert exam["flags"] == {"result_only_quoted": False, "remeasured_prior": []}
    assert [d["document_id"] for d in exam["documents"]["result"]] == [DOC_REPORT]
    (lesion,) = exam["lesions"]
    assert (lesion["organ"], lesion["segment"], lesion["value"]) == (ORGAN, SEGMENT, float(SIZE))
    assert exam["conclusion"][0]["text"] == CONCLUSION
    assert exam["organ_status"][0]["mention"] == "explicitly_absent"
    assert set(exam["names_as_printed"]) == {REPORT_EXAM, QUOTE_EXAM, REQUEST_EXAM}


async def test_without_a_report_identical_quotes_collapse_into_one(db):
    for doc in (DOC_QA, DOC_QB, DOC_REQ):
        await _store(db, doc)
    ctx = _ctx(db)
    feed = json.loads(await cf.dashboard_feed(ctx, kinds=["lesion"]))
    lesions = [f for f in feed["facts"] if f["code"] == "LESION_SIZE"]
    assert len(lesions) == 1 and lesions[0]["source_role"] == "quote"
    assert sorted(s["document_id"] for s in lesions[0]["sources"]) == [DOC_QA, DOC_QB]
    reasons = {d["document_id"]: d["reason"] for d in feed["duplicates"]}
    assert reasons[DOC_REQ] == "history"  # the request's epicrisis behind the quotes
    assert "quote_copy" in reasons.values()
    overview = json.loads(await cf.imaging_overview(ctx))
    (exam,) = overview["examinations"]
    assert exam["flags"]["result_only_quoted"] is True  # "upload the radiology report"
    assert exam["counts"]["quote_copies_collapsed"] >= 1 and exam["shown_from"] == "quote"
    assert exam["region"] is None  # no quote printed one


async def test_remeasured_prior_is_reported_not_corrected(db):
    await _store(db, DOC_REPORT)
    await _store(db, DOC_LATER)
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    later, earlier = overview["examinations"]  # newest first
    assert (later["date"], earlier["date"]) == (LATER_DAY, EXAM_DAY)
    (lesion,) = later["lesions"]
    assert lesion["prior_value"] == float(PRIOR) and lesion["prior_date"] == EXAM_DAY
    (flag,) = later["flags"]["remeasured_prior"]
    assert (flag["prior_value"], flag["earlier_value"]) == (float(PRIOR), float(SIZE))
    assert flag["earlier_examination_id"] == earlier["examination_id"]
    assert earlier["flags"]["remeasured_prior"] == []
    assert overview["rows_without_examination"] == 0


async def test_rows_without_an_examination_are_never_ranked(db):
    """A v12 row (no examination key) keeps the pre-#1104 behaviour."""
    await _store(db, DOC_REPORT)
    await db.db.execute(
        'UPDATE clinical_records SET metadata_json = \'{"extractor": "llm-clinical-v12"}\' '
        "WHERE patient_id = ?",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.commit()
    feed = json.loads(await cf.dashboard_feed(_ctx(db), kinds=["imaging"]))
    assert feed["duplicates"] == [] and all("examination_id" not in f for f in feed["facts"])
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    assert overview["rows_without_examination"] == len(feed["facts"])


# ── scorecard lesion metrics ────────────────────────────────────────────


async def test_scorecard_counts_lesions_by_examination_and_quotes(db):
    cards = []
    for doc in (DOC_REPORT, DOC_QA, DOC_QB):
        out = await _extract_only(db, doc)
        entry = {"document_id": doc, "category": CATEGORY[doc], "result": "previewed", **out}
        cards.append(scorecard.clinical_card(entry))
    imaging = scorecard.totals(cards)["imaging"]
    assert imaging["lesions"] == 3 and imaging["lesions_dated_by"] == {"examination": 3}
    assert imaging["pct_lesions_dated_by_examination"] == 100
    assert imaging["examination_mentions"] == 3
    # the region-less quote key differs from the report's: two digests, one repeat
    assert imaging["examinations"] == 2 and imaging["quotes_collapsible"] == 1
    assert imaging["contexts"] == {"quoted_examination": 4, "this_examination": 2}
    dumped = json.dumps(cards, ensure_ascii=False)
    assert EXAM_DAY not in dumped and EXAM_PRINTED not in dumped  # digests, never dates


def test_imaging_overview_is_a_read_only_user_tool():
    from oncofiles.tool_surface import USER_TOOLS

    assert "imaging_overview" in USER_TOOLS
    mcp = MagicMock()
    cf.register(mcp)
    assert cf.imaging_overview in [c.args[0] for c in mcp.tool.return_value.call_args_list]


@pytest.mark.parametrize("kind", lx.EXAM_KINDS)
def test_every_exam_kind_asks_for_the_examination(kind):
    for field in lx.EXAM_FIELDS:
        assert field in lx.KINDS[kind]
    assert lx.ENUMS[(kind, "context")] == lx.CONTEXTS
    assert all(f not in lx.KINDS["procedures"] for f in lx.EXAM_FIELDS)  # general request same


# ── review of PR #1106: real counterparts, verification, per-document copies ──

KEY = f"CT|{EXAM_DAY}|"
OTHER_ORGAN, OTHER_SEGMENT, SIDE = "Pľúca", "S8", "vpravo"
_CONTEXT = {"imaging": "this_examination", "report": "quoted_examination"}
LESION, FINDING = "LESION_SIZE", "IMAGING_FINDING"
SAME_LABEL = f"{ORGAN} {SEGMENT}"


def _row(rid, doc, code, label=None, value=None, text=None, verification="machine", **place):
    category = CATEGORY.get(doc, "report")
    meta = {"examination_key": KEY, "context": _CONTEXT.get(category, "history"), **place}
    return {
        "id": rid, "code": code, "label_original": label, "value_canonical": value,
        "value_num": value, "value_text": text, "verification": verification,
        "source_document_id": doc, "document_category": category,
        "document_date": DOC_DATE.get(doc), "metadata_json": json.dumps(meta),
    }  # fmt: skip


def _liver(rid, doc, verification="machine", **extra):
    return _row(rid, doc, LESION, SAME_LABEL, float(SIZE), verification=verification,
                organ=ORGAN, segment=SEGMENT, **extra)  # fmt: skip


def _rank(rows):
    from oncofiles import imaging_exams

    return imaging_exams.rank(PRIMARY_TEST_UUID, rows)


def test_a_quote_is_hidden_only_behind_its_own_counterpart():
    rows = [
        _liver("report_liver", DOC_REPORT),
        _liver("quote_liver", DOC_QA),
        # another lesion, only in the quote: never hidden behind the liver lesion
        _row("quote_lung", DOC_QA, LESION, f"{OTHER_ORGAN} {OTHER_SEGMENT}", float(LATER_SIZE),
             organ=OTHER_ORGAN, segment=OTHER_SEGMENT),
        # the same lesion printed with another label: matched by organ + segment
        _row("quote_relabel", DOC_QB, LESION, f"v {SEGMENT} {ORGAN.lower()}", float(SIZE),
             organ=ORGAN, segment=SEGMENT),
        # findings: another site stays, a site-less finding matches by its text only
        _row("report_spleen", DOC_REPORT, FINDING, "Slezina", text="bez zmeny"),
        _row("quote_lungs", DOC_QA, FINDING, OTHER_ORGAN, text="bez ložísk"),
        _row("report_ascites", DOC_REPORT, FINDING, None, text="Ascites sa nezobrazuje"),
        _row("quote_implants", DOC_QA, FINDING, None, text="Implantačné metastázy sa nezobrazujú"),
        _row("quote_ascites", DOC_QA, FINDING, None, text="Ascites sa nezobrazuje"),
        # a conclusion is one per examination
        _row("report_concl", DOC_REPORT, "IMAGING_CONCLUSION", text=CONCLUSION),
        _row("quote_concl", DOC_QA, "IMAGING_CONCLUSION", text="iný text"),
    ]  # fmt: skip
    ranking = _rank(rows)
    assert {i: h["keep"] for i, h in ranking.hidden_facts.items()} == {
        "quote_liver": "report_liver", "quote_relabel": "report_liver",
        "quote_ascites": "report_ascites", "quote_concl": "report_concl",
    }  # fmt: skip
    assert {h["reason"] for h in ranking.hidden_facts.values()} == {"quoted_examination"}


def test_verification_outranks_the_source_role():
    rows = [
        _liver("report", DOC_REPORT, "unverified"),
        _liver("quote_machine", DOC_QA),
        _liver("quote_verified", DOC_QB, "verified"),
        _liver("request", DOC_REQ, "unverified"),
    ]
    ranking = _rank(rows)
    # a machine quote is never hidden behind an unverified report, a verified one never;
    # identical quotes still collapse, behind the better verified copy
    assert "quote_verified" not in ranking.hidden_facts
    copy = ranking.hidden_facts["quote_machine"]
    assert (copy["reason"], copy["keep"]) == ("quote_copy", "quote_verified")
    assert ranking.hidden_facts["request"]["keep"] == "report"  # equal verification
    reviewed = [_liver("report", DOC_REPORT), _liver("qa", DOC_QA, "corrected"),
                _liver("qb", DOC_QB, "corrected")]  # fmt: skip
    assert _rank(reviewed).hidden_facts == {}  # a person's review is never hidden


def test_copies_collapse_only_across_documents_and_by_place():
    rows = [  # no report: quotes only
        _liver("qa_first", DOC_QA),
        # the same document printing equal lesions: separate items, never collapsed
        _liver("qa_side", DOC_QA, side=SIDE),
        _liver("qa_same", DOC_QA),
        _liver("qb_first", DOC_QB),
        _liver("qb_side", DOC_QB, side=SIDE),
    ]
    ranking = _rank(rows)
    assert {i: h["keep"] for i, h in ranking.hidden_facts.items()} == {
        "qb_first": "qa_first", "qb_side": "qa_side",
    }  # fmt: skip
    assert {h["reason"] for h in ranking.hidden_facts.values()} == {"quote_copy"}
    # qa_same (the same document as qa_first) stays shown
    assert ranking.sources == {"qa_first": ["qb_first"], "qa_side": ["qb_side"]}


async def test_an_examination_date_needs_a_named_examination(db):
    vocab = await _vocab(db)
    lines = QUOTE_A.splitlines()
    base = _cand("lesions", **ANSWERS[QUOTE_A]["lesions"][0])
    visit_day = lines[0].split()[-1]
    # the visit heading's date with no examination named
    nameless = {**base, "exam_as_printed": None, "exam_date_as_printed": visit_day,
                "date_evidence": lines[0], "evidence": lines[3]}  # fmt: skip
    out = _verify(vocab, nameless, QUOTE_A, "report")
    assert "exam_date_without_exam" in out["reasons"]
    assert "exam_date" not in out["derived"] and "date" not in out["dates"]
    assert out["derived"].get("date_source") != "examination"
    # a printed name without a modality word counts as no examination either
    wordy = {**nameless, "exam_as_printed": "Ambulantná kontrola"}
    out = _verify(vocab, wordy, QUOTE_A, "report")
    assert "exam_date_without_exam" in out["reasons"] and "examination" not in out["derived"]


def test_a_month_date_is_the_reports_own_examination_only_in_the_same_month():
    month = {"iso": EXAM_DAY[:7], "precision": "month"}
    assert vc._own_examination(month, DOC_DATE[DOC_REPORT]) is True
    assert vc._own_examination(month, DOC_DATE[DOC_LATER]) is False
    day = {"iso": EXAM_DAY, "precision": "day"}
    assert vc._own_examination(day, DOC_DATE[DOC_LATER]) is False


# ── v14: the imaging request is its own profile (context overflow, prod dry run) ──


@pytest.mark.parametrize("profile", sorted(lx.PROFILE_KINDS))
def test_every_request_fits_the_context_with_room_for_answer_and_page(profile):
    from oncofiles import config

    prompt = lx.SYSTEM_PROMPTS[profile]
    assert len(prompt) < lx.MAX_SYSTEM_PROMPT_CHARS, (profile, len(prompt))
    prompt_tokens = len(prompt) / lx.CHARS_PER_TOKEN
    budget = prompt_tokens + config.LLM_EXTRACT_ANSWER_BUDGET + lx.PAGE_TOKEN_ALLOWANCE
    assert budget < lx.CONTEXT_TOKENS, (profile, budget)
    # the cap itself leaves that room too, so a future prompt under it still fits
    cap = lx.MAX_SYSTEM_PROMPT_CHARS / lx.CHARS_PER_TOKEN
    assert cap + config.LLM_EXTRACT_ANSWER_BUDGET + lx.PAGE_TOKEN_ALLOWANCE < lx.CONTEXT_TOKENS


def test_the_requests_ask_for_disjoint_kinds():
    onc, img = set(lx.PROFILE_KINDS[lx.ONCOLOGY]), set(lx.PROFILE_KINDS[lx.IMAGING])
    assert not onc & img  # two requests on one page never return one kind twice
    assert set(lx.EXAM_KINDS) == img
    assert set(lx.ONCOLOGY_DOCUMENT_KINDS) == onc | img
    for page, _ in lx.IMAGING_EXAMPLES:
        assert page in lx.IMAGING_SYSTEM_PROMPT and (
            page == lx._EX6 or page not in lx.SYSTEM_PROMPT or page in dict(lx.ONCOLOGY_EXAMPLES)
        )
    assert lx._EX8 not in lx.SYSTEM_PROMPT and lx._EX7 not in lx.SYSTEM_PROMPT


def test_page_profiles_follow_the_category_and_the_imaging_block():
    assert lx.profile_for("oncology", "imaging") == lx.IMAGING_REPORT  # v15
    assert lx.page_profiles(lx.ONCOLOGY, QUOTE_A) == (lx.ONCOLOGY, lx.IMAGING)
    assert lx.page_profiles(lx.ONCOLOGY, REQUEST) == (lx.ONCOLOGY, lx.IMAGING)
    plain = "Ambulantná kontrola, pacientka bez ťažkostí. CT bude doplnené."
    assert lx.page_profiles(lx.ONCOLOGY, plain) == (lx.ONCOLOGY,)  # a mention, no block
    assert lx.page_profiles(lx.IMAGING, plain) == (lx.IMAGING,)
    assert lx.page_profiles(lx.GENERAL, QUOTE_A) == (lx.GENERAL,)  # general stays itself
    assert lx.has_imaging_block(f"{QUOTE_EXAM}:") and not lx.has_imaging_block("Záver:")


async def test_an_imaging_report_gets_only_the_imaging_report_request(db):
    seen = []

    def spy(system, user, **kw):
        seen.append(next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system))
        return chat(system, user, **kw)

    with local_only("test"):
        out = lx.extract_document(
            [(1, REPORT)],
            vocab=await _vocab(db),
            report_date=EXAM_DAY,
            birth_dates={DOB},
            chat=spy,
            document_category="imaging",
        )
        quote = lx.extract_document([(1, QUOTE_A)], vocab=await _vocab(db),
                                    report_date=DOC_DATE[DOC_QA], birth_dates={DOB}, chat=spy,
                                    document_category="report")  # fmt: skip
    # v16: the examination request (head of page one), then the page request
    assert seen == [lx.EXAMINATION, lx.IMAGING_REPORT, lx.ONCOLOGY, lx.IMAGING]
    assert out["profile"] == lx.IMAGING_REPORT
    assert out["calls_by_profile"] == {lx.EXAMINATION: 1, lx.IMAGING_REPORT: 1}
    assert set(out["page_diagnostics"]) == {"1", "1:examination"}
    assert set(out["counts"]) == set(lx.document_kinds(lx.IMAGING_REPORT))
    assert quote["calls_by_profile"] == {lx.IMAGING: 1, lx.ONCOLOGY: 1}
    assert set(quote["page_diagnostics"]) == {"1", "1:imaging"}
    assert quote["page_diagnostics"]["1:imaging"]["profile"] == lx.IMAGING
    assert quote["counts"]["lesions"]["machine"] == 1  # read by the imaging request


async def test_a_page_whose_imaging_request_fails_is_not_assessed(db):
    def broken_imaging(system, user, info=None, **kw):
        if system == lx.IMAGING_SYSTEM_PROMPT:
            if info is not None:
                info["finish_reason"] = "length"
            return "{"
        return chat(system, user, info=info, **kw)

    with local_only("test"):
        out = lx.extract_document([(1, QUOTE_A)], vocab=await _vocab(db),
                                  report_date=DOC_DATE[DOC_QA], birth_dates={DOB},
                                  chat=broken_imaging, document_category="report")  # fmt: skip
    assert out["pages_not_assessed"] == [1] and out["items"] == []


async def test_findings_beyond_the_page_cap_are_counted_never_silent(db):
    lines = QUOTE_A.splitlines()
    one = ANSWERS[QUOTE_A]["findings"][0]
    extra = lx.MAX_FINDINGS_PER_PAGE + len(lines)
    flood = {**ANSWERS[QUOTE_A], "findings": [one] * extra}

    def flooding(system, user, info=None, **kw):
        if info is not None:
            info["finish_reason"] = "stop"
        kinds = lx.PROFILE_KINDS[next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)]
        return json.dumps({k: flood[k] for k in kinds}, ensure_ascii=False)

    with local_only("test"):
        out = lx.extract_document([(1, QUOTE_A)], vocab=await _vocab(db),
                                  report_date=DOC_DATE[DOC_QA], birth_dates={DOB},
                                  chat=flooding, document_category="report")  # fmt: skip
    found = out["counts"]["findings"]
    assert found["machine"] + found["unverified"] == lx.MAX_FINDINGS_PER_PAGE
    assert out["dropped"]["findings:over_page_cap"] == extra - lx.MAX_FINDINGS_PER_PAGE
    assert "one finding item per site" in lx.IMAGING_SYSTEM_PROMPT.lower()
