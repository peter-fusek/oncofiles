"""A radiology report anchors its own examination (#1104, llm-clinical-v15, verifier 8).

Production finding (counts only): a re-extracted CT report stored its findings
and lesion sizes, but no imaging procedure, so none of its facts carried an
examination and ``imaging_overview`` showed the examination only from a visit
report quoting it (``result_only_quoted``). Two causes:

* the v14 request of an imaging document asked only for lesions, findings and
  conclusions, never for the examination the report reports;
* the report names that examination once, in its header, with the date on a
  line of its own; an item that copied the header name failed
  ``exam_not_in_evidence`` (the name is in neither its evidence nor its date
  line), an item without a name had no examination at all.

Now an imaging document gets the ``imaging_report`` request, which asks for
the examination once (``examinations``: name + date as printed with
``date_evidence``); the store keeps one imaging procedure for it, and
``adopt_report_examination`` links the report's this_examination items to
that ONE examination (copy, never compute: no printed date, no date).

Synthetic data only: invented pages dated 2031, built from named constants.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import clinical_facts as cf
from tests.helpers import PRIMARY_TEST_UUID

DOB = "2030-01-02"  # invented
EXAM_DAY, EXAM_PRINTED = "2031-05-14", "14.5.2031"
REPORT_DAY = "2031-05-15"  # written the day after the examination
VISIT_DAY = "2031-06-02"
EXAM_NAME = "CT hrudníka, brucha a panvy s k.l."
SHORT_NAME = "CT hrudníka, brucha a panvy"
QUOTE_EXAM = "CT reštaging"
LESION = "Pečeň: v S7 hypodenzné ložisko 21 x 15 mm (pri CT 9.1.2031 24 x 18 mm)."

RAD = "\n".join([
    "Rádiologické oddelenie",
    EXAM_NAME,
    f"Dátum vyšetrenia: {EXAM_PRINTED}",
    "Popis:",
    LESION,
    "Pľúca bez ložísk.",
    "Slezina bez zmeny.",
    "Záver: regresia ložiska v pečeni.",
])  # fmt: skip
RAD_LINES = RAD.splitlines()
VISIT = "\n".join([
    "Ambulantná kontrola 2.6.2031, onkológia",
    f"{QUOTE_EXAM} {EXAM_PRINTED}:",
    "Pečeň: v S7 hypodenzné ložisko 21 x 15 mm.",
    "Pokračovať v liečbe.",
])  # fmt: skip
VISIT_LINES = VISIT.splitlines()
UNDATED = "\n".join([EXAM_NAME, "Pľúca bez ložísk."])  # no examination date printed

DOC_RAD, DOC_VISIT, DOC_UNDATED = 11141, 11142, 11143
CATEGORY = {DOC_RAD: "imaging", DOC_VISIT: "report", DOC_UNDATED: "imaging"}
DOC_DATE = {DOC_RAD: REPORT_DAY, DOC_VISIT: VISIT_DAY, DOC_UNDATED: REPORT_DAY}
PAGE = {DOC_RAD: RAD, DOC_VISIT: VISIT, DOC_UNDATED: UNDATED}


def _examination(evidence=RAD_LINES[1], day=EXAM_PRINTED, line=RAD_LINES[2], exam=EXAM_NAME):
    return lx._item("examinations", exam_as_printed=exam, exam_date_as_printed=day,
                    date_evidence=line, evidence=evidence)  # fmt: skip


def _rad_answer(**over):
    answer = {
        "examinations": [_examination()],
        "lesions": [
            lx._item("lesions", lesion_as_printed="Pečeň S7", organ_as_printed="Pečeň",
                     segment_as_printed="S7", size_as_printed="21 x 15", unit_as_printed="mm",
                     description_as_printed="hypodenzné ložisko",
                     previous_size_as_printed="24 x 18", compared_to="CT 9.1.2031",
                     context="this_examination", evidence=RAD_LINES[4]),
        ],
        "findings": [
            # copies the header's examination: its name is in neither the evidence
            # nor the date line (v14: exam_not_in_evidence, never anchored)
            lx._item("findings", site_as_printed="Pľúca", finding_as_printed="bez ložísk",
                     presence="absent", exam_as_printed=SHORT_NAME,
                     exam_date_as_printed=EXAM_PRINTED, date_evidence=RAD_LINES[2],
                     context="this_examination", evidence=RAD_LINES[5]),
            lx._item("findings", site_as_printed="Slezina", finding_as_printed="bez zmeny",
                     presence="present", context="this_examination", evidence=RAD_LINES[6]),
        ],
        "conclusions": [
            lx._item("conclusions", text_as_printed="regresia ložiska v pečeni",
                     response_as_printed="regresia", context="this_examination",
                     evidence=RAD_LINES[7]),
        ],
    }  # fmt: skip
    return {**answer, **over}


ANSWERS = {
    RAD: _rad_answer(),
    VISIT: {
        **{kind: [] for kind in lx.ONCOLOGY_DOCUMENT_KINDS},  # both requests of the page
        "lesions": [
            lx._item("lesions", lesion_as_printed="Pečeň S7", organ_as_printed="Pečeň",
                     segment_as_printed="S7", size_as_printed="21 x 15", unit_as_printed="mm",
                     description_as_printed="hypodenzné ložisko", exam_as_printed=QUOTE_EXAM,
                     exam_date_as_printed=EXAM_PRINTED, date_evidence=VISIT_LINES[1],
                     context="quoted_examination", evidence=VISIT_LINES[2]),
        ],
    },
    UNDATED: {
        "examinations": [_examination(evidence=EXAM_NAME, day=None, line=None)],
        "findings": [
            lx._item("findings", site_as_printed="Pľúca", finding_as_printed="bez ložísk",
                     presence="absent", context="this_examination", evidence="Pľúca bez ložísk."),
        ],
    },
}  # fmt: skip


def chat(system, user, info=None, **kw):
    page = user.split("\n", 1)[1]
    if page in (RAD, UNDATED):  # an imaging document: the examination + the page request
        assert system in (lx.EXAMINATION_SYSTEM_PROMPT, lx.IMAGING_REPORT_SYSTEM_PROMPT)
    if info is not None:
        info["finish_reason"] = "stop"
    return json.dumps(ANSWERS[page], ensure_ascii=False)


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


async def _extract(db, doc_id):
    page = PAGE[doc_id]
    with local_only("test"):
        return lx.extract_document(
            [(1, page)], vocab=await _vocab(db), report_date=DOC_DATE[doc_id], birth_dates={DOB},
            chat=chat, document_category=CATEGORY[doc_id],
        )  # fmt: skip


async def _store(db, doc_id, *, insert=True):
    if insert:
        meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{doc_id}"}}
        await db.db.execute(
            "INSERT INTO documents (id, file_id, filename, original_filename, category, "
            "mime_type, size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
            "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?, ?)",
            (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", CATEGORY[doc_id],
             PRIMARY_TEST_UUID, f"g{doc_id}", json.dumps(meta), DOC_DATE[doc_id]),
        )  # fmt: skip
        await db.save_ocr_page(doc_id, 1, PAGE[doc_id], "curated-sidecar")
        await db.db.commit()
    out = await _extract(db, doc_id)
    await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=doc_id, items=out["items"],
        document_date=DOC_DATE[doc_id], birth_dates={DOB}, model="mock-model",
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


def _verify(vocab, cand, page=RAD, category="imaging", report_date=REPORT_DAY, births=(DOB,)):
    return vc.verify_item(cand, page_text=page, vocab=vocab, report_date=report_date,
                          birth_dates=set(births), document_category=category)  # fmt: skip


# ── the request ─────────────────────────────────────────────────────────


def test_an_imaging_document_asks_for_its_examination():
    assert lx.EXTRACTOR_VERSION == "llm-clinical-v22" and vc.CLINICAL_VERIFIER_VERSION == 17
    assert lx.profile_for("oncology", "imaging") == lx.IMAGING_REPORT
    # v16: the page request asks for the imaging kinds, the examination is its
    # own request on the head of page one (never split with a long page)
    assert lx.PROFILE_KINDS[lx.IMAGING_REPORT] == ("lesions", "findings", "conclusions")
    assert lx.PROFILE_KINDS[lx.EXAMINATION] == ("examinations",)
    assert lx.document_kinds(lx.IMAGING_REPORT) == (
        "examinations", "lesions", "findings", "conclusions",
    )  # fmt: skip
    for profile in (lx.IMAGING, lx.ONCOLOGY, lx.IMAGING_REPORT):
        assert "examinations" not in lx.PROFILE_KINDS[profile]
    exam = lx.EXAMINATION_SYSTEM_PROMPT
    assert '"examinations"' in exam and lx._EX11 in exam and lx._EX11 not in lx.SYSTEM_PROMPT
    assert "never the date the report was written or signed" in exam
    for prompt in (exam, lx.IMAGING_REPORT_SYSTEM_PROMPT):
        assert len(prompt) < lx.MAX_SYSTEM_PROMPT_CHARS
    assert lx.EXAMINATION not in lx.IMAGING_PROFILES  # one small call, never split


# ── verifier 8: the report's own examination ────────────────────────────


async def test_the_examination_is_verified_from_header_and_date_line(db):
    vocab = await _vocab(db)
    item = _verify(vocab, _cand("examinations", **_examination()))
    assert item["verification"] == "machine", item["reasons"]
    assert item["dates"]["date"] == {"iso": EXAM_DAY, "precision": "day", "printed": EXAM_PRINTED}
    assert item["derived"]["context"] == "this_examination"
    assert item["derived"]["examination"]["key"] == f"CT|{EXAM_DAY}|hrudnika brucha panvy"
    # the date line does not print the date: v18 rescues it from the page (the
    # date printed on the line right below the name)
    wrong = _verify(vocab, _cand("examinations", **_examination(line=RAD_LINES[3])))
    assert wrong["reasons"] == [] and wrong["dates"]["date"]["iso"] == EXAM_DAY
    # a name the page does not print
    other = _verify(vocab, _cand("examinations", **_examination(exam="MR mozgu")))
    assert "exam_not_in_evidence" in other["reasons"]
    # the date given nowhere: taken from the page next to the name, never the report's
    named = _verify(vocab, _cand("examinations", **_examination(day=None, line=None)))
    assert named["dates"]["date"]["iso"] == EXAM_DAY and named["reasons"] == []
    # no printed date anywhere near the name: no date, never the report's
    bare = RAD.replace(RAD_LINES[2], "Popis nálezu:")
    undated = _verify(vocab, _cand("examinations", **_examination(day=None, line=None)), bare)
    assert undated["reasons"] == ["date_missing"] and "date" not in undated["dates"]
    assert "examination" not in undated["derived"]
    # the examination date is a birth date
    born = _verify(vocab, _cand("examinations", **_examination()), births=(EXAM_DAY,))
    assert "birth_date" in born["reasons"] and "examination" not in born["derived"]
    # an earlier examination outside the report's window is not this one
    late = _verify(vocab, _cand("examinations", **_examination()), report_date="2031-09-01")
    assert late["derived"]["context"] == "quoted_examination"


async def test_report_items_take_the_one_examination_of_the_report(db):
    out = await _extract(db, DOC_RAD)
    assert out["profile"] == lx.IMAGING_REPORT
    items = {(i["kind"], i["fields"].get("site_as_printed")): i for i in out["items"]}
    assert all(i["verification"] == "machine" for i in out["items"]), [
        (i["kind"], i["reasons"]) for i in out["items"]
    ]
    key = items[("examinations", None)]["derived"]["examination"]["key"]
    for k in (("lesions", None), ("findings", "Pľúca"), ("findings", "Slezina"),
              ("conclusions", None)):  # fmt: skip
        d = items[k]["derived"]
        assert d["examination"]["key"] == key, k
        assert items[k]["dates"]["date"]["iso"] == EXAM_DAY  # the examination's, not the report's
        assert d["date_source"] == "examination"
    # v17: the item copying the header name finds its own heading (name line
    # + the date on the next line); the three without a name are linked
    lung = items[("findings", "Pľúca")]["derived"]
    assert lung["date_evidence_from"] == "page_heading" and lung["heading_rescue"] == "picked"
    assert out["imaging"]["linked_to_report_examination"] == 3
    once = len("x")
    expected = {**dict.fromkeys(("sent", "answered", "verified", "page"), once), "reason": "ok",
                "pages": [{"page": once, "answered": once, "reason": "ok"}]}  # fmt: skip
    assert out["imaging"]["exam_request"] == expected
    assert out["imaging"]["heading_rescue"] == {"tried": 1, "picked": 1,
                                                "reasons": {"picked": 1}}  # fmt: skip


async def test_adoption_never_picks_and_never_overrides(db):
    vocab = await _vocab(db)

    def verified(answer, category="imaging"):
        items = [
            _verify(vocab, _cand(kind, **raw), category=category)
            for kind, raws in answer.items() for raw in raws
        ]  # fmt: skip
        n = vc.adopt_report_examination(items, category)
        return items, n

    # two examinations of the report: no pick
    head = "\n".join([RAD, "CT mozgu", f"Dátum: {EXAM_PRINTED}"])
    two = _rad_answer(examinations=[
        _examination(),
        _examination(evidence="CT mozgu", exam="CT mozgu", line=f"Dátum: {EXAM_PRINTED}"),
    ])  # fmt: skip
    items = [
        vc.verify_item(_cand(kind, **raw), page_text=head, vocab=vocab, report_date=REPORT_DAY,
                       birth_dates={DOB}, document_category="imaging")
        for kind, raws in two.items() for raw in raws
    ]  # fmt: skip
    assert vc.adopt_report_examination(items, "imaging") == 0
    lesion = next(i for i in items if i["kind"] == "lesions")
    assert "examination" not in lesion["derived"] and lesion["derived"]["date_source"] == "document"

    # an item naming another examination date stays as it was
    other = _rad_answer()
    other["findings"][0] = {**other["findings"][0], "exam_date_as_printed": "9.1.2031"}
    items, n = verified(other)
    lung = next(i for i in items if i["fields"].get("site_as_printed") == "Pľúca")
    assert n == 3 and "examination" not in lung["derived"]
    assert lung["verification"] == "unverified"

    # an item of another modality stays as it was
    mr = _rad_answer()
    mr["findings"][0] = {**mr["findings"][0], "exam_as_printed": "MR"}
    items, _ = verified(mr)
    lung = next(i for i in items if i["fields"].get("site_as_printed") == "Pľúca")
    assert "examination" not in lung["derived"]

    # a visit report never adopts: only an examination's own report does
    items, n = verified(_rad_answer(), category="report")
    assert n == 0


async def test_a_report_without_a_printed_date_gets_no_date(db):
    await _store(db, DOC_UNDATED)
    (proc,) = await _rows(db, "procedures", "kind = 'imaging'")
    assert proc["performed_at"] is None and proc["verification"] == "unverified"
    meta = json.loads(proc["metadata_json"])
    assert meta["unverified_reasons"] == ["date_missing"] and "examination_key" not in meta
    (finding,) = await _rows(db, "clinical_records", "code = 'IMAGING_FINDING'")
    fmeta = json.loads(finding["metadata_json"])
    assert "examination_key" not in fmeta  # never anchored to a date printed nowhere
    assert fmeta["imaging_procedure_id"] == proc["id"]  # still the report's only examination


# ── store + read side ───────────────────────────────────────────────────


async def test_the_report_is_the_result_of_the_examination_it_quotes(db):
    await _store(db, DOC_RAD)
    await _store(db, DOC_VISIT)
    procs = await _rows(db, "procedures", f"kind = 'imaging' AND source_document_id = {DOC_RAD}")
    (proc,) = procs
    assert proc["performed_at"] == EXAM_DAY and proc["printed_text"] == EXAM_NAME
    pmeta = json.loads(proc["metadata_json"])
    assert pmeta["derived_from"] == "report_examination"
    assert pmeta["context"] == "this_examination"
    facts = await _rows(db, "clinical_records", f"source_document_id = {DOC_RAD}")
    assert len(facts) == 4  # the lesion, two findings and the conclusion
    for f in facts:
        meta = json.loads(f["metadata_json"])
        assert meta["imaging_procedure_id"] == proc["id"], f["code"]
        assert meta["examination_key"] == pmeta["examination_key"]
        assert meta["context"] == "this_examination" and f["occurred_at"] == EXAM_DAY

    ctx = _ctx(db)
    detail = json.loads(await cf.document_detail(ctx, DOC_RAD))
    assert detail["facts"] and all(
        f["source_role"] == "result" and f["context"] == "this_examination"
        and f.get("examination_id") for f in detail["facts"]
    )  # fmt: skip

    overview = json.loads(await cf.imaging_overview(ctx))
    (exam,) = overview["examinations"]
    assert exam["counts"]["result"] == 1 and exam["counts"]["quote"] == 1
    assert exam["flags"]["result_only_quoted"] is False and exam["shown_from"] == "result"
    assert [d["document_id"] for d in exam["documents"]["result"]] == [DOC_RAD]
    assert (exam["date"], exam["region"]) == (EXAM_DAY, "hrudnika brucha panvy")
    assert overview["rows_without_examination"] == 0
    # Every lesion / finding / conclusion carries its own day and date source.
    rows = exam["lesions"] + exam["organ_status"] + exam["conclusion"]
    assert rows and all(r["date"] == EXAM_DAY for r in rows)
    assert all(r["date_source"] == "examination" for r in rows)


async def test_a_rerun_replaces_the_examination_row(db):
    await _store(db, DOC_RAD)
    (first,) = await _rows(db, "procedures", "kind = 'imaging'")
    await _store(db, DOC_RAD, insert=False)
    (again,) = await _rows(db, "procedures", "kind = 'imaging'")  # replaced, not doubled
    assert first["id"] != again["id"]
    facts = await _rows(db, "clinical_records", f"source_document_id = {DOC_RAD}")
    linked = {json.loads(f["metadata_json"])["imaging_procedure_id"] for f in facts}
    assert linked == {again["id"]}


async def test_a_header_printed_on_every_page_is_one_examination(db):
    out = await _extract(db, DOC_RAD)
    items = out["items"] + [dict(i) for i in out["items"] if i["kind"] == "examinations"]
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, document_date) "
        "VALUES (?, ?, 'd.pdf', 'd.pdf', 'imaging', 'application/pdf', 1, ?, ?, ?)",
        (DOC_RAD, f"gdrive:g{DOC_RAD}", PRIMARY_TEST_UUID, f"g{DOC_RAD}", REPORT_DAY),
    )
    await db.db.commit()
    await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_RAD, items=items,
        document_date=REPORT_DAY, birth_dates={DOB}, model="mock-model",
    )  # fmt: skip
    assert len(await _rows(db, "procedures", "kind = 'imaging'")) == 1
