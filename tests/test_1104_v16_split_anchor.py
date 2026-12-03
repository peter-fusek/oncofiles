"""A split page keeps its examination anchor (#1104, llm-clinical-v16, verifier 9).

Production dry run of v15 (counts only):

* a 2-page imaging report whose pages were both split into parts returned no
  examination item, so its lesions stayed unanchored (an unsplit 1-page
  report worked);
* a visit page's imaging pass recovered in parts, but its 22 items failed
  ``exam_not_in_evidence`` / ``date_missing``: their block heading stood only
  in the parts' Context;
* the per-page findings cap dropped real findings of the split pages.

v16: the report's examination is its own small request on the head of page
one (never split); an item whose reference fails only on its heading line
takes the ONE page line holding the examination's words and date; the
findings cap is per part of a split page, up to a bound.

Synthetic data only: invented pages dated 2032, built from named constants.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import PRIMARY_TEST_UUID

DOB = "2030-01-02"  # invented
EXAM_NAME = "MR brucha s k.l."
EXAM_LINE = "Dátum vyšetrenia: 6.5.2032"
EXAM_DAY, REPORT_DAY = "2032-05-06", "2032-05-07"
HEADING = "CT staging: 9.1.2032"
HEADING_DAY, VISIT_DAY = "2032-01-09", "2032-03-03"
N_FINDINGS = 44  # well over the old per-page cap
FINDINGS = [f"Orgán{chr(ord('A') + i // 26)}{chr(ord('a') + i % 26)} bez zmeny."
            for i in range(N_FINDINGS)]  # fmt: skip
REPORT = "\n".join([EXAM_NAME, EXAM_LINE, *FINDINGS])
VISIT = "\n".join(["Ambulantná kontrola 3.3.2032, onkológia", HEADING, *FINDINGS,
                   "Pokračovať v liečbe."])  # fmt: skip
DOC_REPORT, DOC_VISIT = 11161, 11162


class Model:
    """Fake local model. Imaging parts: one finding per finding line of the
    part's Text, truncated above ``fits`` lines; ``style`` decides what the
    items say about their examination."""

    def __init__(self, style: str, fits: int = 10, findings=FINDINGS) -> None:
        self.style, self.fits, self.findings = style, fits, set(findings)
        self.calls: list[str] = []

    def _finding(self, line: str) -> dict:
        exam = {
            "report": {"context": "this_examination"},  # names no examination
            # the production failure: the name, but no date and no heading line
            "visit_no_date": {"exam_as_printed": "CT staging", "context": "quoted_examination"},
            # the date, but the visit line as its date evidence
            "visit_wrong_line": {"exam_as_printed": "CT staging",
                                 "exam_date_as_printed": "9.1.2032",
                                 "date_evidence": VISIT.split("\n")[0],
                                 "context": "quoted_examination"},
        }[self.style]  # fmt: skip
        return lx._item("findings", site_as_printed=line.split()[0], finding_as_printed="bez zmeny",
                        presence="present", evidence=line, **exam)  # fmt: skip

    def __call__(self, system, user, info=None, **kw):
        info = info if info is not None else {}
        info["finish_reason"] = "stop"
        profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
        self.calls.append(profile)
        if profile == lx.ONCOLOGY:
            return json.dumps({k: [] for k in lx.PROFILE_KINDS[lx.ONCOLOGY]})
        if profile == lx.EXAMINATION:
            assert len(user.split("\n")) <= lx.HEAD_LINES + 1  # the head only
            items = []
            if EXAM_NAME in user:
                items = [lx._item("examinations", exam_as_printed=EXAM_NAME,
                                  exam_date_as_printed="6.5.2032", date_evidence=EXAM_LINE,
                                  evidence=EXAM_NAME)]  # fmt: skip
            return json.dumps({"examinations": items}, ensure_ascii=False)
        text = user.split("\nText:\n", 1)[1] if "\nText:\n" in user else user
        lines = [x for x in text.split("\n") if x in self.findings]
        if len(lines) > self.fits:
            info["finish_reason"] = "length"
            return '{"findings": ['
        answer = {k: [] for k in lx.PROFILE_KINDS[profile]}
        answer["findings"] = [self._finding(x) for x in lines]
        return json.dumps(answer, ensure_ascii=False)


async def _extract(db, page, category, model, report_date):
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    with local_only("test"):
        return lx.extract_document(
            [(1, page)], vocab=vocab, report_date=report_date, birth_dates={DOB}, chat=model,
            document_category=category,
        )  # fmt: skip


async def _rows(db, table, where=""):
    sql = f"SELECT * FROM {table} WHERE patient_id = ? AND deleted_at IS NULL"
    async with db.db.execute(sql + (f" AND {where}" if where else "") + " ORDER BY id",
                             (PRIMARY_TEST_UUID,)) as cur:  # fmt: skip
        return [dict(r) for r in await cur.fetchall()]


async def test_a_split_imaging_report_keeps_one_examination_and_links_every_item(db):
    model = Model("report")
    out = await _extract(db, REPORT, "imaging", model, REPORT_DAY)
    diag = out["page_diagnostics"]
    assert diag["1"]["split"] and diag["1"]["split_trigger"] == "proactive"
    assert not diag["1:examination"]["split"]  # one small call on the head
    assert model.calls.count(lx.EXAMINATION) == 1
    assert out["counts"]["examinations"] == {"machine": 1, "unverified": 0}
    findings = [i for i in out["items"] if i["kind"] == "findings"]
    assert len(findings) == N_FINDINGS and out["dropped"] == {}
    (exam,) = [i for i in out["items"] if i["kind"] == "examinations"]
    key = exam["derived"]["examination"]["key"]
    assert all(i["derived"]["examination"]["key"] == key for i in findings)
    assert all(i["dates"]["date"]["iso"] == EXAM_DAY for i in findings)
    assert all(i["verification"] == "machine" for i in findings)
    assert out["imaging"]["linked_to_report_examination"] == N_FINDINGS

    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, document_date) "
        "VALUES (?, ?, 'r.pdf', 'r.pdf', 'imaging', 'application/pdf', 1, ?, ?, ?)",
        (DOC_REPORT, f"gdrive:g{DOC_REPORT}", PRIMARY_TEST_UUID, f"g{DOC_REPORT}", REPORT_DAY),
    )
    await db.db.commit()
    await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=DOC_REPORT, items=out["items"],
        document_date=REPORT_DAY, birth_dates={DOB}, model="mock-model",
    )  # fmt: skip
    (proc,) = await _rows(db, "procedures", "kind = 'imaging'")
    assert proc["performed_at"] == EXAM_DAY
    facts = await _rows(db, "clinical_records", f"source_document_id = {DOC_REPORT}")
    assert len(facts) == N_FINDINGS
    assert {json.loads(f["metadata_json"])["imaging_procedure_id"] for f in facts} == {proc["id"]}


@pytest.mark.parametrize("style", ["visit_no_date", "visit_wrong_line"])
async def test_a_split_visit_page_dates_items_by_the_heading_in_context(db, style):
    model = Model(style)
    out = await _extract(db, VISIT, "report", model, VISIT_DAY)
    diag = out["page_diagnostics"]["1:imaging"]
    assert diag["split"] and out["pages_not_assessed"] == []
    findings = [i for i in out["items"] if i["kind"] == "findings"]
    assert len(findings) == N_FINDINGS and out["dropped"] == {}  # no over_page_cap drop
    assert all(i["verification"] == "machine" for i in findings), {
        r for i in findings for r in i["reasons"]
    }
    assert {i["derived"]["examination"]["key"] for i in findings} == {f"CT|{HEADING_DAY}|"}
    assert {i["dates"]["date"]["iso"] for i in findings} == {HEADING_DAY}  # never the visit's
    assert {i["derived"]["date_evidence_from"] for i in findings} == {"page_heading"}


async def test_the_findings_cap_is_per_part_with_a_page_bound(db):
    assert lx.MAX_FINDINGS_PER_SPLIT_PAGE >= lx.MAX_FINDINGS_PER_PAGE
    letters = "abcdefghijkl"
    many = [f"Uzol{a}{b} bez zmeny." for a in letters for b in letters[:10]]  # 120 lines
    page = "\n".join([HEADING, *many])
    # six parts of about twenty lines each (the part bound), every part answered
    model = Model("visit_no_date", fits=len(many), findings=many)
    out = await _extract(db, page, "report", model, VISIT_DAY)
    assert out["page_diagnostics"]["1:imaging"]["chunk_count"] == lx.IMAGING_DENSITY.max_chunks
    findings = [i for i in out["items"] if i["kind"] == "findings"]
    assert len(findings) == lx.MAX_FINDINGS_PER_SPLIT_PAGE  # the bound still holds
    assert out["dropped"] == {"findings:over_page_cap": len(many) - lx.MAX_FINDINGS_PER_SPLIT_PAGE}
