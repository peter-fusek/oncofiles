"""Automatic post-filing extraction (#1137, maintainer decision 2026-12-04).

Newly indexed curated documents get the LLM lab extraction (lab-bearing
categories) and the clinical extraction automatically, through the manual
tools' write jobs, behind ``AUTO_EXTRACT_ENABLED`` (default off).

Synthetic data only: invented labels, values and dates (2031+); the local
model is always mocked; the pre-store copy is faked (in-memory test DB).
"""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from oncofiles import auto_extract_loop as ax
from oncofiles import config, llm_usage, pre_store
from oncofiles.curated import llm
from oncofiles.curated import llm_extract_clinical as lx
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID

SRC = Path(__file__).resolve().parents[1] / "src" / "oncofiles"
BOB_UUID = "00000000-0000-4000-8000-000000000002"
DOB = "2031-01-02"  # invented
DAY = "2031-06-14"
SINCE = "2031-03-01"
FMT = "%Y-%m-%dT%H:%M:%SZ"
INDEXED = "2031-03-05T10:00:00Z"  # first index of the mirror rows (after SINCE)
DOC_LAB = 11371  # a lab sheet: lab stage only
DOC_REPORT = DOC_LAB + 1  # a report: lab + clinical
DOC_OLD = DOC_LAB + 2  # indexed before SINCE: never touched
DOC_RAW = DOC_LAB + 3  # opted out of extraction
DOC_BOB = DOC_LAB + 4  # another patient

PAGE = "\n".join(
    [
        "Laboratórny nález",
        "Dátum odberu: 14.6.2031",
        "S-ALT 0,4537 0,10-0,60 µkat/l",
        "S-GLU 5,6194 mmol/l",
    ]
)
ROWS = [
    ("S-ALT", "0,4537", "µkat/l", "0,10-0,60", "S-ALT 0,4537 0,10-0,60 µkat/l"),
    ("S-GLU", "5,6194", "mmol/l", None, "S-GLU 5,6194 mmol/l"),
]
PRINTED = ["0,4537", "0.4537", "5,6194", "5.6194", "S-ALT", "S-GLU", "µkat", "odberu"]


def _lab_answer() -> str:
    return json.dumps({"facts": [
        {"label_as_printed": label, "value": v, "comparator": None, "unit_as_printed": u,
         "ref_range_as_printed": r, "flag_as_printed": None, "date_as_printed": "14.6.2031",
         "date_role": "sample", "date_evidence": "Dátum odberu: 14.6.2031", "evidence": ev}
        for label, v, u, r, ev in ROWS
    ]}, ensure_ascii=False)  # fmt: skip


def _make_chat(calls: list):
    def chat(system, user, info=None, **kw):
        calls.append("clinical" if system in lx.SYSTEM_PROMPTS.values() else "lab")
        if info is not None:
            info["finish_reason"] = "stop"
        if system in lx.SYSTEM_PROMPTS.values():  # an empty clinical answer
            profile = next(p for p, s in lx.SYSTEM_PROMPTS.items() if s == system)
            return json.dumps({k: [] for k in lx.PROFILE_KINDS[profile]})
        return _lab_answer()

    return chat


async def _doc(db, doc_id, pid, category, *, indexed=INDEXED, extra=None):
    meta = {"ocr_engine": "qwen-local", "curated": {"sidecar_id": f"s{doc_id}"}, **(extra or {})}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'application/pdf', 1, ?, ?, ?, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", category, pid,
         f"g{doc_id}", json.dumps(meta), DAY, indexed),
    )  # fmt: skip
    await db.save_ocr_page(doc_id, 1, PAGE, "curated-sidecar")
    await db.db.commit()


@pytest.fixture
async def seeded(db):
    await db.db.execute(
        "INSERT OR IGNORE INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (BOB_UUID, "bob-test", "Bob Test"),
    )
    await db.db.commit()
    for pid in (PRIMARY_TEST_UUID, BOB_UUID):
        await db.set_curated_nightly(patient_id=pid, enabled=True, updated_by="test")
    await _doc(db, DOC_LAB, PRIMARY_TEST_UUID, "labs")
    await _doc(db, DOC_REPORT, PRIMARY_TEST_UUID, "report")
    await _doc(db, DOC_OLD, PRIMARY_TEST_UUID, "labs", indexed="2031-01-05T10:00:00Z")
    await _doc(db, DOC_RAW, PRIMARY_TEST_UUID, "report", extra={"exclude_extract": True})
    await _doc(db, DOC_BOB, BOB_UUID, "labs")
    return db


@pytest.fixture
def env(monkeypatch):
    """The stage switched on for documents indexed since SINCE; model mocked."""
    for k in ("AUTO_EXTRACT_ENABLED", "AUTO_EXTRACT_SINCE", "AUTO_EXTRACT_PATIENTS",
              "AUTO_EXTRACT_PARALLEL_DOCS"):  # fmt: skip
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AUTO_EXTRACT_ENABLED", "true")
    monkeypatch.setenv("AUTO_EXTRACT_SINCE", SINCE)
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(config, "LLM_LAB_WRITE_ENABLED", False)  # the manual gate stays off
    calls: list = []
    monkeypatch.setattr(llm, "chat", _make_chat(calls))
    monkeypatch.setattr(tool, "_reocr_jobs", {})
    monkeypatch.setattr(tool, "_auto_no_dob", {})
    monkeypatch.setattr(tool, "_readme_births", {PRIMARY_TEST_UUID: {DOB}, BOB_UUID: {DOB}})
    copies: list[str] = []

    def fake_copy(db, job):
        copies.append(job)
        return f"oncofiles-copy-{len(copies)}-{job}.db"

    monkeypatch.setattr(pre_store, "make_copy", fake_copy)
    ax._reset_for_tests()
    return {"calls": calls, "copies": copies}


async def _all(db, table, where="1=1", params=()):
    async with db.db.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY id", params) as cur:  # noqa: S608
        return [dict(r) for r in await cur.fetchall()]


async def _states(db):
    rows = await _all(db, "auto_extract_state")
    return {(r["document_id"], r["stage"]): r for r in rows}


# ── off by default ──────────────────────────────────────────────────────


def test_every_flag_defaults_off(monkeypatch):
    for k in ("AUTO_EXTRACT_ENABLED", "AUTO_EXTRACT_SINCE", "AUTO_EXTRACT_PATIENTS",
              "AUTO_EXTRACT_PARALLEL_DOCS"):  # fmt: skip
        monkeypatch.delenv(k, raising=False)
    cfg = ax.settings()
    assert cfg == ax.Settings(enabled=False, since=None, patients=(), parallel_docs=1)
    monkeypatch.setenv("AUTO_EXTRACT_ENABLED", "yes")  # only the exact "true" turns it on
    assert ax.settings().enabled is False
    monkeypatch.setenv("AUTO_EXTRACT_PARALLEL_DOCS", "9")
    assert ax.settings().parallel_docs == 3


async def test_off_the_pass_reads_and_writes_nothing(seeded, env, monkeypatch):
    monkeypatch.delenv("AUTO_EXTRACT_ENABLED")
    out = await tool.auto_extract_pass(seeded)
    assert dict(out) == {"disabled": 1}
    assert env["calls"] == [] and env["copies"] == []
    assert await _all(seeded, "auto_extract_state") == []


async def test_without_since_nothing_runs(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_SINCE", "not-a-date")
    out = await tool.auto_extract_pass(seeded)
    assert dict(out) == {"since_missing": 1}
    assert env["calls"] == [] and env["copies"] == []


def test_since_is_normalised_to_utc():
    midnight = datetime.fromisoformat(SINCE).replace(tzinfo=UTC).strftime(FMT)
    assert ax.parse_since(SINCE) == midnight
    assert ax.parse_since("2031-03-01T12:30:00+02:00") == "2031-03-01T10:30:00Z"
    assert ax.parse_since("2031-03-01T12:30:00Z") == "2031-03-01T12:30:00Z"
    assert ax.parse_since("") is None and ax.parse_since("soon") is None


# ── one pass ────────────────────────────────────────────────────────────


async def test_a_pass_writes_lab_and_clinical_through_the_write_jobs(seeded, env):
    db = seeded
    out = await tool.auto_extract_pass(db)
    states = await _states(db)
    assert states[(DOC_LAB, "lab")]["state"] == "done"
    assert (DOC_LAB, "clinical") not in states  # a lab sheet gets no clinical request
    assert states[(DOC_REPORT, "lab")]["state"] == "done"
    assert states[(DOC_REPORT, "clinical")]["state"] == "done"
    assert states[(DOC_REPORT, "clinical")]["extractor_version"] == lx.EXTRACTOR_VERSION
    assert states[(DOC_RAW, "clinical")]["state"] == "skipped"
    assert states[(DOC_RAW, "clinical")]["result_code"] == "raw_genotype_excluded"
    assert not any(doc == DOC_OLD for doc, _ in states)  # indexed before SINCE
    assert env["copies"] == ["auto"]  # one verified copy before the pass wrote anything
    # LLM lab facts stored with the verifier's label, never "verified"
    labs = await _all(db, "clinical_records", "extracted_by LIKE 'llm-lab%'")
    assert {r["source_document_id"] for r in labs} >= {DOC_LAB, DOC_REPORT}
    assert {r["verification"] for r in labs} <= {"machine", "unverified"}
    assert out["candidates"] >= 3 and out["deferred_no_birth_date"] == 0
    # the audit: one row per job, tagged auto, counts only
    audit = await _all(db, "activity_log", "tool_name IN ('curated_lab_extract', "
                       "'curated_clinical_extract')")  # fmt: skip
    assert audit and all("auto" in json.loads(r["tags"]) for r in audit)
    dumped = json.dumps([audit, dict(out), await _all(db, "auto_extract_state")],
                        ensure_ascii=False, default=str)  # fmt: skip
    # whole tokens only: a measured duration such as 0.45371… must not count
    # as the printed value 0.4537 (flaky in CI)
    leaked = [
        p for p in PRINTED
        if re.search(r"(?<![\w.,])" + re.escape(p) + r"(?![\w])", dumped)
    ]  # fmt: skip
    assert not leaked


async def test_a_second_pass_finds_nothing_to_do(seeded, env):
    await tool.auto_extract_pass(seeded)
    env["calls"].clear()
    env["copies"].clear()
    out = await tool.auto_extract_pass(seeded)
    assert env["calls"] == [] and env["copies"] == []
    assert out.get("documents", 0) == 0


async def test_the_allowlist_restricts_the_patients(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    await tool.auto_extract_pass(seeded)
    states = await _states(seeded)
    assert {doc for doc, _ in states} == {DOC_BOB}


async def test_over_the_daily_calls_a_patient_waits_and_the_others_run(seeded, env, monkeypatch):
    """One record with a very long document never takes the shared model for
    the whole day; its documents are due again the next day, no attempt lost."""
    monkeypatch.setenv("AUTO_EXTRACT_DAILY_CALLS", "5")
    llm_usage._reset_for_tests()
    day = [llm_usage._day()]
    monkeypatch.setattr(llm_usage, "_day", lambda: day[0])

    def use(n: int) -> None:
        with llm_usage.patient_scope(PRIMARY_TEST_UUID):
            for _ in range(n):
                llm_usage.record(model="mock-model", caller="extract_lab", lane="background")

    use(3)
    await llm_usage.flush(seeded)  # three in the table, two still in memory
    use(2)
    out = await tool.auto_extract_pass(seeded)
    assert out["deferred_daily_call_budget"] == 1 and ax.summarize(out)["deferred"] == 1
    assert {doc for doc, _stage in await _states(seeded)} == {DOC_BOB}

    day[0] = "2031-07-01"  # the next day
    await tool.auto_extract_pass(seeded)
    assert DOC_LAB in {doc for doc, _stage in await _states(seeded)}
    llm_usage._reset_for_tests()


async def test_a_patient_over_the_calls_never_fills_the_candidate_list(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_DAILY_CALLS", "1")
    llm_usage._reset_for_tests()
    with llm_usage.patient_scope(PRIMARY_TEST_UUID):
        llm_usage.record(model="mock-model", caller="extract_clinical", lane="background")
    real = type(seeded).auto_extract_candidates

    async def one_row(self, **kw):
        return await real(self, **{**kw, "limit": 1})

    monkeypatch.setattr(type(seeded), "auto_extract_candidates", one_row)
    await tool.auto_extract_pass(seeded)
    assert {doc for doc, _stage in await _states(seeded)} == {DOC_BOB}
    llm_usage._reset_for_tests()


async def test_the_budget_is_asked_again_before_every_job(seeded, env, monkeypatch):
    """Every job here spends six calls. Below half of the day a job takes all
    due documents, past half one, and with the calls used up none starts."""
    llm_usage._reset_for_tests()
    await seeded.set_curated_nightly(patient_id=BOB_UUID, enabled=False, updated_by="test")
    real = tool._auto_job
    jobs: list[tuple[str, int]] = []
    spend = 6

    async def spending(db, pid, docs, stage, **kw):
        jobs.append((stage, len(docs)))
        out = await real(db, pid, docs, stage, **kw)
        with llm_usage.patient_scope(pid):
            for _ in range(spend):
                llm_usage.record(model="mock-model", caller="extract_lab", lane="background")
        return out

    monkeypatch.setattr(tool, "_auto_job", spending)
    monkeypatch.setenv("AUTO_EXTRACT_DAILY_CALLS", str(spend))
    out = await tool.auto_extract_pass(seeded)
    ((stage, documents),) = jobs
    assert stage == "lab" and documents > 1
    assert out["deferred_daily_call_budget"] == 1
    assert {stage for _doc, stage in await _states(seeded)} == {"lab"}

    monkeypatch.setenv("AUTO_EXTRACT_DAILY_CALLS", str(spend * 2))
    await tool.auto_extract_pass(seeded)
    assert jobs[1:] == [("clinical", 1)]
    llm_usage._reset_for_tests()


async def test_the_daily_calls_are_shared_by_the_records_of_one_account(seeded, env, monkeypatch):
    for pid in (PRIMARY_TEST_UUID, BOB_UUID):
        await seeded.db.execute(
            "INSERT INTO patient_consents (patient_id, consent_version, caller_email_hash, "
            "is_admin) VALUES (?, 'test', 'account-a', 0)",
            (pid,),
        )
    await seeded.db.commit()
    llm_usage._reset_for_tests()
    monkeypatch.setenv("AUTO_EXTRACT_DAILY_CALLS", "4")
    with llm_usage.patient_scope(PRIMARY_TEST_UUID):
        for _ in range(8):
            llm_usage.record(model="mock-model", caller="extract_lab", lane="background")
    out = await tool.auto_extract_pass(seeded)
    assert out["deferred_daily_call_budget"] == 2 and await _states(seeded) == {}
    llm_usage._reset_for_tests()


@pytest.mark.parametrize(("raw", "budget"), [("", 1500), ("0", 0), ("80", 80), ("-1", 1500)])
def test_daily_call_budget_reads_the_env(monkeypatch, raw, budget):
    monkeypatch.setenv("AUTO_EXTRACT_DAILY_CALLS", raw)
    assert ax.daily_call_budget() == budget


async def test_an_unenrolled_patient_is_never_touched(seeded, env):
    await seeded.set_curated_nightly(patient_id=BOB_UUID, enabled=False, updated_by="test")
    await tool.auto_extract_pass(seeded)
    assert DOC_BOB not in {doc for doc, _ in await _states(seeded)}


async def test_a_busy_patient_waits_and_nothing_is_written(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    async with tool.patient_lock(BOB_UUID):
        out = await tool.auto_extract_pass(seeded)
    assert out["deferred_patient_busy"] == 1
    assert env["calls"] == [] and env["copies"] == []
    assert await _all(seeded, "auto_extract_state") == []


async def test_settled_inbox_work_goes_first(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    st = tool._stats(BOB_UUID)
    try:
        st.pending_inbox_count, st.parked_count = 2, 0
        out = await tool.auto_extract_pass(seeded)
        assert out["deferred_curated_pending"] == 1 and env["calls"] == []
        st.parked_count = 2  # parked items wait for a human: they never block extraction
        await tool.auto_extract_pass(seeded)
        assert env["calls"]
    finally:
        tool._probe_stats.pop(BOB_UUID, None)


async def test_no_birth_date_means_no_write(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")
    monkeypatch.setattr(tool, "_readme_births", {BOB_UUID: set()})

    async def none(db, pid):
        return set()

    monkeypatch.setattr(tool, "_all_birth_dates", none)
    out = await tool.auto_extract_pass(seeded)
    assert out["deferred_no_birth_date"] == 1
    assert env["calls"] == [] and env["copies"] == []
    assert await _all(seeded, "auto_extract_state") == []


async def test_a_failed_pre_store_copy_writes_nothing(seeded, env, monkeypatch):
    def broken(db, job):
        raise pre_store.PreStoreError("no local database file to copy")

    monkeypatch.setattr(pre_store, "make_copy", broken)
    out = await tool.auto_extract_pass(seeded)
    assert out["pre_store_failed"] == 1
    assert env["calls"] == []
    assert await _all(seeded, "auto_extract_state") == []
    assert await _all(seeded, "clinical_records", "extracted_by LIKE 'llm-%'") == []


async def test_a_failure_is_retried_later_with_a_backoff(seeded, env, monkeypatch):
    monkeypatch.setenv("AUTO_EXTRACT_PATIENTS", "bob-test")

    def broken(system, user, info=None, **kw):
        env["calls"].append("broken")
        raise llm.LocalLLMError("model down")

    monkeypatch.setattr(llm, "chat", broken)
    await tool.auto_extract_pass(seeded)
    row = (await _states(seeded))[(DOC_BOB, "lab")]
    assert row["state"] == "failed" and row["attempts"] == 1
    assert row["next_attempt_at"] > datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    env["calls"].clear()
    await tool.auto_extract_pass(seeded)  # not due yet: no model call
    assert env["calls"] == []


def test_backoff_doubles_and_is_capped():
    now = datetime.fromisoformat(DAY).replace(tzinfo=UTC)
    assert ax.next_attempt_at(0, now) == (now + timedelta(minutes=30)).strftime(FMT)
    assert ax.next_attempt_at(1, now) == (now + timedelta(hours=1)).strftime(FMT)
    assert ax.next_attempt_at(20, now) == (now + timedelta(days=1)).strftime(FMT)


async def test_the_manual_lab_tool_keeps_its_own_gate(seeded, env):
    from unittest.mock import MagicMock

    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": seeded}
    out = json.loads(await tool.curated_lab_extract(ctx, [DOC_LAB], dry_run=False))
    assert out["switch"] == "LLM_LAB_WRITE_ENABLED"  # AUTO_EXTRACT does not open the tool


async def test_an_automatic_lab_job_is_refused_while_the_stage_is_off(seeded, env, monkeypatch):
    monkeypatch.delenv("AUTO_EXTRACT_ENABLED")
    tool._reocr_jobs[PRIMARY_TEST_UUID] = {"state": "running", "kind": "auto_lab"}
    docs = await seeded.curated_reocr_candidates(patient_id=PRIMARY_TEST_UUID)
    await tool._lab_job(seeded, PRIMARY_TEST_UUID, docs, write=True, auto=True)
    assert tool._reocr_jobs[PRIMARY_TEST_UUID]["error"] == "write_disabled"
    assert env["calls"] == []


async def test_an_automatic_job_counts_as_write_capable_work(seeded, env):
    tool._reocr_jobs[PRIMARY_TEST_UUID] = {"state": "running", "kind": "auto_clinical"}
    assert tool.run_active() is True  # CI deploys wait
    assert tool.run_block_reason(PRIMARY_TEST_UUID) == "auto_clinical_in_progress"


# ── new users first ─────────────────────────────────────────────────────


def _row(pid, doc, created=SINCE):
    return {"patient_id": pid, "document_id": doc, "category": "labs",
            "patient_created_at": created}  # fmt: skip


def test_plan_puts_new_users_first_and_cuts_the_pass():
    now = datetime.fromisoformat(DAY).replace(tzinfo=UTC)
    old_a, old_b, new, onb = "pa", "pb", "pn", "po"
    fresh = (now - timedelta(days=2)).strftime(FMT)
    ids = iter(range(DOC_LAB + 40, DOC_LAB + 60))  # ascending, invented
    aa, ab, ba, na, oa, ob = (next(ids) for _ in "abcdef")
    rows = [_row(old_a, aa), _row(old_a, ab), _row(old_b, ba),
            _row(new, na, created=fresh), _row(onb, oa), _row(onb, ob)]  # fmt: skip
    out = ax.plan(rows, now=now, active_onboarding=onb, batch=10, chunk=3)
    assert [pid for pid, _ in out] == [onb, new, old_a, old_b]
    assert [d["document_id"] for d in out[0][1]] == [oa, ob]
    cut = ax.plan(rows, now=now, active_onboarding=onb, batch=3, chunk=2)
    assert [(pid, [d["document_id"] for d in docs]) for pid, docs in cut] == [
        (onb, [oa, ob]), (new, [na])]  # fmt: skip
    queued = ax.plan(rows, now=now, onboarding={old_b}, batch=10)
    assert [pid for pid, _ in queued][0] in (old_b, new)  # both new, oldest document first
    assert [pid for pid, _ in queued][:2] == [old_b, new]


def test_stage_applicability_by_category():
    assert ax.stages_for("labs") == ("lab",)
    assert ax.stages_for("report") == ("lab", "clinical")
    assert ax.stages_for("imaging") == ("clinical",)
    assert ax.stages_for("reference") == ()


# ── the loop is wired like every #999 loop ──────────────────────────────


def test_the_loop_is_a_registered_background_loop():
    from oncofiles import scheduled_jobs

    assert ax.JOB_ID in scheduled_jobs.BACKGROUND_LOOP_JOBS
    assert ax.JOB_ID in scheduled_jobs.CATALOGUE
    assert scheduled_jobs.background_loop_state(ax.JOB_ID)["schedule"] == "every 2 min"
    server = (SRC / "server.py").read_text(encoding="utf-8")
    assert 'local_only_task("auto_extract", auto_extract_loop)' in server


def test_the_stored_extractor_version_is_never_compared():
    """A version bump never re-extracts by itself: the persisted version is
    only written (no comparison anywhere in the stage)."""
    for rel in ("auto_extract_loop.py", "database/_auto_extract.py"):
        tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                assert "version" not in ast.unparse(node), rel
