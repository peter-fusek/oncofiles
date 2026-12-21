"""Deterministic play database of the invented demo patient (#1393).

``python -m oncofiles.demo_seed --db <path>`` writes the ``/demo`` patient
(``demo_data``) through the real database writers. Checked here: two builds
dump identically, exactly one patient and no secret-bearing rows, synthetic
values only, the read tools a builder uses return data for that patient, and
the seed imports no Drive, Files API, model or mail client.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from oncofiles import demo_data, demo_seed
from oncofiles.database import Database
from oncofiles.patient_middleware import _current_patient_id
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import documents as docs_tools
from tests.test_synthetic_fixtures import LAB_LIKE, REAL_ERA_DATE

SRC = Path(demo_seed.__file__).parent


def _build(path: Path) -> Path:
    asyncio.run(demo_seed.build(path))
    return path


def _dump(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


@pytest.fixture(scope="module")
def seeded(tmp_path_factory) -> Path:
    return _build(tmp_path_factory.mktemp("seed") / "play.db")


def _rows(path: Path, sql: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


# ── determinism ──


def test_two_builds_give_an_identical_dump(seeded, tmp_path):
    time.sleep(1.1)  # a later second, so an unpinned clock column would differ
    other = _build(tmp_path / "again.db")
    assert _dump(seeded) == _dump(other)


def test_build_refuses_an_existing_file(seeded):
    with pytest.raises(FileExistsError):
        asyncio.run(demo_seed.build(seeded))


def test_one_self_contained_file(seeded):
    assert not Path(str(seeded) + "-wal").exists()
    assert _rows(seeded, "PRAGMA journal_mode")[0][0] == "delete"


# ── one invented patient, nothing secret ──


def test_exactly_one_patient_the_invented_one(seeded):
    rows = _rows(seeded, "SELECT patient_id, slug, display_name, caregiver_email FROM patients")
    assert rows == [
        (demo_seed.SEED_PATIENT_ID, demo_seed.SEED_SLUG, demo_data.PATIENT_NAMES[0], None)
    ]
    for (table,) in _rows(
        seeded,
        "SELECT m.name FROM sqlite_master m WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite_%'",
    ):
        cols = {r[1] for r in _rows(seeded, f'PRAGMA table_info("{table}")')}
        if "patient_id" in cols:
            other = _rows(
                seeded,
                f'SELECT COUNT(*) FROM "{table}" WHERE patient_id IS NOT NULL AND patient_id != ?',
                (demo_seed.SEED_PATIENT_ID,),
            )[0][0]
            assert other == 0, table


SECRET_TABLE = re.compile(
    r"token|grant|member|public_link|oauth|inbound|session|trial|consent|credential|secret"
    r"|ingest|device_source|signal|chat_|lifecycle|account_pref|quarantine",
    re.I,
)


def test_no_rows_in_token_grant_member_link_oauth_inbound_tables(seeded):
    tables = [
        t
        for (t,) in _rows(seeded, "SELECT name FROM sqlite_master WHERE type = 'table'")
        if SECRET_TABLE.search(t) and not t.endswith(("_fts_data", "_fts_config"))
    ]
    for must in (
        "patient_tokens",
        "oauth_tokens",
        "mcp_oauth_tokens",
        "patient_members",
        "public_links",
        "inbound_addresses",
        "inbound_jobs",
        "inbound_quarantine",
        "session_revocations",
    ):
        assert must in tables
    filled = {t: n for t in tables if (n := _rows(seeded, f'SELECT COUNT(*) FROM "{t}"')[0][0])}
    assert filled == {}


def test_activity_and_prompt_logs_are_empty(seeded):
    for table in ("activity_log", "prompt_log", "dashboard_access_log", "usage_daily"):
        assert not _rows(seeded, f'SELECT 1 FROM "{table}" LIMIT 1'), table


# ── synthetic values only ──


def test_dump_passes_the_synthetic_fixture_rules(seeded):
    lines = _dump(seeded)
    assert not [ln for ln in lines if LAB_LIKE.search(ln) and REAL_ERA_DATE.search(ln)]
    # stronger than the fixture rule: no real-era date anywhere (clock instants pinned)
    assert not [ln[:80] for ln in lines if REAL_ERA_DATE.search(ln)]
    text = "\n".join(lines)
    assert "@" not in "".join(
        r[0] or "" for r in _rows(seeded, "SELECT caregiver_email FROM patients")
    )
    assert "gmail.com" not in text


def test_every_seeded_date_is_2027_or_later(seeded):
    years = set()
    for table, col in (
        ("documents", "document_date"),
        ("documents", "created_at"),
        ("clinical_records", "occurred_at"),
        ("encounters", "start_at"),
        ("procedures", "performed_at"),
        ("conditions", "asserted_at"),
        ("treatment_courses", "start_at"),
        ("medication_events", "effective_start"),
        ("exercise_prescriptions", "prescribed_date"),
    ):
        years |= {int(v[:4]) for (v,) in _rows(seeded, f"SELECT {col} FROM {table}") if v}
    assert years and min(years) >= 2027


def test_seeded_names_are_the_demo_ones(seeded):
    assert _rows(seeded, "SELECT display_name FROM practitioners") == [("MUDr. Ján Ukážkový",)]
    assert _rows(seeded, "SELECT name FROM organizations") == [(demo_data.HOSPITAL,)]
    ctx = json.loads(_rows(seeded, "SELECT context_json FROM patient_context")[0][0])
    assert ctx["name"] == demo_data.PATIENT_NAMES[0] and not ctx["date_of_birth"]


# ── the demo's own shape ──


def test_documents_keep_the_demo_ids_and_texts(seeded):
    rows = _rows(seeded, "SELECT id, document_date, category FROM documents ORDER BY id")
    show = {d["id"]: d for d in demo_data.showcase()["documents"]}
    # ids 1-12 are the web demo's; 13 exists only in the play database (#1588)
    extra = {e[0]: e for e in (*demo_data.EXTRA_DOCUMENTS, *demo_data.SEED_ONLY_DOCUMENTS)}
    assert [r[0] for r in rows] == sorted({*show, *extra}) == list(range(1, 14))
    for doc_id, day, category in rows:
        src = show.get(doc_id)
        if src is None:
            _id, want_day, _up, want_category, *_rest = extra[doc_id]
        else:
            want_day, want_category = src["date"], src["category"]
        assert (day, category) == (want_day, want_category)
    pages = dict(_rows(seeded, "SELECT document_id, extracted_text FROM document_pages"))
    assert "HGB    127    g/L    120–160" in pages[11]


def test_lab_facts_match_the_demo_series(seeded):
    """Every point of the /demo lab chart is a stored fact with the same value,
    day and verification state; the HGB / PLT of the chat script are there too."""
    stored = {
        (code, at[:10], doc): (value, verification)
        for code, at, doc, value, verification in _rows(
            seeded,
            "SELECT code, occurred_at, source_document_id, value_num, verification "
            "FROM clinical_records WHERE deleted_at IS NULL",
        )
    }
    state = {"machine": "machine", "human": "verified", "unverified": "unverified"}
    n = 0
    for series in demo_data.showcase()["series"]:
        for p in series["points"]:
            assert stored[(series["code"], p["date"], p["doc"])] == (p["value"], state[p["state"]])
            n += 1
    assert n >= 15
    assert stored[("HGB", "2027-04-13", 11)] == (127.0, "machine")
    assert stored[("PLT", "2027-04-12", 10)] == (236.0, "machine")


def test_fact_ids_are_stable_fact_identity_ids(seeded):
    ids = [r[0] for r in _rows(seeded, "SELECT fhir_id FROM clinical_records")]
    assert ids and all(ids) and len(set(ids)) == len(ids)


# ── the read tools a builder uses ──


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
async def ctx(seeded):
    db = Database(seeded)
    await db.connect()
    token = _current_patient_id.set(demo_seed.SEED_PATIENT_ID)
    yield _Ctx(db)
    _current_patient_id.reset(token)
    await db.close()


async def test_patient_overview(ctx):
    out = json.loads(await cf.patient_overview(ctx))
    assert out["latest_key_values"]
    assert {v["code"] for v in out["latest_key_values"]} >= {"HGB", "PLT"}


async def test_fact_catalog(ctx):
    out = json.loads(await cf.fact_catalog(ctx))
    codes = {r["code"] for r in out["codes"]}
    assert {"WBC", "HGB", "PLT", "CEA", "CRP"} <= codes


async def test_fact_series(ctx):
    out = json.loads(await cf.fact_series(ctx, codes=["HGB", "CEA"]))
    hgb = out["series"]["HGB"]
    values = [p["value"] for p in hgb["values"]]
    assert len(values) == 6 and hgb["latest_any"]["value"] == 127.0
    assert all(p["fact_id"] for p in hgb["values"])
    assert len(out["series"]["CEA"]["unverified"]) == 1  # the date-conflict value


async def test_timeline(ctx):
    out = json.loads(await cf.timeline(ctx))
    kinds = {r["kind"] for r in out["rows"]}
    assert {"document", "encounter", "procedure"} <= kinds


async def test_search_documents(ctx):
    out = json.loads(await docs_tools.search_documents(ctx, text="CT"))
    assert 5 in {d["id"] for d in out["documents"]}
    by_inst = json.loads(await docs_tools.search_documents(ctx, institution=demo_data.HOSPITAL))
    assert len(by_inst["documents"]) == 11


async def test_document_detail(ctx):
    out = json.loads(await cf.document_detail(ctx, document_id=11))
    assert out["document"]["id"] == 11
    assert {f["code"] for f in out["facts"]} == {"WBC", "HGB", "PLT", "CRP"}


async def test_dashboard_feed(ctx):
    out = json.loads(await cf.dashboard_feed(ctx))
    assert len(out["facts"]) == len(
        _rows(
            Path(ctx.request_context.lifespan_context["db"].path),
            "SELECT id FROM clinical_records WHERE record_type != 'imaging'",
        )
    )


# ── the fuller record of the play cell (#1588) ──


def test_seed_only_data_is_not_in_the_web_demo_payload():
    """The /api/demo-data payload is locked byte for byte: document 13 and the
    clinical rows exist only in the play database."""
    from oncofiles.server import _demo_payload

    payload = json.dumps(_demo_payload(), ensure_ascii=False)
    assert demo_data.SEED_DIAGNOSIS["text"] not in payload
    assert "Report_TreatmentPlan" not in payload
    web_ids = {row[0] for row in demo_data.EXTRA_DOCUMENTS}
    web_ids |= {d["id"] for d in demo_data.showcase()["documents"]}
    assert {row[0] for row in demo_data.SEED_ONLY_DOCUMENTS}.isdisjoint(web_ids)


def test_seeded_diagnosis_stage_course_medications(seeded):
    dx = demo_data.SEED_DIAGNOSIS
    assert _rows(
        seeded,
        "SELECT printed_text, is_primary_cancer, verification, source_document_id, evidence "
        "FROM conditions WHERE deleted_at IS NULL",
    ) == [(dx["text"], 1, "machine", 13, dx["evidence"])]
    assert _rows(seeded, "SELECT code FROM codings WHERE owner_type = 'condition'") == [
        (dx["code"],)
    ]
    assert _rows(seeded, "SELECT printed, t, n, m, evidence FROM cancer_stages") == [
        (dx["stage"], *dx["tnm"], dx["stage_evidence"])
    ]
    plan = demo_data.SEED_COURSE
    assert _rows(seeded, "SELECT regimen_printed, start_at, evidence FROM treatment_courses") == [
        (plan["regimen"], plan["start"], plan["evidence"])
    ]
    assert _rows(
        seeded,
        "SELECT ingredient_printed, route, timing_text, evidence FROM medication_events "
        "ORDER BY id",
    ) == [tuple(m) for m in demo_data.SEED_MEDICATIONS]


def test_seeded_imaging_examination_and_planned_date(seeded):
    img, ahead = demo_data.SEED_IMAGING, demo_data.SEED_PLANNED
    ((proc_id, printed, meta),) = _rows(
        seeded, "SELECT id, printed_text, metadata_json FROM procedures WHERE kind = 'imaging'"
    )
    key = json.loads(meta)["examination_key"]
    assert printed == img["exam"] and key.startswith("CT|2027-02-20|")
    ((value, code, at, rec_meta, verification),) = _rows(
        seeded,
        "SELECT value_text, code, occurred_at, metadata_json, verification "
        "FROM clinical_records WHERE record_type = 'imaging'",
    )
    rec_meta = json.loads(rec_meta)
    assert (value, code, at, verification) == (
        img["conclusion"], "IMAGING_CONCLUSION", img["day"], "machine"
    )  # fmt: skip
    assert rec_meta["examination_key"] == key and rec_meta["imaging_procedure_id"] == proc_id
    assert _rows(
        seeded,
        "SELECT start_at, kind, title, source_document_id, evidence FROM encounters "
        "WHERE status = 'planned'",
    ) == [(ahead["day"], ahead["kind"], ahead["title"], 13, ahead["evidence"])]
    assert ahead["day"] > demo_data.DEMO_TODAY > "2027-04-13"  # ahead of the pinned today


def test_every_seeded_evidence_is_printed_on_its_page(seeded):
    pages = dict(_rows(seeded, "SELECT document_id, extracted_text FROM document_pages"))
    checked = 0
    for table in (
        "conditions", "cancer_stages", "treatment_courses", "medication_events", "procedures",
        "encounters",
    ):  # fmt: skip
        for doc_id, evidence in _rows(
            seeded,
            f"SELECT source_document_id, evidence FROM {table} WHERE evidence IS NOT NULL",  # noqa: S608
        ):
            assert evidence in pages[doc_id], (table, evidence)
            checked += 1
    assert checked >= 7


async def test_overview_and_imaging_tools_are_non_empty(ctx):
    overview = json.loads(await cf.patient_overview(ctx))
    assert overview["diagnoses_and_markers"] and overview["upcoming"]
    imaging = json.loads(await cf.imaging_overview(ctx))
    assert imaging["examinations"][0]["conclusion"]


# ── no client is imported ──

FORBIDDEN = (
    "googleapiclient",
    "google.oauth2",
    "google.auth",
    "httplib2",
    "anthropic",
    "httpx",
    "requests",
    "smtplib",
    "oncofiles.gdrive_client",
    "oncofiles.gmail_client",
    "oncofiles.calendar_client",
    "oncofiles.google_service",
    "oncofiles.files_api",
    "oncofiles.enhance",
    "oncofiles.mailer",
    "oncofiles.server",
    "oncofiles.oauth",
    "oncofiles.curated.llm",
    "oncofiles.curated.drive_ops",
    "oncofiles.tools",
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            names.add(base)
            names |= {f"{base}.{a.name}" for a in node.names}
    return names


@pytest.mark.parametrize("module", ["demo_seed.py", "demo_data.py"])
def test_seed_modules_import_no_client(module):
    bad = {
        n for n in _imports(SRC / module) if any(n == f or n.startswith(f + ".") for f in FORBIDDEN)
    }
    assert bad == set()


def test_demo_data_is_standard_library_only():
    assert {n.split(".")[0] for n in _imports(SRC / "demo_data.py")} <= {"__future__"}


def test_importing_the_seed_loads_no_client():
    """Transitively too: a fresh interpreter that imports the seed has none loaded."""
    code = (
        "import sys, json, oncofiles.demo_seed\n"
        f"bad = {list(FORBIDDEN)!r}\n"
        "print(json.dumps(sorted(m for m in sys.modules "
        "if any(m == b or m.startswith(b + '.') for b in bad))))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


async def test_replace_builds_again_onto_the_same_path(tmp_path):
    """#1411 review: the play cell builds the DB at every start; --replace
    gives the same content again (the .dump, as the determinism test: the raw
    SQLite file header may differ between builds) and leaves no build or WAL
    file behind."""
    from oncofiles import demo_seed

    target = tmp_path / "play.db"
    await demo_seed.build_replacing(target)
    first = _dump(target)
    await demo_seed.build_replacing(target)
    assert _dump(target) == first
    assert sorted(p.name for p in tmp_path.iterdir()) == ["play.db"]  # no build or WAL file left
