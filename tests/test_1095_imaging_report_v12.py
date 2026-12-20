"""Imaging reports in llm-clinical-v12 + clinical verifier 6 (#1095).

* a lesion label holds organ + side + segment from one sentence, checked word
  by word inside the evidence;
* a "13mm/p.8mm" comparison value is the previous size of the SAME lesion
  (``previous_size_as_printed`` + ``compared_to``, stored in that row's
  metadata), never a second LESION_SIZE row;
* size-less findings (IMAGING_FINDING) and the radiologist's conclusion
  (IMAGING_CONCLUSION) are facts of their own;
* only a fitting document category lends an undated result the document date
  (biomarker: pathology / genetics / lab; lesion, finding, conclusion:
  imaging), else ``date_missing``;
* ``document_detail`` and ``dashboard_feed`` carry the new data as optional
  keys only.

Synthetic data only: every page comes from the invented worked examples
(``llm_extract_clinical._EX8`` etc., dated 2031) or is built from named
constants here.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import clinical_facts as cf
from tests.helpers import PRIMARY_TEST_UUID

DOB = "2030-01-02"  # invented
DAY = "2031-03-14"  # document date of the seeded documents
DOC_CT = 10951
DOC_VISIT = DOC_CT + 1
CT_PAGE = lx._EX8
CT_LINES = lx._EX8_LINES
_, CT_ANSWER = next((p, a) for p, a in lx.EXAMPLES if p == CT_PAGE)
LUNG = next(i for i in CT_ANSWER["lesions"] if i["previous_size_as_printed"] and
            not i["compared_to"])  # fmt: skip
LIVER = next(i for i in CT_ANSWER["lesions"] if i["compared_to"])

# a visit note restating a biomarker and an earlier lesion size (invented)
MARKER, MARKER_RESULT = "HER2", "negatívny"
SITE, SEGMENT, SIZE = "Hepar", "S5", "14"
VISIT = "\n".join([
    f"Anamnéza: {MARKER} {MARKER_RESULT}.",
    f"{SITE} v {SEGMENT} ložisko {SIZE} mm.",
])  # fmt: skip
VISIT_LINES = VISIT.splitlines()


def chat_for(answers: dict):
    def chat(system, user, info=None, **kw):
        assert system in lx.SYSTEM_PROMPTS.values()
        if info is not None:
            info["finish_reason"] = "stop"
        return json.dumps(answers[user.split("\n", 1)[1]], ensure_ascii=False)

    return chat


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


async def _extract(db, pages, answers, category):
    with local_only("test"):
        return lx.extract_document(
            list(enumerate(pages, 1)), vocab=await _vocab(db), report_date=DAY,
            birth_dates={DOB}, chat=chat_for(answers), document_category=category,
        )  # fmt: skip


async def _doc(db, doc_id, pages, category):
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{doc_id}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", category,
         PRIMARY_TEST_UUID, f"g{doc_id}", json.dumps(meta), DAY),
    )  # fmt: skip
    for n, text in enumerate(pages, 1):
        await db.save_ocr_page(doc_id, n, text, "curated-sidecar")
    await db.db.commit()


async def _store(db, doc_id, out):
    return await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=doc_id, items=out["items"],
        document_date=DAY, birth_dates={DOB}, model="mock-model",
    )  # fmt: skip


async def _records(db, code=None):
    sql = "SELECT * FROM clinical_records WHERE patient_id = ? AND deleted_at IS NULL"
    args: tuple = (PRIMARY_TEST_UUID,)
    if code:
        sql += " AND code = ?"
        args += (code,)
    async with db.db.execute(sql + " ORDER BY id", args) as cur:
        return [dict(r) for r in await cur.fetchall()]


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


def _cand(kind, **fields):
    return {"kind": kind, **dict.fromkeys(lx.KINDS[kind]), "page_number": 1, **fields}


def _verify(db_vocab, cand, page, category="imaging"):
    return vc.verify_item(cand, page_text=page, vocab=db_vocab, report_date=DAY,
                          birth_dates={DOB}, document_category=category)  # fmt: skip


# ── prompt ──────────────────────────────────────────────────────────────


def test_the_prompt_teaches_organ_previous_size_findings_and_conclusion():
    assert lx.EXTRACTOR_VERSION == "llm-clinical-v28"
    assert vc.CLINICAL_VERIFIER_VERSION == 19
    prompt = lx.IMAGING_SYSTEM_PROMPT  # v14: the imaging kinds are their own request
    for needle in ('"previous_size_as_printed"', '"compared_to"', '"findings"',
                   '"conclusions"', "organ, side and segment",
                   "never a lesion of its own"):  # fmt: skip
        assert needle in prompt, needle
    assert CT_PAGE in prompt and CT_PAGE not in lx.SYSTEM_PROMPT
    for kind in ("lesions", "findings", "conclusions"):
        assert kind in lx.PROFILE_KINDS[lx.IMAGING]
        assert kind not in lx.PROFILE_KINDS[lx.ONCOLOGY]
        assert kind not in lx.PROFILE_KINDS[lx.GENERAL]  # the general request is unchanged
    # the organ word opens the sentence, the segment comes later
    assert LUNG["lesion_as_printed"].split()[-1] in LUNG["evidence"]
    assert LUNG["lesion_as_printed"] not in CT_PAGE  # not one printed string: word by word


# ── 1. lesion label word by word ────────────────────────────────────────


async def test_lesion_label_is_checked_word_by_word(db):
    vocab = await _vocab(db)
    good = _cand("lesions", **{k: v for k, v in LUNG.items() if k != "evidence"},
                 evidence=LUNG["evidence"])  # fmt: skip
    item = _verify(vocab, good, CT_PAGE)
    assert item["verification"] == "machine", item["reasons"]
    wrong_side = {**good, "lesion_as_printed": LUNG["lesion_as_printed"].replace("vpravo", "vľavo")}
    assert "lesion_not_in_evidence" in _verify(vocab, wrong_side, CT_PAGE)["reasons"]
    # the segment's digit never counts as the size
    segment_digit = SEGMENT[-1]
    seg = _cand("lesions", lesion_as_printed=f"{SITE} {SEGMENT}", size_as_printed=segment_digit,
                unit_as_printed="mm", evidence=VISIT_LINES[1])  # fmt: skip
    assert "size_not_in_evidence" in _verify(vocab, seg, VISIT)["reasons"]


# ── 2. previous size ────────────────────────────────────────────────────


async def test_previous_size_is_part_of_the_same_lesion(db):
    vocab = await _vocab(db)
    lung = _verify(vocab, _cand("lesions", **LUNG), CT_PAGE)
    assert lung["verification"] == "machine", lung["reasons"]
    prev = float(LUNG["previous_size_as_printed"])
    assert lung["derived"]["previous_dims_mm"] == [prev]  # "p.8mm": a dot after a letter
    liver = _verify(vocab, _cand("lesions", **LIVER), CT_PAGE)
    assert liver["verification"] == "machine", liver["reasons"]
    dims = [float(n) for n in LIVER["previous_size_as_printed"].split(" x ")]
    assert liver["derived"]["previous_dims_mm"] == dims
    assert liver["derived"]["compared_to_date"].startswith("2030-")
    invented = _cand("lesions", **{**LUNG, "previous_size_as_printed": SIZE})
    assert "previous_size_not_in_evidence" in _verify(vocab, invented, CT_PAGE)["reasons"]
    elsewhere = _cand("lesions", **{**LIVER, "compared_to": "MR"})
    assert "compared_to_not_in_evidence" in _verify(vocab, elsewhere, CT_PAGE)["reasons"]


async def test_previous_size_never_becomes_a_lesion_row(db):
    """A model that still lists the comparison value as a lesion of its own:
    the item is dropped, the stored lesion keeps it in its metadata."""
    await _doc(db, DOC_CT, [CT_PAGE], "imaging")
    echo = {**LUNG, "size_as_printed": LUNG["previous_size_as_printed"],
            "previous_size_as_printed": None}  # fmt: skip
    other = {**LUNG, "lesion_as_printed": f"{SITE} {SEGMENT}", "previous_size_as_printed": None,
             "size_as_printed": LUNG["previous_size_as_printed"]}  # fmt: skip
    answer = {**CT_ANSWER, "lesions": [*CT_ANSWER["lesions"], echo]}
    out = await _extract(db, [CT_PAGE], {CT_PAGE: answer}, "imaging")
    assert out["dropped"] == {"lesions:previous_size_as_lesion": 1}
    assert out["counts"]["lesions"] == {"machine": 2, "unverified": 0}
    # an item with another label and the same number is a lesion of its own (kept)
    kept, gone = vc.drop_previous_size_lesions([
        _verify(await _vocab(db), _cand("lesions", **LUNG), CT_PAGE),
        {"kind": "lesions", "page_number": 1, "evidence": LUNG["evidence"],
         "fields": {k: other.get(k) for k in lx.KINDS["lesions"]}},
    ])  # fmt: skip
    assert gone == 0 and len(kept) == 2

    await _store(db, DOC_CT, out)
    lesions = await _records(db, clinical_store.LESION_CODE)
    assert sorted(r["param"] for r in lesions) == sorted(
        i["lesion_as_printed"] for i in CT_ANSWER["lesions"]
    )
    lung = next(r for r in lesions if r["param"] == LUNG["lesion_as_printed"])
    meta = json.loads(lung["metadata_json"])
    assert meta["previous_size_printed"] == LUNG["previous_size_as_printed"]
    assert "compared_to" not in meta  # not printed for this lesion
    assert lung["occurred_at"] == DAY and meta["date_source"] == "document"  # imaging report
    liver = next(r for r in lesions if r["param"] == LIVER["lesion_as_printed"])
    lmeta = json.loads(liver["metadata_json"])
    assert lmeta["compared_to"] == LIVER["compared_to"] and lmeta["previous_size_mm"] > 0


# ── 3 + 4. findings and the conclusion ──────────────────────────────────


async def test_findings_and_conclusion_are_stored_and_re_extraction_replaces_them(db):
    await _doc(db, DOC_CT, [CT_PAGE], "imaging")
    out = await _extract(db, [CT_PAGE], {CT_PAGE: CT_ANSWER}, "imaging")
    assert out["counts"]["findings"] == {"machine": len(CT_ANSWER["findings"]), "unverified": 0}
    assert out["counts"]["conclusions"] == {"machine": 1, "unverified": 0}
    res = await _store(db, DOC_CT, out)
    assert res["stored"]["findings"]["added"] == len(CT_ANSWER["findings"])
    assert res["stored"]["conclusions"]["added"] == 1

    findings = await _records(db, clinical_store.FINDING_CODE)
    assert {(r["param"], r["value_text"]) for r in findings} == {
        (i["site_as_printed"], i["finding_as_printed"]) for i in CT_ANSWER["findings"]
    }
    assert all(r["record_type"] == "imaging" and r["value_num"] is None for r in findings)
    assert all(r["occurred_at"] == DAY and r["verification"] == "machine" for r in findings)
    (concl,) = await _records(db, clinical_store.CONCLUSION_CODE)
    (taught,) = CT_ANSWER["conclusions"]
    assert concl["value_text"] == taught["text_as_printed"] and concl["param"] is None
    assert json.loads(concl["metadata_json"])["response_printed"] == taught["response_as_printed"]

    again = await _store(db, DOC_CT, out)  # same answer: replaced, never duplicated
    assert again["stored"]["findings"]["removed"] == len(CT_ANSWER["findings"])
    assert len(await _records(db, clinical_store.FINDING_CODE)) == len(findings)
    assert len(await _records(db, clinical_store.CONCLUSION_CODE)) == 1
    assert len(await _records(db, clinical_store.LESION_CODE)) == len(CT_ANSWER["lesions"])

    # the timeline shows them as imaging rows
    rows = json.loads(await cf.timeline(_ctx(db), kinds=["imaging"]))["rows"]
    titles = {r["title"] for r in rows}
    assert {"Imaging finding", "Imaging conclusion", "Lesion size"} <= titles


def test_union_keys_cover_every_oncology_kind():
    """Every kind a re-run may return has a union key (cycles use their hint)."""
    for kind in lx.ONCOLOGY_DOCUMENT_KINDS:
        if kind == "cycles":
            continue
        example = next((it for _, a in lx.EXAMPLES for it in a[kind]), None)
        assert example is not None, kind
        fields = {k: v for k, v in example.items() if k != "evidence"}
        item = {"kind": kind, "fields": fields, "derived": {"code": "KRAS"},
                "dates": {"date": {"iso": DAY}, "start_date": {"iso": DAY}}}  # fmt: skip
        assert clinical_store._item_keys(item), kind
    site_less = [i for i in CT_ANSWER["findings"] if not i["site_as_printed"]]
    keys = {
        clinical_store._item_keys({"kind": "findings", "fields": i, "derived": {},
                                   "dates": {}})[0]
        for i in site_less
    }  # fmt: skip
    assert len(keys) == len(site_less)  # a finding without a site is keyed by its text


# ── 5. the document date only on a fitting category ─────────────────────


@pytest.mark.parametrize(
    ("category", "marker_dated", "lesion_dated"),
    [
        ("report", False, False),  # a visit note restating both
        ("imaging", False, True),
        ("pathology", True, False),
        ("genetics", True, False),
        ("labs", True, False),
        (None, False, False),
    ],
)
async def test_document_date_only_on_a_fitting_category(db, category, marker_dated, lesion_dated):
    vocab = await _vocab(db)
    marker = _cand("biomarkers", marker_as_printed=MARKER, result_as_printed=MARKER_RESULT,
                   evidence=VISIT_LINES[0])  # fmt: skip
    lesion = _cand("lesions", lesion_as_printed=f"{SITE} {SEGMENT}", size_as_printed=SIZE,
                   unit_as_printed="mm", evidence=VISIT_LINES[1])  # fmt: skip
    for cand, dated in ((marker, marker_dated), (lesion, lesion_dated)):
        item = _verify(vocab, cand, VISIT, category)
        if dated:
            assert item["verification"] == "machine", item["reasons"]
            assert item["dates"]["date"]["iso"] == DAY
            assert item["derived"]["date_source"] == "document"
        else:
            assert item["reasons"] == ["date_missing"]
            assert "date" not in item["dates"] and "date_source" not in item["derived"]


async def test_a_printed_date_counts_on_any_category(db):
    vocab = await _vocab(db)
    printed = "MR 9.1.2031: v S3 ložisko 11 mm."
    cand = _cand("lesions", lesion_as_printed="S3", size_as_printed="11", unit_as_printed="mm",
                 date_as_printed="9.1.2031", evidence=printed)  # fmt: skip
    item = _verify(vocab, cand, printed, "report")
    assert item["verification"] == "machine" and item["derived"]["date_source"] == "printed"


async def test_restated_values_on_a_visit_note_are_stored_undated(db):
    await _doc(db, DOC_VISIT, [VISIT], "consultation")
    answer = {k: [] for k in lx.ONCOLOGY_DOCUMENT_KINDS}
    answer["biomarkers"] = [
        lx._item(
            "biomarkers",
            marker_as_printed=MARKER,
            result_as_printed=MARKER_RESULT,
            evidence=VISIT_LINES[0],
        )
    ]
    answer["lesions"] = [lx._item("lesions", lesion_as_printed=f"{SITE} {SEGMENT}",
                                  size_as_printed=SIZE, unit_as_printed="mm",
                                  evidence=VISIT_LINES[1])]  # fmt: skip
    out = await _extract(db, [VISIT], {VISIT: answer}, "consultation")
    await _store(db, DOC_VISIT, out)
    rows = await _records(db)
    assert rows and all(r["occurred_at"] is None and r["verification"] == "unverified"
                        for r in rows)  # fmt: skip
    assert all(json.loads(r["metadata_json"])["unverified_reasons"] == ["date_missing"]
               for r in rows)  # fmt: skip


# ── 6. read side: optional keys only ────────────────────────────────────


async def test_document_detail_and_feed_expose_the_new_fields_as_optional_keys(db):
    await _doc(db, DOC_CT, [CT_PAGE], "imaging")
    await _store(db, DOC_CT, await _extract(db, [CT_PAGE], {CT_PAGE: CT_ANSWER}, "imaging"))
    ctx = _ctx(db)
    detail = json.loads(await cf.document_detail(ctx, DOC_CT))
    facts = detail["facts"]
    lung = next(f for f in facts if f["label"] == LUNG["lesion_as_printed"])
    prev = float(LUNG["previous_size_as_printed"])
    assert {k: v for k, v in lung.items() if k.startswith("prior_")} == {
        "prior_value": prev, "prior_unit": "mm", "prior_dims_mm": [prev],
        "prior_printed": LUNG["previous_size_as_printed"], "prior_source": "same_report",
    }  # fmt: skip
    assert (lung["organ"], lung["side"], lung["segment"]) == (
        LUNG["organ_as_printed"], LUNG["side_as_printed"], LUNG["segment_as_printed"],
    )  # fmt: skip
    assert lung["mention"] == "measured" and "is_example" not in lung
    assert lung["value"] == float(LUNG["size_as_printed"])  # existing keys unchanged
    liver = next(f for f in facts if f["label"] == LIVER["lesion_as_printed"])
    assert liver["prior_examination"] == LIVER["compared_to"]
    assert liver["prior_date"].startswith("2030-") and "side" not in liver
    concl = next(f for f in facts if f["code"] == "IMAGING_CONCLUSION")
    assert concl["response"] == CT_ANSWER["conclusions"][0]["response_as_printed"]
    assert concl["value"] == CT_ANSWER["conclusions"][0]["text_as_printed"]
    finding = next(f for f in facts if f["code"] == "IMAGING_FINDING" and f["label"] == "Slezina")
    assert finding["value"] == "bez zmeny" and "site" not in finding  # label already says it
    plain = next(f for f in facts if f["code"] == "IMAGING_FINDING" and f["label"] is None)
    assert not any(k.startswith("prior_") for k in plain) and "response" not in plain
    absent = {f["value"]: f["mention"] for f in facts if f["code"] == "IMAGING_FINDING"}
    assert absent["Ascites sa nezobrazuje"] == "explicitly_absent"
    assert absent["bez zmeny"] == "described"

    feed = json.loads(await cf.dashboard_feed(ctx, kinds=["imaging"]))["facts"]
    by_code: dict[str, list] = {}
    for f in feed:
        by_code.setdefault(f["code"], []).append(f)
    assert {"LESION_SIZE", "IMAGING_FINDING", "IMAGING_CONCLUSION"} <= set(by_code)
    assert {f["prior_printed"] for f in by_code["LESION_SIZE"]} == {
        i["previous_size_as_printed"] for i in CT_ANSWER["lesions"]
    }
    sites = {f.get("site") for f in by_code["IMAGING_FINDING"]}
    assert "Slezina" in sites and None in sites  # a site-less finding has no site key
    (feed_concl,) = by_code["IMAGING_CONCLUSION"]
    assert feed_concl["response"] == CT_ANSWER["conclusions"][0]["response_as_printed"]
    for f in feed:  # the feed's own keys are all still there
        assert {"id", "code", "at", "verification", "document_id"} <= set(f)


async def test_timeline_carries_the_same_optional_imaging_keys(db):
    """#1095 remaining item: ``timeline`` rows of imaging facts get the feed's
    optional keys (prior size / compared examination, place words, mention,
    site, response); a row's own keys are unchanged."""
    await _doc(db, DOC_CT, [CT_PAGE], "imaging")
    await _store(db, DOC_CT, await _extract(db, [CT_PAGE], {CT_PAGE: CT_ANSWER}, "imaging"))
    ctx = _ctx(db)
    rows = json.loads(await cf.timeline(ctx, kinds=["imaging"], limit=100))["rows"]
    lesions = [r for r in rows if r.get("mention") == "measured"]
    assert {r["prior_printed"] for r in lesions} == {
        i["previous_size_as_printed"] for i in CT_ANSWER["lesions"]
    }
    liver = next(r for r in lesions if r.get("prior_examination"))
    assert liver["prior_examination"] == LIVER["compared_to"]
    assert any(r.get("response") == CT_ANSWER["conclusions"][0]["response_as_printed"]
               for r in rows)  # fmt: skip
    assert {"explicitly_absent", "described"} <= {r.get("mention") for r in rows}
    for r in rows:  # the timeline's own keys are all still there
        assert {"at", "kind", "entity", "entity_id"} <= set(r)


async def test_organ_descriptions_and_examples_are_findings(db):
    """Example 9: organ descriptions and a non-tumour description are findings
    (never lesions, no metastasis wording), "np." marks an example, an absence
    is explicit."""
    page = lx._EX9
    _, answer = next((p, a) for p, a in lx.EXAMPLES if p == page)
    assert not answer["lesions"] and not answer["diagnoses"]
    printed = " ".join(i["finding_as_printed"] for i in answer["findings"])
    assert "metast" not in printed.lower().replace("mts", "")  # only "mts" as printed
    await _doc(db, DOC_CT, [page], "imaging")
    out = await _extract(db, [page], {page: answer}, "imaging")
    assert out["counts"]["findings"] == {"machine": len(answer["findings"]), "unverified": 0}
    flags = {i["fields"]["finding_as_printed"]: i["derived"]["is_example"] for i in out["items"]}
    assert [k for k, v in flags.items() if v] == ["nezväčšené, np. paraaortálne drobné"]
    await _store(db, DOC_CT, out)
    feed = json.loads(await cf.dashboard_feed(_ctx(db), kinds=["imaging"]))["facts"]
    mention = {
        f.get("value_text", f.get("value")): (f["mention"], f.get("is_example")) for f in feed
    }
    assert mention["Implant. mts v malej panve nepozorovať"] == ("explicitly_absent", None)
    assert mention["nezväčšené, np. paraaortálne drobné"] == ("described", True)


async def test_lesion_place_words_are_checked_inside_the_evidence(db):
    vocab = await _vocab(db)
    wrong = _cand("lesions", **{**LUNG, "side_as_printed": "vľavo"})
    assert "side_not_in_evidence" in _verify(vocab, wrong, CT_PAGE)["reasons"]
    example = f"Uzliny: np. v {SEGMENT} uzol {SIZE} mm."
    cand = _cand("lesions", lesion_as_printed=SEGMENT, segment_as_printed=SEGMENT,
                 size_as_printed=SIZE, unit_as_printed="mm", evidence=example)  # fmt: skip
    item = _verify(vocab, cand, example)
    assert item["verification"] == "machine" and item["derived"]["is_example"] is True


def test_prior_without_a_printed_unit_keeps_the_number_only():
    meta = {"previous_size_printed": "9-10", "extractor": "x"}
    out = cf._imaging_extras({"code": "LESION_SIZE", "metadata_json": json.dumps(meta)})
    assert (out["prior_value"], out["prior_unit"], out["prior_source"]) == (
        10.0,
        None,
        "same_report",
    )


def test_imaging_extras_ignore_other_codes_and_bad_metadata():
    assert cf._imaging_extras({"code": "HGB", "metadata_json": "{}"}) == {}
    assert cf._imaging_extras({"code": "LESION_SIZE", "metadata_json": "{bad"}) == {}
    assert cf._imaging_extras({"code": "LESION_SIZE", "metadata_json": "{}"}) == {}
    assert cf._imaging_extras({"code": "IMAGING_FINDING", "label_original": "x",
                               "metadata_json": "{}"}) == {}  # fmt: skip


async def test_migration_113_codes_are_imaging_and_never_on_the_biomarker_side(db):
    vocab = await _vocab(db)
    for code in (clinical_store.FINDING_CODE, clinical_store.CONCLUSION_CODE):
        row = vocab.by_code[code]
        assert row["category"] == "imaging" and not row.get("aliases")
        assert vocab.match_biomarker(code) is None
