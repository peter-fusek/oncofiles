"""#814 / #1137: model-proposed codes for lab labels no alias maps.

* Off by default (``LLM_LAB_CODE_PROPOSALS``, only the exact value ``true``):
  with the step off no extra call is made and every extraction request and
  verdict is unchanged.
* One extra local model call per document for the distinct unmapped labels,
  thinking off with the reasoning marker, caller ``extract_lab_code`` (task
  ``extract_lab``); only labels, units and vocabulary candidates are sent,
  never a value.
* A deterministic check decides: code exists (lab side) and was offered, the
  printed unit converts, the value is plausible. An accepted fact is coded
  and ALWAYS unverified (``code_proposed_by_model``); no alias is written.

Fake model server = ``httpx.MockTransport`` (no socket). Synthetic data only:
invented labels, values and dates (2031+).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging

import httpx
import pytest

from oncofiles import config, pre_store
from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm, llm_code_proposals, llm_extract, llm_extract_call, scorecard
from oncofiles.curated import llm_code_proposals as cp
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID

URL = "http://127.0.0.1:1/v1"
MODEL = "invented/lab-model"
_RealClient = httpx.Client
DAY = "2031-02-03"
DOB = "2030-01-05"
DOC = 8141

VOCAB = Vocabulary.from_rows(
    [
        {"code": "GLU", "category": "lab", "name_sk": "Glukóza", "name_en": "Glucose",
         "unit_canonical": "mmol/L", "aliases": ["GLU", "Glukóza"], "unit_conversions": {},
         "plausible_low": 0, "plausible_high": 60},
        {"code": "CRP", "category": "lab", "name_sk": "C-reaktívny proteín",
         "name_en": "C-reactive protein", "unit_canonical": "mg/L", "aliases": ["CRP"],
         "unit_conversions": {"mg/dl": 10}, "plausible_low": 0, "plausible_high": 1000},
        {"code": "ALT", "category": "lab", "name_sk": "ALT", "name_en": "Alanine transaminase",
         "unit_canonical": "µkat/L", "aliases": ["ALT"], "unit_conversions": {}},
        {"code": "INDEX_Q", "category": "lab", "name_sk": "Index Q", "name_en": "Index Q",
         "unit_canonical": None, "aliases": ["Index Q"], "unit_conversions": {}},
        {"code": "GENE_Z", "category": "genetic_variant", "name_sk": "Gén Z",
         "name_en": "Gene Z", "unit_canonical": "mg/L", "aliases": ["GENE_Z"],
         "unit_conversions": {}},
    ]
)  # fmt: skip

DATE_LINE = "Dátum odberu: 3.2.2031"
ROWS = [  # label, value, unit, evidence
    ("S-GLU", "5,61", "mmol/l", "S-GLU 5,61 mmol/l"),
    ("S-Faktor Kappa", "1,5", "mg/l", "S-Faktor Kappa 1,5 mg/l"),
    ("S-Faktor Sigma", "2500", "mg/l", "S-Faktor Sigma 2500 mg/l"),
    ("S-Index Omega", "7,2", "mmol/l", "S-Index Omega 7,2 mmol/l"),
    ("S-Faktor Tau", "3,3", "mmol/l", "S-Faktor Tau 3,3 mmol/l"),
    ("S-Index Rho", "4,4", "mmol/l", "S-Index Rho 4,4 mmol/l"),
]
PAGE = "\n".join(["Laboratórny nález", DATE_LINE, *(r[3] for r in ROWS)])
# what the fake model proposes per label
PROPOSALS = {
    "S-Faktor Kappa": "CRP",  # accepted (unit and value fit)
    "S-Faktor Sigma": "CRP",  # implausible: 2500 > 1000
    "S-Index Omega": "ALT",  # a real code, but its unit was never offered
    "S-Faktor Tau": "none",  # model_none
    "S-Index Rho": "NOPE_X",  # code_unknown
}


def _facts_answer(rows=ROWS) -> str:
    return json.dumps({"facts": [
        {"label_as_printed": label, "value": v, "comparator": None, "unit_as_printed": u,
         "ref_range_as_printed": None, "flag_as_printed": None, "date_as_printed": "3.2.2031",
         "date_role": "sample", "date_evidence": DATE_LINE, "evidence": ev}
        for label, v, u, ev in rows
    ]}, ensure_ascii=False)  # fmt: skip


class FakeLM:
    """``POST /chat/completions``: the facts answer for an extraction request,
    the proposals for a code proposal request (``proposal_reply`` overrides)."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.raw: list[bytes] = []
        self.proposal_reply: httpx.Response | None = None
        self.proposals = dict(PROPOSALS)
        self.rows = ROWS  # what the extraction answer lists

    @staticmethod
    def is_proposal(body: dict) -> bool:
        return "map printed laboratory test names" in body["messages"][0]["content"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.raw.append(request.content)
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.is_proposal(body):
            if self.proposal_reply is not None:
                return self.proposal_reply
            asked = json.loads(body["messages"][1]["content"])["labels"]
            content = json.dumps({"proposals": [
                {"id": it["id"], "code": self.proposals.get(it["label"], "none")} for it in asked
            ]})  # fmt: skip
        else:
            content = _facts_answer(self.rows)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20},
        })  # fmt: skip

    def client(self, **_kw) -> httpx.Client:
        return _RealClient(transport=httpx.MockTransport(self.handler))

    def proposal_bodies(self) -> list[dict]:
        return [b for b in self.bodies if self.is_proposal(b)]


@pytest.fixture
def fake(monkeypatch):
    lm = FakeLM()
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", URL)
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", MODEL)
    monkeypatch.setattr(config, "LOCAL_LLM_API_KEY", "")
    monkeypatch.setattr(config, "LLM_LAB_CODE_PROPOSALS", False)
    monkeypatch.setattr(llm, "_ROUTES", {})
    monkeypatch.setattr(llm.httpx, "Client", lm.client)
    return lm


def _extract(code_proposals=None):
    cfg = llm_extract_call.settings(code_proposals=code_proposals)
    with local_only("test lab extract"):
        return llm_extract.extract_document(
            [(1, PAGE)], vocab=VOCAB, report_date=DAY, birth_dates={DOB}, cfg=cfg,
            document_category="labs",
        )  # fmt: skip


def _by_label(out) -> dict[str, dict]:
    return {f["label"]: f for f in out["facts"]}


# ── switch ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "on"),
    [(None, False), ("true", True), ("True", False), ("1", False), ("yes", False),
     (" true", False)],
)  # fmt: skip
def test_only_the_exact_value_true_turns_it_on(monkeypatch, raw, on):
    if raw is None:
        monkeypatch.delenv("LLM_LAB_CODE_PROPOSALS", raising=False)
    else:
        monkeypatch.setenv("LLM_LAB_CODE_PROPOSALS", raw)
    try:
        assert importlib.reload(config).LLM_LAB_CODE_PROPOSALS is on
    finally:
        monkeypatch.delenv("LLM_LAB_CODE_PROPOSALS", raising=False)
        importlib.reload(config)


def test_a_per_job_override_beats_the_env(monkeypatch):
    monkeypatch.setattr(config, "LLM_LAB_CODE_PROPOSALS", False)
    assert cp.enabled() is False and cp.enabled("on") is True
    monkeypatch.setattr(config, "LLM_LAB_CODE_PROPOSALS", True)
    assert cp.enabled() is True and cp.enabled("off") is False
    assert llm_extract_call.settings(code_proposals="on").code_proposals is True


def test_overrides_are_validated_and_refused_on_a_write():
    with pytest.raises(ValueError, match="code_proposals"):
        llm_extract_call.validate_overrides(code_proposals="maybe")
    with pytest.raises(ValueError, match="dry run"):
        llm_extract_call.refuse_overrides_on_write(write=True, code_proposals="on")
    llm_extract_call.refuse_overrides_on_write(write=False, code_proposals="on")


def test_the_settings_report_is_unchanged_with_the_step_off(monkeypatch):
    monkeypatch.setattr(config, "LLM_LAB_CODE_PROPOSALS", False)
    assert "code_proposals" not in llm_extract_call.settings().report()
    assert llm_extract_call.settings(code_proposals="on").report()["code_proposals"] == "on"


def test_the_caller_code_belongs_to_the_lab_extractor_task():
    assert "extract_lab_code" in llm.CALLERS
    assert llm.CALLER_TASKS["extract_lab_code"] == "extract_lab"


# ── candidates and the deterministic check ──────────────────────────────


def test_candidates_need_a_convertible_unit_and_never_the_gene_side():
    codes = [r["code"] for r in cp.candidates(VOCAB, "S-Faktor Kappa", "mg/l")]
    assert codes == ["CRP"]  # GENE_Z has mg/L but is a gene code
    assert [r["code"] for r in cp.candidates(VOCAB, "Faktor", "mg/dl")] == ["CRP"]  # converts
    assert [r["code"] for r in cp.candidates(VOCAB, "Index W", None)] == ["INDEX_Q"]  # unitless
    assert cp.candidates(VOCAB, "Faktor", "arb.j.") == []


def test_candidates_rank_by_word_overlap():
    vocab = Vocabulary.from_rows([
        {"code": "AAA", "category": "lab", "name_sk": "Prvý", "name_en": "First",
         "unit_canonical": "mmol/L", "aliases": [], "unit_conversions": {}},
        {"code": "UREA", "category": "lab", "name_sk": "Močovina", "name_en": "Urea",
         "unit_canonical": "mmol/L", "aliases": ["Urea"], "unit_conversions": {}},
    ])  # fmt: skip
    assert [r["code"] for r in cp.candidates(vocab, "S-Močoviny", "mmol/l")] == ["UREA", "AAA"]


def _fact(value=1.5, unit="mg/l"):
    return {"label": "S-Faktor Kappa", "unit": unit, "value_num": value,
            "metadata": {"unverified_reasons": ["label_unmapped"]}}  # fmt: skip


@pytest.mark.parametrize(
    ("code", "offered", "fact", "result"),
    [
        (None, {"CRP"}, _fact(), "model_none"),
        ("NOPE", {"CRP"}, _fact(), "code_unknown"),
        ("GENE_Z", {"GENE_Z"}, _fact(), "code_unknown"),  # lab side only
        ("ALT", {"CRP"}, _fact(), "not_a_candidate"),
        ("ALT", {"ALT"}, _fact(), "unit_unconvertible"),
        ("CRP", {"CRP"}, _fact(value=2500), "implausible"),
        ("CRP", {"CRP"}, _fact(value=150, unit="mg/dl"), "implausible"),  # 1500 mg/L
        ("CRP", {"CRP"}, _fact(value=1.5, unit="mg/dl"), "accepted"),
        ("INDEX_Q", {"INDEX_Q"}, _fact(unit=None), "accepted"),
        ("INDEX_Q", {"INDEX_Q"}, _fact(unit="mg/l"), "unit_unconvertible"),
    ],
)
def test_check(code, offered, fact, result):
    assert cp.check(VOCAB, code, offered, fact)[0] == result


def test_check_converts_the_value():
    assert cp.check(VOCAB, "CRP", {"CRP"}, _fact(value=1.5, unit="mg/dl")) == ("accepted", 15.0)


# ── end to end through the real llm.chat (fake server) ──────────────────


def test_off_by_default_no_extra_call_and_nothing_changes(fake):
    out = _extract()
    assert "code_proposals" not in out
    assert len(fake.bodies) == 1 and not fake.proposal_bodies()
    facts = _by_label(out)
    assert facts["S-GLU"]["verification"] == "machine"
    kappa = facts["S-Faktor Kappa"]
    assert kappa["code"] is None and "label_unmapped" in kappa["metadata"]["unverified_reasons"]


def test_the_extraction_request_and_verdicts_are_the_same_with_the_step_on(fake):
    off = _extract("off")
    off_raw = list(fake.raw)
    fake.raw.clear()
    fake.bodies.clear()
    on = _extract("on")
    assert fake.raw[0] == off_raw[0]  # byte for byte
    assert len(fake.raw) == 2  # plus ONE proposal call for the whole document
    assert _by_label(on)["S-GLU"] == _by_label(off)["S-GLU"]


def test_proposals_are_checked_and_accepted_facts_stay_unverified(fake):
    out = _extract("on")
    facts = _by_label(out)
    kappa = facts["S-Faktor Kappa"]
    assert kappa["code"] == "CRP" and kappa["verification"] == "unverified"
    assert kappa["value_canonical"] == 1.5 and kappa["unit_canonical"] == "mg/L"
    meta = kappa["metadata"]
    assert meta["proposed_code"] == "CRP" and meta["proposal_source"] == "model"
    assert meta["unverified_reasons"] == ["code_proposed_by_model"]
    for label in ("S-Faktor Sigma", "S-Index Omega", "S-Faktor Tau", "S-Index Rho"):
        f = facts[label]
        assert f["code"] is None and "proposed_code" not in f["metadata"], label
        assert f["metadata"]["unverified_reasons"] == ["label_unmapped"], label
    rep = out["code_proposals"]
    asked = len(PROPOSALS)
    assert (rep["facts"], rep["labels_asked"], rep["accepted"]) == (asked, asked, True)
    expected = ("code_unknown", "implausible", "model_none", "not_a_candidate")
    assert rep["rejected"] == dict.fromkeys(expected, True)
    listed = {(i["label"], i["proposed_code"], i["result"]) for i in rep["list"]}
    assert ("S-Faktor Kappa", "CRP", "accepted") in listed
    assert ("S-Index Omega", "ALT", "not_a_candidate") in listed
    assert ("S-Faktor Tau", None, "model_none") in listed
    assert not any(i["label_masked"] for i in rep["list"])


def test_the_proposal_request_is_local_lean_and_without_values(fake, caplog):
    with caplog.at_level(logging.INFO):
        _extract("on")
    (body,) = fake.proposal_bodies()
    system, user = body["messages"][0]["content"], body["messages"][1]["content"]
    assert system.endswith(llm.REASONING_OFF_MARKER) and llm.NO_THINK not in system
    asked = json.loads(user)["labels"]
    assert {a["label"] for a in asked} == set(PROPOSALS)  # mapped labels are never asked
    for value in ("1,5", "2500", "7,2", "3,3", "4,4", "3.2.2031"):
        assert value not in user
    kappa = next(a for a in asked if a["label"] == "S-Faktor Kappa")
    assert [c["code"] for c in kappa["candidates"]] == ["CRP"]
    assert kappa["candidates"][0]["plausible"] == [0.0, 1000.0]
    assert body["max_tokens"] == config.LLM_EXTRACT_ANSWER_BUDGET
    lines = [r.getMessage() for r in caplog.records if "local llm call:" in r.getMessage()]
    assert any("caller=extract_lab_code" in line for line in lines), lines


def test_a_failed_call_changes_nothing(fake):
    fake.proposal_reply = httpx.Response(500, json={"error": "boom"})
    out = _extract("on")
    rep = out["code_proposals"]
    assert rep["accepted"] == 0 and rep["rejected"] == {"call_failed": 5}
    assert rep["call"]["error_kind"]
    assert all(f["code"] in (None, "GLU") for f in out["facts"])


def test_a_missing_answer_entry_is_no_answer(fake):
    fake.proposal_reply = httpx.Response(200, json={
        "choices": [{"message": {"content": '{"proposals": []}'}, "finish_reason": "stop"}],
    })  # fmt: skip
    assert _extract("on")["code_proposals"]["rejected"] == {"no_answer": 5}


def test_a_label_without_candidates_is_never_asked(fake):
    fake.rows = [("S-Divný test", "2", "arb.j.", "S-Divný test 2 arb.j.")]
    page_text = "\n".join([DATE_LINE, *(r[-1] for r in fake.rows)])
    cfg = llm_extract_call.settings(code_proposals="on")
    with local_only("test lab extract"):
        out = llm_extract.extract_document(
            list(enumerate([page_text], start=1)), vocab=VOCAB, report_date=DAY,
            birth_dates={DOB}, cfg=cfg, document_category="labs",
        )  # fmt: skip
    assert out["facts"][0]["code"] is None
    assert out["code_proposals"]["rejected"] == {"no_candidates": 1}
    assert not fake.proposal_bodies()  # nothing to ask: no call


def test_a_fuzzy_label_is_recoded_and_loses_its_vocabulary_reasons():
    fact = {"label": "x", "code": "ALT", "unit": "mg/l", "value_num": 1.5, "category": "lab",
            "verification": "unverified",
            "metadata": {"unverified_reasons": ["label_fuzzy", "unit_unconvertible",
                                                "date_unknown"]}}  # fmt: skip
    cp.apply(fact, VOCAB.by_code["CRP"], 1.5)
    assert fact["code"] == "CRP" and fact["verification"] == "unverified"
    assert fact["metadata"]["unverified_reasons"] == ["date_unknown", "code_proposed_by_model"]


def test_the_review_list_masks_digits_and_bounds_its_size():
    rows, omitted = cp.review_list([
        ("S-Faktor 12", "mg/l", "CRP", "accepted"),
        ("S-Faktor 12", "mg/l", "CRP", "accepted"),
        ("x" * 61, "", None, "model_none"),
    ])  # fmt: skip
    assert omitted == 1
    assert rows == [{"label": "S-Faktor 99", "label_masked": True, "proposed_code": "CRP",
                     "result": "accepted", "count": 2, "unit": "mg/l"}]  # fmt: skip


def test_the_reasoning_channel_needs_one_valid_object():
    assert cp.parse_reasoning('{"proposals": [{"id": 1, "code": "CRP"}]}') == {1: "CRP"}
    with pytest.raises(llm_extract_call.AnswerError):
        cp.parse_reasoning('{"proposals": []} {"proposals": [{"id": 1, "code": "CRP"}]}')
    assert cp.parse_answer('```json\n{"proposals": [{"id": 2, "code": "none"}]}\n```') == {2: None}


def test_propose_refuses_outside_local_only():
    from oncofiles.cloud_guard import CloudForbiddenError

    with pytest.raises(CloudForbiddenError):
        cp.propose([], vocab=VOCAB, cfg=llm_extract_call.settings())


# ── scorecard ───────────────────────────────────────────────────────────


def test_scorecard_records_the_step_as_another_definition():
    base = {"extractor": "x", "verifier": 6, "clinical_extractor": "c", "clinical_verifier": 1}
    off, on = scorecard.versions(**base), scorecard.versions(**base, code_proposals="on")
    assert "code_proposals" not in off and on["code_proposals"] == "on"
    assert scorecard.definition_changed(off, on) == {"code_proposals": [None, "on"]}


def test_the_lab_card_rechecks_the_list():
    counts = dict.fromkeys(("facts", "labels", "labels_asked"), len("ab"))
    counts.update(accepted=len("a"), rejected={"model_none": len("a")})
    entry = {"result": "compared", "code_proposals": counts,
             "code_proposal_list": [
                 {"label": "S-Faktor 99", "label_masked": True, "proposed_code": "CRP",
                  "result": "accepted", "count": 1},
                 {"label": "S-Faktor 12", "label_masked": False, "proposed_code": "CRP",
                  "result": "accepted", "count": 1},  # an unmasked digit: dropped
             ]}  # fmt: skip
    card = scorecard.lab_card(entry)
    assert card["code_proposals"]["accepted"] == 1
    assert [i["label"] for i in card["code_proposal_list"]] == ["S-Faktor 99"]


# ── through the tools (DB, fake server) ─────────────────────────────────


async def _seed(db):
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{DOC}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, 'labs', 'application/pdf', 1, ?, ?, ?, ?)",
        (DOC, f"gdrive:g{DOC}", f"d{DOC}.pdf", f"d{DOC}.pdf", PRIMARY_TEST_UUID, f"g{DOC}",
         json.dumps(meta), DAY),
    )  # fmt: skip
    await db.save_ocr_page(DOC, 1, PAGE, "curated-sidecar")
    await db.db.commit()


@pytest.fixture
async def tooled(db, fake, monkeypatch):
    from unittest.mock import MagicMock

    await _seed(db)
    monkeypatch.setattr(config, "LLM_LAB_WRITE_ENABLED", True)
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    monkeypatch.setattr(tool, "_readme_births", {PRIMARY_TEST_UUID: {DOB}})
    monkeypatch.setattr(pre_store, "make_copy", lambda db, job: f"copy-{job}.db")
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return db, ctx


async def _wait():
    job = tool._reocr_jobs[PRIMARY_TEST_UUID]
    await asyncio.wait_for(job["task"], 10)
    return job


async def test_preview_override_reports_counts_and_the_promotion_list(tooled):
    db, ctx = tooled
    started = json.loads(await tool.curated_llm_extract_preview(ctx, [DOC], code_proposals="on"))
    assert started["overrides"]["code_proposals"] == "on"
    job = await _wait()
    rep = job["report"]
    assert rep["settings"]["code_proposals"] == "on"
    assert rep["totals"]["code_proposals"]["accepted"] == 1
    (doc,) = rep["documents"]
    assert doc["code_proposals"]["accepted"] == 1 and "list" not in doc["code_proposals"]
    assert {i["result"] for i in doc["code_proposal_list"]} >= {"accepted", "implausible"}


async def test_preview_refuses_the_override_on_a_write(tooled):
    _db, ctx = tooled
    with pytest.raises(ValueError, match="dry run"):
        await tool.curated_lab_extract(ctx, [DOC], dry_run=False, code_proposals="on")


async def test_a_write_with_the_env_on_stores_the_proposal_unverified(tooled, monkeypatch):
    db, ctx = tooled
    monkeypatch.setattr(config, "LLM_LAB_CODE_PROPOSALS", True)
    json.loads(await tool.curated_lab_extract(ctx, [DOC], dry_run=False))
    job = await _wait()
    assert job["state"] == "done", job
    async with db.db.execute(
        "SELECT code, verification, metadata_json FROM clinical_records "
        "WHERE source_document_id = ? AND deleted_at IS NULL AND extracted_by LIKE 'llm-lab%'",
        (DOC,),
    ) as cur:
        rows = {r["code"]: dict(r) for r in await cur.fetchall()}
    assert set(rows) == {"GLU", "CRP"}  # uncoded labels are still not stored
    crp = rows["CRP"]
    meta = json.loads(crp["metadata_json"])
    assert crp["verification"] == "unverified" and meta["proposed_code"] == "CRP"
    assert "code_proposed_by_model" in meta["unverified_reasons"]
    assert rows["GLU"]["verification"] == "machine"
    # the persisted write report carries counts only, never a printed label
    dumped = json.dumps(job["report"], ensure_ascii=False)
    assert "Kappa" not in dumped and "code_proposal_list" not in dumped
    assert job["report"]["documents"][0]["code_proposals"]["accepted"] == 1


def test_module_import_is_side_effect_free():
    assert llm_code_proposals.PROPOSAL_REASON == "code_proposed_by_model"
