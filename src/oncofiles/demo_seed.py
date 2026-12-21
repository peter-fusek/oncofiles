"""Deterministic play database of the invented demo patient (#1393, epic #1386).

``python -m oncofiles.demo_seed --db <path>`` builds a FRESH SQLite file (every
migration) that holds exactly one invented patient: the one ``/demo`` shows
(``demo_data``: Jana Testová at Nemocnica Príkladov, every value and date made
up, dates in 2027). It is written through the real database writers
(``update_patient``, ``insert_document``, ``save_ocr_page``,
``replace_document_facts``, ``verify_fact``, ``upsert_encounter``,
``set_document_entities``, ``insert_procedure``,
``insert_exercise_prescription``, ``patient_context.save_to_db``, and for the
play cell's fuller record, #1588: ``insert_condition``, ``add_coding``,
``insert_cancer_stage``, ``insert_treatment_course``,
``insert_medication_event``, ``insert_extracted_record``,
``insert_planned_encounter``); lab facts
are built by the rule parsers' own item builder (``facts_rules._fact``) from
the printed lines of the invented pages, so codes, canonical values and flags
are what the indexer would store.

No model call, no network, no Drive, no mail and no secret: this module imports
only the database layer, the models, the rule vocabulary and the plain demo
data (AST lock and import check in ``tests/test_1393_demo_seed.py``).

Deterministic: two builds give an identical ``.dump``. The patient id is fixed,
fact ids come from ``fact_identity`` (stable by construction), and after the
writers ran every instant a writer took from the clock is pinned to
``SEED_INSTANT`` (a fixed 2027 time) and every random UUID (procedure,
provenance, exercise, condition, stage, course, medication and imaging-fact
``fhir_id``, the planned encounter's key) is replaced by a UUIDv5 of its table
and row id (``_pin``). Documents keep their invented upload time as ``created_at``.

Not seeded, because no real writer exists for it outside a secret or a
running server: the inbox file (an in-memory probe snapshot), the saved chat
conversations and trace (encrypted with a key from a secret), members, public
links, the inbound address, quarantine items, Apple Health state and the
activity log. Token, grant, member, link, OAuth and inbound tables stay empty.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sqlite3
import uuid
from datetime import date, timedelta
from pathlib import Path

from oncofiles import demo_data, patient_context
from oncofiles.curated import imaging_exam
from oncofiles.curated.facts_rules import Vocabulary, _fact
from oncofiles.database import Database
from oncofiles.models import (
    CancerStage,
    Coding,
    Condition,
    Document,
    DocumentCategory,
    ExercisePrescription,
    MedicationEvent,
    Procedure,
    TreatmentCourse,
)

# the id migration 035 gives the bootstrap row, see ``_adopt_bootstrap_patient``
SEED_PATIENT_ID = "00000000-0000-4000-8000-000000000001"
SEED_SLUG = "jana-testova"
SEED_INSTANT = "2027-04-14T09:00:00Z"  # every clock-taken instant is pinned here
SEED_AGENT = "demo_seed"
# columns the writers (or a column DEFAULT) fill from the clock
CLOCK_COLUMNS = frozenset(
    {"created_at", "updated_at", "last_updated", "applied_at", "changed_at", "recorded_at"}
)
EXTRACTED_BY = "demo-seed-v1"
_UUID_NAMESPACE = uuid.UUID("6f1c2a52-1393-5d5e-9e1d-0000000d3e00")
ORG_CODE = "NemPrikladov"
MKCH10_SYSTEM = "urn:oid:1.3.158.00165387.100.10.25"  # as curated.clinical_store stores it
# tables whose rows get a random ``fhir_id`` from their writer (pinned by ``_pin``)
_UUID_TABLES = (
    "procedures",
    "provenance",
    "exercise_prescriptions",
    "devices",
    "conditions",
    "cancer_stages",
    "treatment_courses",
    "medication_events",
)

_SAMPLED = re.compile(r"Odber:\s*(\d{2})\.(\d{2})\.(\d{4})\s+(\d{1,2}:\d{2})")
_FROM_SAMPLE = re.compile(r"Výsledok z odberu\s*(\d{2})\.(\d{2})\.(\d{4})")
_RANGE = re.compile(r"^\s*(-?[\d,.]+)\s*[–-]\s*(-?[\d,.]+)\s*$")
_BOUND = re.compile(r"^\s*([<>])\s*([\d,.]+)\s*$")

# demo verification state -> stored state (a person's check goes through verify_fact)
_STATE = {"machine": "machine", "human": "verified", "unverified": "unverified"}
_MIME = {".pdf": "application/pdf", ".jpg": "image/jpeg"}

# (document id, start, kind, title): the visits the invented documents describe
_ENCOUNTERS = [
    (7, "2027-01-24", "hospitalization", "Hospitalizácia – chirurgická klinika"),
    (6, "2027-04-02", "visit", "Kontrola – onkologická ambulancia"),
    (12, "2027-04-09", "visit", "Kontrola – onkologická ambulancia"),
]
_DOCTOR = ("Ukazkovy", "MUDr. Ján Ukážkový")  # invented, printed on the demo pages


def _num(text: str) -> float | None:
    try:
        return float(text.strip().replace(",", "."))
    except ValueError:
        return None


def _ref(text: str) -> tuple[float | None, float | None, str | None]:
    if m := _RANGE.match(text):
        return _num(m.group(1)), _num(m.group(2)), None
    if m := _BOUND.match(text):
        bound = _num(m.group(2))
        return (bound, None, text.strip()) if m.group(1) == ">" else (None, bound, text.strip())
    return None, None, (text.strip() or None)


def _documents() -> list[dict]:
    """Every invented document (ids 1–12) as one shape, in id order."""
    show = demo_data.showcase()
    states: dict[int, dict[str, str]] = {
        n: {code: state for code, (_v, state) in values.items()}
        for n, (_r, _s, _t, values, _c) in enumerate(demo_data.LAB_REPORTS, 1)
    }
    docs = []
    for d in show["documents"]:
        docs.append(
            {
                "id": d["id"],
                "date": d["date"],
                "category": d["category"],
                "filename": d["filename"],
                "uploaded_at": None,
                "description": d["title_sk"],
                "title": d["title_sk"],
                "pages": [sk for sk, _en in demo_data.page_texts(d)],
                "named": True,
                "states": states.get(d["id"], {}),
            }
        )
    for row in (*demo_data.EXTRA_DOCUMENTS, *demo_data.SEED_ONLY_DOCUMENTS):
        doc_id, doc_date, up, cat, name, _en, s_sk, _s_en, pages, named, _f, _a = row
        docs.append(
            {
                "id": doc_id,
                "date": doc_date,
                "category": cat,
                "filename": name,
                "uploaded_at": up,
                "description": s_sk or None,
                "title": s_sk or None,
                "pages": [sk for sk, _en in pages],
                "named": named,
                "states": {},
            }
        )
    docs.sort(key=lambda d: d["id"])
    return docs


def _uploaded_at(doc: dict) -> str:
    """The invented upload instant (the same rule ``demo_dashboard`` shows)."""
    if doc["uploaded_at"]:
        return doc["uploaded_at"] + "Z"
    day = date.fromisoformat(doc["date"]) + timedelta(days=1)
    return f"{day.isoformat()}{demo_data.SHOWCASE_UPLOADED.get(doc['id'], 'T09:00:00')}Z"


def lab_facts(doc: dict, vocab: Vocabulary) -> list[dict]:
    """The printed lab results of one invented page, built by the rule parsers'
    item builder. Rows without a known code or a numeric value are skipped."""
    facts: list[dict] = []
    for page_no, text in enumerate(doc["pages"], 1):
        when = None
        quoted_sample = None
        for line in text.splitlines():
            if m := _SAMPLED.search(line):
                when = f"{m.group(3)}-{m.group(2)}-{m.group(1)}T{m.group(4).zfill(5)}"
                continue
            if m := _FROM_SAMPLE.search(line):
                quoted_sample = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
                continue
            cells = [c.strip() for c in line.split("    ")]
            if len(cells) != 4 or vocab.match(cells[0]) is None or _num(cells[1]) is None:
                continue
            lo, hi, ref_text = _ref(cells[3])
            code_when = when
            state = doc["states"].get(cells[0], "machine")
            if quoted_sample and cells[0] == "CEA":
                code_when = quoted_sample  # "Výsledok z odberu …": its own sample day
            fact = _fact(
                vocab,
                label=cells[0],
                abbr=None,
                raw_value=cells[1],
                unit=cells[2] or None,
                lo=lo,
                hi=hi,
                ref_text=ref_text,
                arrow=None,
                when=code_when,
                page=page_no,
                evidence=line,
                unreliable=False,
            )
            if fact is None or not fact.get("code"):
                continue
            if _STATE.get(state) == "unverified":
                fact["verification"] = "unverified"
                fact["metadata"] = {
                    **(fact.get("metadata") or {}),
                    "unverified_reasons": ["date_conflict"],
                }
            fact["_verify"] = _STATE.get(state) == "verified"
            facts.append(fact)
    return facts


async def _pin(db: Database) -> None:
    """Replace every clock-taken instant and every random UUID by fixed values.

    The clock columns are pinned by NAME (``CLOCK_COLUMNS``), never by matching
    today's date, so an invented date can never be overwritten. A writer that
    starts taking the clock into another column shows up as a dump difference
    in ``test_two_builds_give_an_identical_dump``."""
    conn = db.db
    async with conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ) as cur:
        tables = [r[0] for r in await cur.fetchall()]
    for table in tables:
        async with conn.execute(f'PRAGMA table_info("{table}")') as cur:
            columns = [r[1] for r in await cur.fetchall()]
        for column in columns:
            if column not in CLOCK_COLUMNS:
                continue
            await conn.execute(
                f'UPDATE "{table}" SET "{column}" = CASE '
                f"WHEN \"{column}\" LIKE '%Z' THEN ? "
                f"WHEN \"{column}\" LIKE '%T%' THEN ? ELSE ? END "
                f'WHERE "{column}" IS NOT NULL',
                (SEED_INSTANT, SEED_INSTANT[:-1], SEED_INSTANT[:-1].replace("T", " ")),
            )
    for table in _UUID_TABLES:
        async with conn.execute(f'SELECT id FROM "{table}" ORDER BY id') as cur:
            ids = [r[0] for r in await cur.fetchall()]
        for row_id in ids:
            await conn.execute(
                f'UPDATE "{table}" SET fhir_id = ? WHERE id = ?',
                (str(uuid.uuid5(_UUID_NAMESPACE, f"{table}:{row_id}")), row_id),
            )
    # imaging rows written by ``insert_extracted_record`` (a random fhir_id; the
    # lab facts keep their stable ``fact_identity`` ids) and the planned
    # encounter's natural key (it ends with a random UUID)
    async with conn.execute(
        "SELECT id FROM clinical_records WHERE record_type = 'imaging' ORDER BY id"
    ) as cur:
        ids = [r[0] for r in await cur.fetchall()]
    for row_id in ids:
        await conn.execute(
            "UPDATE clinical_records SET fhir_id = ? WHERE id = ?",
            (str(uuid.uuid5(_UUID_NAMESPACE, f"clinical_records:{row_id}")), row_id),
        )
    async with conn.execute(
        "SELECT id, start_at, kind FROM encounters WHERE status = 'planned' ORDER BY id"
    ) as cur:
        planned = [tuple(r) for r in await cur.fetchall()]
    for row_id, start_at, kind in planned:
        key = uuid.uuid5(_UUID_NAMESPACE, f"encounters:{row_id}")
        await conn.execute(
            "UPDATE encounters SET natural_key = ? WHERE id = ?",
            (f"planned|{start_at}|{kind}|{key}", row_id),
        )
    await conn.commit()


async def _adopt_bootstrap_patient(db: Database) -> None:
    """The migrations leave one legacy bootstrap patient row in every fresh
    database (migration 028 and later updates). A play database must hold the
    invented patient only, and nothing may be deleted, so that row becomes the
    demo patient: every identifying column is overwritten, nothing else of it
    is kept. Refused unless the database holds exactly that one row and no
    document (a fresh, migrated file)."""
    async with db.db.execute("SELECT patient_id FROM patients") as cur:
        ids = [r[0] for r in await cur.fetchall()]
    async with db.db.execute("SELECT COUNT(*) FROM documents") as cur:
        documents = (await cur.fetchone())[0]
    if ids != [SEED_PATIENT_ID] or documents:
        raise ValueError("demo_seed writes into a freshly migrated database only")
    await db.db.execute(
        "UPDATE patients SET slug = ?, display_name = ?, caregiver_email = NULL, "
        "diagnosis_summary = NULL, tier = 'free', onboarding_ends_at = NULL, "
        "upgraded_at = NULL, tier_notes = NULL, lifecycle_recipient_hash = NULL, "
        "profile = 'oncology' WHERE patient_id = ?",
        (SEED_SLUG, demo_data.PATIENT_NAMES[0], SEED_PATIENT_ID),
    )
    await db.db.commit()


def _meta(**extra) -> str:
    return json.dumps({"seed": EXTRACTED_BY, **extra}, ensure_ascii=False)


async def _seed_clinical(db: Database, pid: str, org_id: int) -> dict:
    """The play cell's fuller record (#1588), every row through its real
    writer and every evidence a printed line of its invented page: the CT's
    examination with the radiologist's conclusion (document 5), and from the
    treatment-plan report (document 13) the diagnosis with its stage, the
    treatment course with its two medicines and one planned date."""
    img = demo_data.SEED_IMAGING
    ident = imaging_exam.identity(img["exam"], img["day"], "day")
    exam_meta = {
        "context": "this_examination",
        "examination_key": ident["key"],
        "examination": ident,
        "exam_date": img["day"],
        "exam_date_precision": "day",
    }
    procedure = await db.insert_procedure(
        Procedure(
            kind="imaging",
            printed_text=img["exam"],
            performed_at=img["day"],
            organization_id=org_id,
            source_document_id=img["document"],
            page_number=1,
            evidence=img["exam_evidence"],
            extracted_by=EXTRACTED_BY,
            verification="machine",
            metadata_json=_meta(derived_from="report_examination", **exam_meta),
        ),
        patient_id=pid,
    )
    await db.insert_extracted_record(
        patient_id=pid,
        document_id=img["document"],
        record={
            "record_type": "imaging",
            "code": "IMAGING_CONCLUSION",
            "value_text": img["conclusion"],
            "occurred_at": img["day"],
            "page_number": 1,
            "evidence": img["conclusion"],
            "effective_precision": "day",
            "verification": "machine",
            "metadata": {
                "seed": EXTRACTED_BY,
                "date_source": "examination",
                "imaging_procedure_id": procedure.id,
                **exam_meta,
            },
        },
        extracted_by=EXTRACTED_BY,
    )

    dx = demo_data.SEED_DIAGNOSIS

    def common(evidence: str, **extra) -> dict:
        return {
            "source_document_id": dx["document"],
            "page_number": 1,
            "evidence": evidence,
            "extracted_by": EXTRACTED_BY,
            "verification": "machine",
            "metadata_json": _meta(**extra),
        }

    condition = await db.insert_condition(
        Condition(
            printed_text=dx["text"],
            asserted_at=dx["day"],
            recorded_at=dx["day"],
            is_primary_cancer=True,
            clinical_certainty="confirmed",
            **common(dx["evidence"], role="primary", code_printed=dx["code"]),
        ),
        patient_id=pid,
    )
    await db.add_coding(
        Coding(
            owner_type="condition",
            owner_id=str(condition.id),
            system=MKCH10_SYSTEM,
            code=dx["code"],
            display=dx["text"],
            is_original=True,
        ),
        patient_id=pid,
    )
    await db.insert_cancer_stage(
        CancerStage(
            condition_id=condition.id,
            printed=dx["stage"],
            prefix="p",
            t=dx["tnm"][0],
            n=dx["tnm"][1],
            m=dx["tnm"][2],
            assessed_at=dx["day"],
            **common(dx["stage_evidence"]),
        ),
        patient_id=pid,
    )
    plan = demo_data.SEED_COURSE
    course = await db.insert_treatment_course(
        TreatmentCourse(
            regimen_printed=plan["regimen"],
            intent=plan["intent"],
            start_at=plan["start"],
            status="active",
            condition_id=condition.id,
            **common(plan["evidence"]),
        ),
        patient_id=pid,
    )
    for ingredient, route, timing, evidence in demo_data.SEED_MEDICATIONS:
        await db.insert_medication_event(
            MedicationEvent(
                kind="request",
                course_id=course.id,
                ingredient_printed=ingredient,
                route=route,
                timing_text=timing,
                effective_start=plan["start"],
                authored_at=dx["day"],
                **common(evidence),
            ),
            patient_id=pid,
        )
    ahead = demo_data.SEED_PLANNED
    await db.insert_planned_encounter(
        patient_id=pid,
        document_id=ahead["document"],
        start_at=ahead["day"],
        kind=ahead["kind"],
        title=ahead["title"],
        page_number=1,
        evidence=ahead["evidence"],
        extracted_by=EXTRACTED_BY,
        verification="machine",
        metadata={"seed": EXTRACTED_BY},
    )
    return {
        "conditions": 1,
        "medications": len(demo_data.SEED_MEDICATIONS),
        "imaging_conclusions": 1,
        "planned": 1,
    }


async def seed(db: Database) -> dict:
    """Write the invented patient into a migrated, EMPTY database. Returns counts."""
    pid = SEED_PATIENT_ID
    await _adopt_bootstrap_patient(db)
    name_sk, _name_en = demo_data.PATIENT_NAMES
    await db.update_patient(
        pid,
        display_name=name_sk,
        diagnosis_summary="vymyslená pacientka (ukážka)",
        preferred_lang="sk",
    )
    context = patient_context._default_context()
    context.update(name=name_sk, patient_type="oncology", sex="female")
    await patient_context.save_to_db(db.db, context, patient_id=pid)

    org_id = await db.upsert_organization(ORG_CODE, name=demo_data.HOSPITAL)
    doctor_id = await db.upsert_practitioner(
        patient_id=pid,
        surname_token=_DOCTOR[0],
        display_name=_DOCTOR[1],
        organization_id=org_id,
    )
    vocab = Vocabulary.from_rows(await db.fact_code_vocabulary())
    encounters = {}
    for doc_id, start, kind, title in _ENCOUNTERS:
        encounters[doc_id] = await db.upsert_encounter(
            patient_id=pid,
            natural_key=f"{start}|{ORG_CODE}|{kind}",
            start_at=start,
            kind=kind,
            title=title,
            organization_id=org_id,
            department_id=None,
            practitioner_id=doctor_id if kind == "visit" else None,
        )

    counts = {"documents": 0, "pages": 0, "facts": 0, "verified": 0}
    documents = _documents()
    for doc in documents:
        suffix = Path(doc["filename"]).suffix.lower()
        stored = await db.insert_document(
            Document(
                file_id=f"demo:{doc['id']}",
                filename=doc["filename"],
                original_filename=doc["filename"],
                document_date=doc["date"],
                institution=demo_data.HOSPITAL if doc["named"] else None,
                category=DocumentCategory(doc["category"]),
                description=doc["description"],
                mime_type=_MIME.get(suffix, "application/pdf"),
            ),
            patient_id=pid,
        )
        if stored.id != doc["id"]:  # citations of the demo chat name these ids
            raise RuntimeError("demo_seed needs an empty documents table")
        await db.set_document_entities(
            stored.id,
            patient_id=pid,
            title=doc["title"],
            source_url=None,
            encounter_id=encounters.get(stored.id),
            practitioner_id=None,
            organization_id=org_id if doc["named"] else None,
            department_id=None,
        )
        for page_no, text in enumerate(doc["pages"], 1):
            await db.save_ocr_page(stored.id, page_no, text, "demo-seed")
            counts["pages"] += 1
        counts["documents"] += 1
        if doc["category"] != "labs":
            continue
        facts = lab_facts(doc, vocab)
        to_verify = [f.pop("_verify") for f in facts]
        await db.replace_document_facts(
            patient_id=pid, document_id=stored.id, facts=facts, extracted_by=EXTRACTED_BY
        )
        counts["facts"] += len(facts)
        if any(to_verify):
            async with db.db.execute(
                "SELECT id, code FROM clinical_records WHERE patient_id = ? "
                "AND source_document_id = ? AND deleted_at IS NULL ORDER BY id",
                (pid, stored.id),
            ) as cur:
                rows = [tuple(r) for r in await cur.fetchall()]
            verify_codes = {f["code"] for f, v in zip(facts, to_verify, strict=True) if v}
            for row_id, code in rows:
                if code in verify_codes:
                    await db.verify_fact(row_id, patient_id=pid, agent_user=SEED_AGENT)
                    counts["verified"] += 1
    counts.update(await _seed_clinical(db, pid, org_id))
    counts["exercises"] = 0
    for n, row in enumerate(demo_data.EXERCISE_ROWS):
        item = {
            k: row[k]
            for k in ExercisePrescription.model_fields
            if k in row and k not in {"verification"}
        }
        item.update(
            prescribed_date="2027-02-11",
            source_document_id=demo_data.EXERCISE_SOURCE_DOC,
            source_offset_s=60.0 * (n + 1),
            extracted_by=EXTRACTED_BY,
            verification="unverified" if row["verification"] == "unverified" else "machine",
        )
        stored_ex = await db.insert_exercise_prescription(item, patient_id=pid)
        counts["exercises"] += 1
        if row["verification"] == "verified":
            await db.set_exercise_verification(
                stored_ex["id"], patient_id=pid, verification="verified", agent_user=SEED_AGENT
            )
    await _pin(db)
    for doc in documents:  # the invented upload time, as the dashboard demo shows it
        await db.db.execute(
            "UPDATE documents SET created_at = ? WHERE id = ? AND patient_id = ?",
            (_uploaded_at(doc), doc["id"], pid),
        )
    await db.db.commit()
    return counts


async def build(path: str | Path) -> dict:
    """Create ``path`` (must not exist), migrate it and seed it. Returns counts."""
    target = Path(path)
    if target.exists():
        raise FileExistsError("demo_seed builds a fresh file; remove the old one first")
    db = Database(target)
    await db.connect()
    try:
        await db.migrate()
        counts = await seed(db)
        await db.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        await db.close()
    # one self-contained file: back to the rollback journal, no -wal / -shm left
    conn = sqlite3.connect(target)
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        conn.close()
    return counts


async def build_replacing(path: str | Path) -> dict:
    """The play cell's start (#1411 review): build a fresh copy under a new
    ``<path>.building-<random>`` name and atomically move it onto ``path``, so a
    restart inside one container gives the same file again. Nothing is
    deleted (#734): the target is replaced by ``os.replace``, and an
    interrupted build only leaves its own uniquely named file on the tmpfs."""
    target = Path(path)
    staging = target.with_name(f"{target.name}.building-{uuid.uuid4().hex[:12]}")
    counts = await build(staging)
    os.replace(staging, target)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m oncofiles.demo_seed",
        description="Build the deterministic play database of the invented demo patient.",
    )
    parser.add_argument("--db", required=True, help="path of the NEW SQLite file to create")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="build next to the target and atomically replace it (play cell entrypoint)",
    )
    args = parser.parse_args(argv)
    try:
        counts = asyncio.run(build_replacing(args.db) if args.replace else build(args.db))
    except FileExistsError as exc:
        parser.error(str(exc))
    print(" ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
