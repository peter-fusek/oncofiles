"""Devices base (#1304, epic #762): device-measured facts, codes, idempotent writer.

Synthetic data only: invented devices, values and dates (2027+). No connector.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from oncofiles import device_store, fact_identity, fact_labels, vocab
from oncofiles.curated.facts_rules import DEVICE_CODE_CATEGORY, Vocabulary
from oncofiles.fhir import structure
from oncofiles.fhir.ids import row_id
from oncofiles.fhir.search import PatientIndex
from oncofiles.fhir.store import load_patient
from oncofiles.tools import clinical_facts as cf
from tests.helpers import PRIMARY_TEST_UUID

BOB_UUID = "00000000-0000-4000-8000-000000000a04"
SCALE = {"kind": "scale", "name": "Synthetic Scale One", "model": "SSC-1"}
WATCH = {"kind": "wearable", "name": "Synthetic Watch", "model": "SW-2", "version": "4.1"}
MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "124_device_metric_codes.sql"
NEW_CODES = ("HR_REST", "HRV", "SPO2", "STEPS", "SLEEP_DURATION", "ACTIVE_ENERGY")
REUSED_CODES = {"WEIGHT": "29463-7", "BP_SYS": "8480-6", "BP_DIA": "8462-4", "TEMP": "8310-5"}


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """Synthetic dates are in 2027: fix the writer's clock after them."""
    monkeypatch.setattr(
        device_store, "_now", lambda: datetime.fromisoformat("2027-06-01T12:00:00+00:00")
    )


@pytest.fixture
async def seeded(db):
    for pid, slug in ((PRIMARY_TEST_UUID, "jana-test"), (BOB_UUID, "bob-device-test")):
        await db.db.execute(
            "INSERT OR IGNORE INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
            (pid, slug, "Test Patient"),
        )
    await db.db.commit()
    return db


async def _rows(db, where="1=1", params=()):
    async with db.db.execute(
        f"SELECT * FROM clinical_records WHERE {where} ORDER BY id",  # noqa: S608
        params,
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _count(db, table, where="1=1", params=()):
    async with db.db.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params) as cur:  # noqa: S608
        return (await cur.fetchone())[0]


def _weighing(value=71.4, at="2027-03-04T07:12:00+01:00", **kw):
    return {"metric": "WEIGHT", "value": value, "unit": "kg", "at": at, **kw}


def _steps(value=8123, day="2027-03-04", stats=None):
    item = {"metric": "STEPS", "value": value, "day": day}
    if stats is not None:
        item["stats"] = stats
    return item


async def _store(db, items, *, pid=PRIMARY_TEST_UUID, source="synthscale", device=SCALE):
    return await device_store.store(db, patient_id=pid, source=source, device=device, items=items)


# ── writer ───────────────────────────────────────────────────────────────


async def test_store_writes_point_and_day_facts(seeded):
    db = seeded
    hr = {"metric": "HR_REST", "value": 58, "day": "2027-03-04",
          "stats": {"min": 52, "max": 61, "mean": 58, "last": 57, "n": 12}}  # fmt: skip
    out = await _store(db, [_weighing(), _steps(), hr], device=WATCH, source="synthwatch")
    assert out["inserted"] == 3 and out["skipped"] == {} and out["provenance_id"]
    rows = {r["code"]: r for r in await _rows(db)}
    w = rows["WEIGHT"]
    assert w["verification"] == "device" and w["extracted_by"] == "device:synthwatch"
    assert w["source_document_id"] is None and w["record_type"] == "vital"
    assert w["occurred_at"] == "2027-03-04T06:12:00Z"  # the instant, in UTC
    assert w["effective_precision"] == "datetime" and w["effective_start"] is None
    assert w["unit_ucum"] == "kg" and w["value_canonical"] == 71.4 and w["version_id"] == 1
    assert w["flag"] is None and w["ref_range_low"] is None  # no interpretation (#711)
    s = rows["STEPS"]
    assert s["occurred_at"] == s["effective_start"] == s["effective_end"] == "2027-03-04"
    assert s["effective_precision"] == "day"
    meta = json.loads(rows["HR_REST"]["metadata_json"])
    assert meta["mode"] == "day" and meta["aggregate"]["n"] == 12
    assert meta["device"] == {"id": out["device_id"], "kind": "wearable",
                              "name": "Synthetic Watch", "model": "SW-2"}  # fmt: skip
    # one provenance row for the batch, the device as its agent
    async with db.db.execute("SELECT * FROM provenance") as cur:
        provs = [dict(r) for r in await cur.fetchall()]
    assert len(provs) == 1
    p = provs[0]
    assert (p["activity"], p["agent_role"], p["agent_device_id"]) == (
        "import", "author", out["device_id"]
    )  # fmt: skip
    assert p["patient_id"] == PRIMARY_TEST_UUID and p["target_type"] == "fact"
    dev = await db.get_device(out["device_id"])
    assert (dev.kind, dev.name, dev.version) == ("wearable", "Synthetic Watch", "4.1")


async def test_redelivery_is_a_no_op(seeded):
    db = seeded
    batch = [_weighing(), _steps(stats={"min": 0, "max": 900, "n": 24})]
    first = await _store(db, batch)
    again = await _store(db, batch)
    assert first["inserted"] == 2
    assert not again["inserted"] and not again["versioned"]
    assert again["unchanged"] == len(batch) and again["provenance_id"] is None
    assert await _count(db, "clinical_records") == 2
    assert await _count(db, "provenance") == 1
    # the same weighing written in another zone is the same instant
    third = await _store(db, [_weighing(at="2027-03-04T06:12:00Z")])
    assert third["unchanged"] == 1


async def test_changed_day_aggregate_is_a_new_version(seeded):
    db = seeded
    await _store(db, [_steps(4000)])
    (old,) = await _rows(db)
    out = await _store(db, [_steps(9100)])
    assert out["versioned"] == 1 and out["inserted"] == 0
    rows = await _rows(db)
    assert len(rows) == 2
    gone, new = rows
    assert gone["id"] == old["id"] and gone["deleted_at"] is not None
    assert gone["deleted_by"] == "device:synthscale"
    assert new["deleted_at"] is None and new["value_num"] == 9100
    assert new["fhir_id"] == old["fhir_id"] and new["version_id"] == 2
    async with db.db.execute(
        "SELECT record_id, action FROM clinical_record_audit ORDER BY id"
    ) as cur:
        audit = [tuple(r) for r in await cur.fetchall()]
    assert (old["id"], "delete") in audit and (new["id"], "create") in audit
    assert await _count(db, "provenance") == 2  # one per batch that wrote


async def test_duplicate_in_batch_last_wins(seeded):
    out = await _store(seeded, [_steps(10), _steps(20)])
    assert out["inserted"] == 1 and out["skipped"] == {"duplicate_in_batch": 1}
    (row,) = await _rows(seeded)
    assert row["value_num"] == 20


async def test_two_weighings_of_one_day_are_two_facts(seeded):
    out = await _store(
        seeded,
        [_weighing(at="2027-03-04T07:00:00Z"), _weighing(at="2027-03-04T19:00:00Z")],
    )
    assert out["inserted"] == 2
    ids = {r["fhir_id"] for r in await _rows(seeded)}
    assert len(ids) == 2


async def test_items_are_validated_and_skipped_by_reason(seeded):
    items = [
        {"metric": "NOPE", "value": 1, "day": "2027-03-04"},
        {"metric": "SPO2", "value": 120, "unit": "%", "day": "2027-03-04"},
        {"metric": "WEIGHT", "value": 70, "unit": "kg", "at": "2027-03-04T07:00:00"},  # naive
        {"metric": "STEPS", "value": 1, "day": "2999-01-01"},
        {"metric": "WEIGHT", "value": 70, "unit": "stone", "at": "2027-03-05T07:00:00Z"},
        {"metric": "HRV", "value": True, "day": "2027-03-04"},
        {
            "metric": "STEPS",
            "value": 5512,
            "day": "2027-03-06",
            "stats": {"min": 9731, "max": 1187},
        },
        "not a dict",
        {"metric": "SLEEP_DURATION", "value": 450, "unit": "min", "day": "2027-03-04"},
    ]
    out = await _store(seeded, items)
    assert out["inserted"] == 1
    assert set(out["skipped"]) == {"unknown_metric", "implausible", "bad_time", "future",
                                   "unit_unknown", "bad_value", "bad_aggregate",
                                   "not_an_object"}  # fmt: skip
    assert set(out["skipped"].values()) == {True}  # once each
    assert set(out["skipped"]) <= set(device_store.SKIP_REASONS)
    (sleep,) = await _rows(seeded)
    assert sleep["unit"] == "min" and sleep["value_num"] == 450
    assert sleep["value_canonical"] == 7.5 and sleep["unit_canonical"] == "h"


@pytest.mark.parametrize(
    "device",
    [
        {"kind": "scale", "name": "X", "serial": "SN-0001"},  # never a serial number
        {"kind": "scale"},
        {"name": "X"},
        {"kind": "scale", "name": "<script>"},
        "scale",
    ],
)
async def test_bad_device_is_refused_before_any_write(seeded, device):
    with pytest.raises(ValueError):
        await _store(seeded, [_weighing()], device=device)
    assert await _count(seeded, "clinical_records") == 0


@pytest.mark.parametrize("source", ["", "Upper", "a b", "x" * 41, None, "../etc"])
async def test_bad_source_is_refused(seeded, source):
    with pytest.raises(ValueError):
        await _store(seeded, [_weighing()], source=source)


# ── isolation ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "pid", ["", "  ", None, "default", "__no_patient_access__", "__system_no_patient__"]
)
async def test_invalid_patient_ids_are_refused(seeded, pid):
    with pytest.raises(ValueError):
        await _store(seeded, [_weighing()], pid=pid)
    assert await _count(seeded, "clinical_records") == 0


async def test_unknown_or_inactive_patient_is_refused(seeded):
    db = seeded
    with pytest.raises(ValueError, match="patient not found"):
        await _store(db, [_weighing()], pid="00000000-0000-4000-8000-00000000dead")
    await db.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (BOB_UUID,))
    await db.db.commit()
    with pytest.raises(ValueError, match="patient not found"):
        await _store(db, [_weighing()], pid=BOB_UUID)
    assert await _count(db, "clinical_records") == 0
    assert await _count(db, "devices") == 0  # nothing written, not even the device


async def test_two_patients_never_share_or_touch_facts(seeded):
    db = seeded
    await _store(db, [_steps(1000)])
    await _store(db, [_steps(2000)], pid=BOB_UUID)
    rows = await _rows(db)
    assert len(rows) == 2 and {r["patient_id"] for r in rows} == {PRIMARY_TEST_UUID, BOB_UUID}
    assert len({r["fhir_id"] for r in rows}) == 2  # the patient is in the key
    out = await _store(db, [_steps(3000)], pid=BOB_UUID)  # a new version for Bob only
    assert out["versioned"] == 1
    mine = await _rows(db, "patient_id = ?", (PRIMARY_TEST_UUID,))
    assert [(r["value_num"], r["deleted_at"]) for r in mine] == [(1000, None)]


def test_fact_id_is_stable_and_salted_by_family():
    a = fact_identity.device_fact_id(PRIMARY_TEST_UUID, source="s1", code="STEPS",
                                     when="2027-03-04")  # fmt: skip
    assert a == fact_identity.device_fact_id(
        PRIMARY_TEST_UUID, source="s1", code="STEPS", when="2027-03-04"
    )
    assert a != fact_identity.device_fact_id(
        PRIMARY_TEST_UUID, source="s2", code="STEPS", when="2027-03-04"
    )
    assert a != fact_identity.device_fact_id(BOB_UUID, source="s1", code="STEPS",
                                             when="2027-03-04")  # fmt: skip
    rule = fact_identity.fact_uuid(
        fact_identity.natural_key(PRIMARY_TEST_UUID, None, code="STEPS", label=None,
                                  occurred_at="2027-03-04", page=None, meta={}),
        0,
    )  # fmt: skip
    assert a != rule


# ── a person still reviews device facts ──────────────────────────────────


async def test_person_can_verify_unverify_and_correct_a_device_fact(seeded):
    db = seeded
    await _store(db, [_weighing()])
    (row,) = await _rows(db)
    out = await db.verify_fact(row["id"], patient_id=PRIMARY_TEST_UUID, agent_user="tester")
    assert out["status"] == "verified"
    back = await db.unverify_fact(row["id"], patient_id=PRIMARY_TEST_UUID, agent_user="tester")
    assert back["status"] == "unverified"
    (row,) = await _rows(db, "deleted_at IS NULL")
    assert row["verification"] == "device"  # restored to what it was
    fixed = await db.correct_fact(
        row["id"], patient_id=PRIMARY_TEST_UUID, agent_user="tester", reason="typo",
        value_num=71.2,
    )  # fmt: skip
    assert fixed["status"] == "corrected"
    assert fixed["fact"]["fhir_id"] == row["fhir_id"] and fixed["fact"]["version_id"] == 2


async def test_a_reviewed_fact_is_never_replaced_by_a_redelivery(seeded):
    db = seeded
    await _store(db, [_steps(4000)])
    (row,) = await _rows(db)
    await db.verify_fact(row["id"], patient_id=PRIMARY_TEST_UUID, agent_user="tester")
    out = await _store(db, [_steps(9999)])
    assert out["kept_protected"] == 1 and out["versioned"] == 0
    (kept,) = await _rows(db, "deleted_at IS NULL")
    assert kept["value_num"] == 4000 and kept["verification"] == "verified"


# ── vocabulary, labels, codes ────────────────────────────────────────────


def test_device_verification_is_in_the_vocabulary_with_labels():
    dom = vocab.domain("verification")
    assert "device" in dom
    assert dom.label("device", "en") == "measured by a device"
    assert dom.label("device", "sk") == "namerané zariadením"
    assert fact_labels.verification_label("device", "device:x") == {
        "en": "measured by a device", "sk": "namerané zariadením"
    }  # fmt: skip
    assert fact_labels.method_of("device:synthscale") == "device"
    assert fact_labels.method_of("rule-okb") == "rule"
    assert fact_labels.device_source("device:synthscale") == "synthscale"
    assert DEVICE_CODE_CATEGORY in vocab.domain("clinical_record_type")
    assert vocab.domain("clinical_record_type").label(DEVICE_CODE_CATEGORY, "en")


def test_hard_tables_keep_their_four_verification_states():
    from typing import get_args

    from oncofiles.models import HardFact, HardVerification, Verification

    assert set(get_args(Verification)) == set(get_args(HardVerification)) | {"device"}
    assert HardFact.model_fields["verification"].annotation is HardVerification


async def test_migration_codes(seeded):
    rows = {r["code"]: r for r in await seeded.fact_code_vocabulary()}
    async with seeded.db.execute("SELECT code, loinc FROM fact_codes") as cur:
        loinc = {r[0]: r[1] for r in await cur.fetchall()}
    for code in NEW_CODES:
        r = rows[code]
        assert r["category"] == DEVICE_CODE_CATEGORY and r["aliases"] == []
        assert loinc[code] and r["name_sk"] and r["name_en"] and r["unit_canonical"]
        assert r["plausible_low"] is not None and r["plausible_high"] is not None
    for code, expected in REUSED_CODES.items():
        assert loinc[code] == expected and rows[code]["category"] == "vital"
        # the lab rule parsers read these ranges: unchanged (no INDEX_VERSION bump)
        assert rows[code]["plausible_low"] is None and rows[code]["plausible_high"] is None
    assert set(device_store.METRICS) == set(NEW_CODES) | set(REUSED_CODES)
    # the device-only codes never become lab labels
    v = Vocabulary.from_rows(list(rows.values()))
    assert not set(NEW_CODES) & set(v.by_code)
    assert not set(NEW_CODES) & set(v.biomarker_by_code)
    assert v.match("SPO2") is None and v.match("STEPS") is None
    assert "WEIGHT" in v.by_code  # the reused document code stays


def test_migration_is_reference_data_only():
    sql = MIGRATION.read_text()
    statements = [s for s in sql.split(";") if s.strip() and not s.strip().startswith("--")]
    body = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    assert "patients" not in body and "clinical_records" not in body
    assert statements
    assert "INSERT OR IGNORE INTO fact_codes" in sql


# ── read side ────────────────────────────────────────────────────────────


async def test_fact_series_shows_device_method(seeded):
    db = seeded
    await _store(db, [_weighing(), _weighing(at="2027-03-04T19:12:00Z")])
    out = json.loads(await cf.fact_series(_Ctx(db), codes=["WEIGHT"]))
    points = out["series"]["WEIGHT"]["values"]
    assert len(points) == 2 and out["duplicates_removed"] == 0  # equal values, two weighings
    p = points[0]
    assert p["method"] == "device" and p["device_source"] == "synthscale"
    assert p["device"] == {"kind": "scale", "name": "Synthetic Scale One", "model": "SSC-1"}
    assert p["verification"] == "device"
    assert p["verification_label"]["en"] == "measured by a device"
    assert p["source"]["document_id"] is None  # the legacy key keeps its meaning
    assert out["series"]["WEIGHT"]["stats"]["n"] == 2  # counted like machine values
    assert out["series"]["WEIGHT"]["latest_any"]["method"] == "device"


async def test_device_value_never_hides_a_document_value(seeded):
    db = seeded
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, document_date, "
        "category, patient_id, mime_type, size_bytes) "
        "VALUES (9301, 'f-9301', 'a.pdf', 'a.pdf', '2027-03-04', 'labs', ?, "
        "'application/pdf', 1)",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source, code, occurred_at, "
        "value_num, unit, value_canonical, unit_canonical, verification, source_document_id, "
        "extracted_by) VALUES (?, 'vital', 'curated-extract', 'WEIGHT', '2027-03-04', 71.4, "
        "'kg', 71.4, 'kg', 'machine', 9301, 'rule-test')",
        (PRIMARY_TEST_UUID,),
    )
    await db.db.commit()
    await _store(db, [_weighing()])
    out = json.loads(await cf.fact_series(_Ctx(db), codes=["WEIGHT"]))
    methods = sorted(str(p.get("method")) for p in out["series"]["WEIGHT"]["values"])
    assert methods == ["None", "device"] and out["duplicates_removed"] == 0


async def test_dashboard_feed_shows_device_method(seeded):
    db = seeded
    await _store(db, [_steps(), _weighing()])
    out = json.loads(await cf.dashboard_feed(_Ctx(db), kinds=["lab"]))
    facts = {f["code"]: f for f in out["facts"]}
    assert set(facts) == {"STEPS", "WEIGHT"}
    for f in facts.values():
        assert f["method"] == "device" and f["device_source"] == "synthscale"
        assert f["device"]["name"] == "Synthetic Scale One"
        assert f["verification"] == "device" and f["document_id"] is None
    assert out["documents"] == []


async def test_patient_overview_lists_latest_device_values(seeded):
    db = seeded
    await _store(db, [_steps(100, day="2027-03-03"), _steps(200, day="2027-03-04")])
    out = json.loads(await cf.patient_overview(_Ctx(db)))
    (row,) = out["latest_device_values"]
    assert row["code"] == "STEPS" and row["value"] == 200 and row["at"] == "2027-03-04"
    assert row["method"] == "device" and row["device_source"] == "synthscale"
    assert row["verification_label"]["sk"] == "namerané zariadením"


async def test_device_facts_stay_out_of_rule_machinery(seeded):
    db = seeded
    await _store(db, [_weighing()])
    assert await db.fact_verification_rows(patient_id=PRIMARY_TEST_UUID) == []
    assert not await db.has_coded_facts(patient_id=PRIMARY_TEST_UUID, categories=["vital"])


# ── FHIR ─────────────────────────────────────────────────────────────────


async def test_fhir_observation_has_category_and_device(seeded):
    db = seeded
    out = await _store(db, [_weighing(), _steps()])
    index = PatientIndex(await load_patient(db, PRIMARY_TEST_UUID))
    rows = {r["code"]: r for r in await _rows(db)}
    devices = {d["id"]: d for d in index.of_type("Device")}
    assert devices, "the measuring device is projected"
    for code, category in (("WEIGHT", "vital-signs"), ("STEPS", "activity")):
        obs = index.get("Observation", row_id("clinical_records", rows[code]))
        assert obs["category"][0]["coding"][0]["code"] == category
        ref = obs["device"]["reference"]
        assert ref.startswith("Device/") and ref.removeprefix("Device/") in devices
        assert obs["meta"]["tag"][0]["code"] == "device"
        assert "security" not in obs["meta"]  # not AI-asserted
        assert structure.problems(obs) == []
        loinc = {c["code"] for c in obs["code"]["coding"] if "loinc" in c["system"]}
        assert loinc == {"29463-7" if code == "WEIGHT" else "41950-7"}
    weight = index.get("Observation", row_id("clinical_records", rows["WEIGHT"]))
    provs = index.provenance_by_target[f"Observation/{weight['id']}"]
    assert provs and provs[0]["agent"][0]["who"]["reference"].startswith("Device/")
    for res in index.resources:
        assert structure.problems(res) == [], res["resourceType"]
    stored = await db.get_device(out["device_id"])
    assert row_id("devices", stored.model_dump()) in devices
