"""Imaging rows need an imaging examination (#1158, llm-clinical-v20, clinical
verifier 13).

Production finding (counts only): after the #1104 re-run many imaging rows of
a discharge report named no examination. Three generic causes:

1. a day/month/year date with "/" in an examination header was not read, so
   the bullets under it were not anchored;
2. lines of the physical (clinical) examination became imaging findings;
3. an endoscopy line became an imaging finding.

Now slash dates read like dotted ones (a two-digit year only when anchored),
an imaging item whose examination has no imaging modality is dropped as
``not_imaging_examination`` (counted, never stored), and a "- " bullet under a
dated modality header line takes that header as its examination.

Synthetic data only: invented wording, dates in 2031 and later.
"""

from __future__ import annotations

import json

import pytest

from oncofiles.cloud_guard import local_only
from oncofiles.curated import clinical_store
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.curated import verifier_clinical as vc
from oncofiles.curated.facts_rules import Vocabulary
from tests.helpers import PRIMARY_TEST_UUID

DOB = "2030-02-03"  # invented
DAY = "2031-12-20"  # the discharge report's date
CT_NAME = "CT brucha + MR"
DISCHARGE = "\n".join([
    "Prepúšťacia správa",
    "OBJEKTÍVNE VYŠETRENIE:",
    "Hlava: súmerná, zrenice izokorické.",
    "Abdomen: mäkké, nebolestivé, pečeň nehmatná.",
    "Končatiny bez opuchov.",
    "4/12/2031 kolonoskopia: sliznica hladká.",
    f"23/11/2031 {CT_NAME}",
    "- pečeň bez ložísk",
    "- slezina nezväčšená",
    "- obličky bez dilatácie",
    "Odporúčanie: kontrola o mesiac.",
])  # fmt: skip
LINES = DISCHARGE.splitlines()
CT_DAY = "2031-11-23"


def _finding(site, evidence, finding=None, **exam):
    return lx._item("findings", site_as_printed=site, presence="present", evidence=evidence,
                    finding_as_printed=finding or evidence.split(" ", 2)[-1], **exam)  # fmt: skip


CT_EXAM = {"exam_as_printed": CT_NAME, "exam_date_as_printed": "23/11/2031",
           "date_evidence": LINES[6], "context": "quoted_examination"}  # fmt: skip
# what a model may wrongly return for the discharge page's imaging request
WRONG_AND_RIGHT = {
    "findings": [
        # physical examination lines: no examination, or the objective heading
        _finding("Hlava", LINES[2], "súmerná, zrenice izokorické"),
        _finding(
            "Abdomen",
            LINES[3],
            "mäkké, nebolestivé, pečeň nehmatná",
            exam_as_printed="OBJEKTÍVNE VYŠETRENIE",
            context="quoted_examination",
        ),
        _finding(None, LINES[4], "Končatiny bez opuchov"),
        # the endoscopy line, with its own date
        _finding(
            "sliznica",
            LINES[5],
            "sliznica hladká",
            exam_as_printed="kolonoskopia",
            exam_date_as_printed="4/12/2031",
            date_evidence=LINES[5],
            context="quoted_examination",
        ),
        # the CT block: one bullet names its examination, two name none
        _finding("pečeň", LINES[7], "bez ložísk", **CT_EXAM),
        _finding("slezina", LINES[8], "nezväčšená", context="quoted_examination"),
        _finding("obličky", LINES[9], "bez dilatácie"),
    ],
    "lesions": [],
    "conclusions": [],
}


async def _vocab(db):
    return Vocabulary.from_rows(await db.fact_code_vocabulary())


def _chat(answers):
    def chat(system, user, info=None, **kw):
        if info is not None:
            info["finish_reason"] = "stop"
        profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
        answer = answers.get(profile, {})
        return json.dumps({k: answer.get(k, []) for k in lx.PROFILE_KINDS[profile]},
                          ensure_ascii=False)  # fmt: skip

    return chat


async def _extract(db, pages, *, category="discharge", answers=None):
    vocab = await _vocab(db)
    with local_only("test"):
        return lx.extract_document(
            list(enumerate(pages, 1)), vocab=vocab, report_date=DAY, birth_dates={DOB},
            chat=_chat(answers or {lx.IMAGING: WRONG_AND_RIGHT}), profile=lx.ONCOLOGY,
            document_category=category,
        )  # fmt: skip


def test_versions_are_bumped():
    assert lx.EXTRACTOR_VERSION == "llm-clinical-v20"
    assert vc.CLINICAL_VERIFIER_VERSION == 13


# ── dates ────────────────────────────────────────────────────────────────


def test_slash_dates_read_like_dotted_ones():
    assert vc.parse_any_date("23/11/2031") == ("2031-11-23", "day")
    assert vc.parse_any_date("4/12/2031") == ("2031-12-04", "day")
    assert vc.parse_any_date("31/2/2031") == (None, None)  # not a calendar day
    assert vc.parse_any_date("11/2031") == ("2031-11", "month")  # unchanged
    # dotted forms are unchanged
    assert vc.parse_any_date("23.11.2031") == ("2031-11-23", "day")
    assert vc.parse_any_date("5.3.32") == ("2032-03-05", "day")
    assert vc.parse_any_date("5. marca 2032") == ("2032-03-05", "day")


def test_a_two_digit_slash_year_needs_an_anchor():
    assert vc.parse_any_date("7/11/31") == (None, None)  # never a guessed century
    page = "Kontrola 7/11/2031.\nCT 7/11/31: bez zmeny."
    assert vc.parse_any_date("7/11/31", page=page) == ("2031-11-07", "day")
    assert vc.parse_any_date("7/11/31", page="CT 7/11/31") == (None, None)
    assert vc.parse_any_date("7/11/31", page="", document_date="2031-11-07") == (
        "2031-11-07", "day",
    )  # fmt: skip
    two = "7/11/2031 a 7/11/2131\n7/11/31"  # two candidate centuries: never a pick
    assert vc.parse_any_date("7/11/31", page=two) == (None, None)


def test_a_slash_date_is_found_on_the_page_and_in_the_evidence():
    assert vc.day_printed(CT_DAY, LINES[6])
    assert not vc.day_printed("2031-11-24", LINES[6])
    assert vc.day_printed(CT_DAY, "CT 23.11.2031")  # the dotted lookup is unchanged


def test_a_slash_dated_line_marks_an_imaging_block_and_a_context_line():
    assert lx.has_imaging_block("7/11/31 CT hrudníka")
    assert lx.has_imaging_block(LINES[6])
    assert not lx.has_imaging_block(LINES[5])  # an endoscopy is no imaging block
    filler = [f"Pečeň položka {n} bez zmeny." for n in range(12)]
    page = "\n".join([LINES[6], *filler])
    chunks = xcall.split_by_density(page, per_chunk=4, max_chunks=6, by_lines=True)
    assert chunks and len(chunks) > 1
    assert all(LINES[6] in c.context for c in chunks[1:])
    # the lab split (segments) never takes a slash line as Context
    assert not xcall._PRINTED_DATE.search(LINES[6])


# ── the slash-dated CT header anchors its bullets ───────────────────────


async def test_bullets_under_a_slash_dated_ct_header_anchor_to_one_examination(db):
    vocab = await _vocab(db)
    out = []
    for raw in WRONG_AND_RIGHT["findings"][4:]:
        cand, why = lx.normalize_item("findings", raw)
        assert why is None
        out.append(vc.verify_item({**cand, "page_number": 1}, page_text=DISCHARGE, vocab=vocab,
                                  report_date=DAY, birth_dates={DOB},
                                  document_category="discharge"))  # fmt: skip
    assert [it["verification"] for it in out] == ["machine"] * 3, [it["reasons"] for it in out]
    keys = {it["derived"]["examination"]["key"] for it in out}
    assert len(keys) == 1
    assert {it["dates"]["date"]["iso"] for it in out} == {CT_DAY}
    assert {it["derived"]["date_source"] for it in out} == {"examination"}
    # the two bullets naming no examination took the header (copied from the page)
    rescued = out[1:]
    assert all(it["derived"]["date_evidence_from"] == "bullet_header" for it in rescued)
    assert all(it["fields"]["exam_as_printed"] == CT_NAME for it in rescued)
    assert all(it["fields"]["date_evidence"] == LINES[6] for it in rescued)


def test_bullet_header_is_generic_and_never_picks_between_two():
    assert vc.bullet_header(LINES[8], DISCHARGE) == {
        "exam_as_printed": CT_NAME, "exam_date_as_printed": "23/11/2031",
        "date_evidence": LINES[6],
    }  # fmt: skip
    assert vc.bullet_header(LINES[3], DISCHARGE) is None  # not a bullet
    no_modality = "4/12/2031 kolonoskopia\n- sliznica hladká"
    assert vc.bullet_header("- sliznica hladká", no_modality) is None
    blank_between = f"{LINES[6]}\n\n- pečeň bez ložísk"
    assert vc.bullet_header("- pečeň bez ložísk", blank_between) is None
    two = f"{LINES[6]}\n- pečeň bez ložísk\n17/8/2033 MR hlavy\n- pečeň bez ložísk"
    assert vc.bullet_header("pečeň bez ložísk", two) is None
    dotted = "CT brucha 23.11.2031:\n- pečeň bez ložísk"
    assert vc.bullet_header("pečeň bez ložísk", dotted)["exam_date_as_printed"] == "23.11.2031"


async def test_a_named_examination_without_date_takes_the_slash_heading(db):
    raw = _finding("slezina", LINES[8], "nezväčšená", exam_as_printed=CT_NAME,
                   context="quoted_examination")  # fmt: skip
    cand, _ = lx.normalize_item("findings", raw)
    item = vc.verify_item({**cand, "page_number": 1}, page_text=DISCHARGE,
                          vocab=await _vocab(db), report_date=DAY, birth_dates={DOB},
                          document_category="discharge")  # fmt: skip
    assert item["verification"] == "machine", item["reasons"]
    assert item["derived"]["exam_date"] == {"iso": CT_DAY, "precision": "day"}


# ── physical examination and endoscopy are not imaging ──────────────────


async def test_physical_examination_and_endoscopy_give_no_imaging_rows(db):
    out = await _extract(db, [DISCHARGE])
    findings = [it for it in out["items"] if it["kind"] == "findings"]
    assert {it["evidence"] for it in findings} == set(LINES[7:10])
    assert all(it["verification"] == "machine" for it in findings)
    assert out["dropped"]["findings:not_imaging_examination"] == 4
    assert out["imaging"]["not_imaging_examination"] == 4
    assert out["counts"]["findings"] == {"machine": 3, "unverified": 0}
    # the report carries counts and codes only
    dumped = json.dumps({k: out[k] for k in ("dropped", "imaging", "counts")},
                        ensure_ascii=False)  # fmt: skip
    for printed in ("Hlava", "kolonoskopia", "nehmatná", "sliznica"):
        assert printed not in dumped


def test_is_imaging_item_by_modality_identity_and_category():
    def item(kind="findings", exam=None, derived=None):
        return {"kind": kind, "fields": {"exam_as_printed": exam}, "derived": derived or {}}

    assert vc.is_imaging_item(item(exam="CT hrudníka"), "report")
    assert vc.is_imaging_item(item(exam="USG krku"), "discharge")
    assert not vc.is_imaging_item(item(exam="kolonoskopia"), "discharge")
    assert not vc.is_imaging_item(item(exam="gastroskopia"), "imaging")  # named: not imaging
    assert not vc.is_imaging_item(item(exam="Objektívne vyšetrenie"), "report")
    assert not vc.is_imaging_item(item(), "discharge")  # names none, not an imaging report
    assert vc.is_imaging_item(item(), "imaging")  # an imaging report's own examination
    assert vc.is_imaging_item(item(derived={"examination": {"key": "k"}}), "report")
    for kind in ("lesions", "conclusions"):
        assert not vc.is_imaging_item(item(kind=kind, exam="kolonoskopia"), "report")
    assert vc.is_imaging_item(item(kind="procedures"), "report")  # other kinds untouched


async def test_an_imaging_report_keeps_its_unnamed_findings(db):
    page = "\n".join(["MR pečene", "Dátum vyšetrenia: 6.5.2032", "Slezina bez zmeny."])
    answers = {
        lx.EXAMINATION: {"examinations": [lx._item(
            "examinations", exam_as_printed="MR pečene", exam_date_as_printed="6.5.2032",
            date_evidence="Dátum vyšetrenia: 6.5.2032", evidence="MR pečene")]},
        lx.IMAGING_REPORT: {"findings": [_finding("Slezina", "Slezina bez zmeny.", "bez zmeny",
                                                  context="this_examination")]},
    }  # fmt: skip
    out = await _extract(db, [page], category="imaging", answers=answers)
    findings = [it for it in out["items"] if it["kind"] == "findings"]
    assert len(findings) == 1 and findings[0]["verification"] == "machine"
    assert "findings:not_imaging_examination" not in out["dropped"]


async def test_dropped_rows_are_never_stored(db):
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, document_date) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
        (11580, "gdrive:g11580", "d.pdf", "d.pdf", "discharge", "application/pdf",
         PRIMARY_TEST_UUID, DAY),
    )  # fmt: skip
    await db.db.commit()
    out = await _extract(db, [DISCHARGE])
    await clinical_store.store_document(
        db, patient_id=PRIMARY_TEST_UUID, document_id=11580, items=out["items"],
        document_date=DAY, birth_dates={DOB}, model="mock-model",
    )  # fmt: skip
    async with db.db.execute(
        "SELECT evidence FROM clinical_records WHERE patient_id = ? AND code = ? "
        "AND deleted_at IS NULL",
        (PRIMARY_TEST_UUID, "IMAGING_FINDING"),
    ) as cur:
        stored = {r["evidence"] for r in await cur.fetchall()}
    assert stored == set(LINES[7:10])


@pytest.mark.parametrize("page", [lx._EX12])
def test_worked_example_12_teaches_no_imaging_item_for_the_exam_and_endoscopy(page):
    answer = dict(lx.IMAGING_EXAMPLES)[page]
    assert {it["evidence"] for it in answer["findings"]} == set(page.splitlines()[5:7])
    assert not answer["lesions"] and not answer["conclusions"]
    assert page in lx.IMAGING_SYSTEM_PROMPT and page not in lx.SYSTEM_PROMPT
    assert "Not imaging, never an item" in lx.IMAGING_SYSTEM_PROMPT
    assert "Not imaging, never an item" in lx.IMAGING_REPORT_SYSTEM_PROMPT
    assert "Not imaging" not in lx.SYSTEM_PROMPT  # the oncology request is unchanged
