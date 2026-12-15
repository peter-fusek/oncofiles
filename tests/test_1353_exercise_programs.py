"""Exercise programs (#1353 phase 1 + the read tool): schema, store, exercise_program.

Locks: the migrated tables and the seeded exercise vocabulary, the write
checks (vocabularies, bounds, a transcript or video source is never machine),
patient scope (a foreign id is not found, a foreign source document is
refused), soft delete (links follow, no row removed), a person's review
(verify / unverify / correct with provenance and version), document links
(role vs category, offsets, confirmation never undone), the tool's grouping by
body region, the deterministic speakable script, source_ref with the time
offset and the linked videos, and the registrations (user surface, titles,
viewer allowlist, read-only annotations, vocab labels, audit enum values).

Everything is invented: an imaginary therapist's words, example document ids,
dates 2027 and later.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from oncofiles import exercises, vocab
from oncofiles.audit_redaction import ENUM_VALUES
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
from oncofiles.database import Database
from oncofiles.exercises import ExerciseError
from oncofiles.models import DocumentCategory, ExercisePrescription
from oncofiles.persistent_oauth import _verified_caller_is_admin
from oncofiles.tools import exercises as tool
from tests.helpers import PRIMARY_TEST_UUID, make_doc

OTHER_UUID = "00000000-0000-4000-8000-000000001353"
OTHER_SLUG = "other-exercise-test"
SEEDED = {
    "dead_bug", "bird_dog", "quadruped_scapular_set", "lateral_weight_shift_hold", "side_step",
    "banded_side_step", "glute_bridge", "plank", "side_plank", "clamshell", "squat", "lunge",
    "calf_raise", "cat_cow", "pelvic_tilt", "wall_slide", "thoracic_rotation",
}  # fmt: skip


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


async def _doc(db, pid, *, n: int, category, day=date(2027, 3, 4), mime="text/plain") -> int:
    doc = make_doc(
        file_id=f"gdrive:synthExerciseDoc{n:04d}",
        gdrive_id=f"synthExerciseDoc{n:04d}",
        filename=f"20270304_Synthetic_Unknown_Doc{n}.txt",
        original_filename=f"synthetic_{n}.txt",
        document_date=day,
        institution="Unknown",
        category=category,
        mime_type=mime,
    )
    return (await db.insert_document(doc, patient_id=pid)).id


@pytest.fixture
async def env(db: Database):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (OTHER_UUID, OTHER_SLUG, "Other Invented", "other-ex@example.test"),
    )
    await db.db.commit()
    async with db.db.execute(
        "SELECT slug FROM patients WHERE patient_id = ?", (PRIMARY_TEST_UUID,)
    ) as cur:
        a_slug = (await cur.fetchone())[0]
    return SimpleNamespace(
        db=db,
        ctx=_Ctx(db),
        a_slug=a_slug,
        transcript=await _doc(db, PRIMARY_TEST_UUID, n=1, category=DocumentCategory.TRANSCRIPT),
        video=await _doc(
            db, PRIMARY_TEST_UUID, n=2, category=DocumentCategory.VIDEO, mime="video/quicktime"
        ),
        labs=await _doc(db, PRIMARY_TEST_UUID, n=3, category=DocumentCategory.LABS),
        b_transcript=await _doc(db, OTHER_UUID, n=4, category=DocumentCategory.TRANSCRIPT),
    )


@pytest.fixture
def admin():
    token = _verified_caller_is_admin.set(True)
    yield
    _verified_caller_is_admin.reset(token)


def _dead_bug(env, **over) -> dict:
    item = {
        "name_as_spoken": "chrobák",
        "exercise_code": "dead_bug",
        "body_region": "core",
        "side": "alternating",
        "position": "ležanie na chrbte, kolená hore",
        "sets": 3,
        "reps_per_side": 10,
        "hold_s": 5,
        "transition_s": 2,
        "frequency_per_week": 3,
        "instructions": ["Driek stále pritlačený k podložke", "Pomaly a s výdychom"],
        "mistakes": ["Neprehýbať sa v driekovej chrbtici"],
        "prescribed_date": "2027-03-04",
        "source_document_id": env.transcript,
        "source_offset_s": 120.5,
        "evidence": "chrobák, tri série po desať na každú stranu, vydržať päť sekúnd",
        "extracted_by": "synthetic-test",
    }
    item.update(over)
    return item


async def _count(db, table: str) -> int:
    async with db.db.execute(f"SELECT COUNT(*) FROM {table}") as cur:
        return (await cur.fetchone())[0]


# ── schema and the shared vocabulary ──────────────────────────────────────


async def test_tables_columns_and_seeded_codes(db: Database):
    async with db.db.execute("PRAGMA table_info(exercise_prescriptions)") as cur:
        cols = {r["name"] for r in await cur.fetchall()}
    assert {
        "patient_id", "fhir_id", "exercise_code_id", "name_as_spoken", "body_region", "side",
        "position", "equipment", "sets", "reps", "reps_per_side", "hold_s", "transition_s",
        "rest_s", "steps", "frequency_text", "frequency_per_week", "instructions_json",
        "mistakes_json", "prescribed_date", "source_document_id", "page_number",
        "source_offset_s", "evidence", "extracted_by", "verification", "metadata_json",
        "version", "created_at", "updated_at", "deleted_at", "deleted_by",
    } <= cols  # fmt: skip
    # conventions: no FHIR projection names as columns
    assert not cols & {"version_id", "last_updated", "prescribed_on"}
    async with db.db.execute("PRAGMA table_info(exercise_sources)") as cur:
        assert {
            "exercise_prescription_id", "document_id", "role", "offset_start_s",
            "offset_end_s", "is_confirmed", "deleted_at",
        } <= {r["name"] for r in await cur.fetchall()}  # fmt: skip
    codes = await db.list_exercise_codes()
    assert {c["code"] for c in codes} == SEEDED
    for c in codes:
        assert c["name_sk"] and c["name_en"] and c["aliases"], c["code"]
        assert c["default_body_regions"], c["code"]
        assert set(c["default_body_regions"]) <= set(exercises.BODY_REGIONS), c["code"]


async def test_every_folded_spelling_names_one_exercise(db: Database):
    owner: dict[str, str] = {}
    for c in await db.list_exercise_codes():
        for key in exercises.code_keys(c):
            assert owner.setdefault(key, c["code"]) == c["code"], (key, owner[key], c["code"])


@pytest.mark.parametrize(
    "name, code",
    [
        ("Chrobák", "dead_bug"),
        ("dead-bug", "dead_bug"),
        ("MONSTER walk", "banded_side_step"),
        ("úkroky", "side_step"),
        ("Mostík", "glute_bridge"),
        ("Bočný plank", "side_plank"),
        ("open book", "thoracic_rotation"),
        ("an invented flamingo hop", None),
        ("", None),
    ],
)
async def test_match_exercise_code(db: Database, name, code):
    assert await db.match_exercise_code(name) == code


def test_an_ambiguous_name_matches_nothing():
    codes = [
        {"code": "one_ex", "name_sk": "Jeden", "name_en": "One", "aliases": ["shared"]},
        {"code": "two_ex", "name_sk": "Dva", "name_en": "Two", "aliases": ["Shared"]},
    ]
    assert exercises.match_code("shared", codes) is None
    assert exercises.match_code("one", codes) == "one_ex"


def test_model_fields_are_the_insert_fields():
    assert set(ExercisePrescription.model_fields) == exercises.INSERT_FIELDS
    with pytest.raises(ValueError):
        ExercisePrescription(name_as_spoken="x", dosage=3)


def test_vocab_domains_labels_and_audit_values():
    assert vocab.codes("body_region") == set(exercises.BODY_REGIONS)
    assert vocab.codes("exercise_side") == set(exercises.SIDES)
    assert vocab.codes("exercise_source_role") == set(exercises.SOURCE_ROLES)
    for name in ("body_region", "exercise_side", "exercise_source_role"):
        for code in vocab.codes(name):
            assert vocab.label(name, code, "sk") and vocab.label(name, code, "en"), (name, code)
    assert vocab.label("body_region", "scapula_shoulder_girdle", "sk") == (
        "Lopatky a ramenný pletenec"
    )
    assert vocab.domain_for("exercise_prescriptions", "body_region").name == "body_region"
    assert vocab.domain_for("exercise_prescriptions", "verification").name == "verification"
    assert vocab.domain_for("exercise_sources", "role").name == "exercise_source_role"
    # the audit trail keeps a body_region filter value, and the two lists stay equal
    assert ENUM_VALUES["body_region"] == set(exercises.BODY_REGIONS)


def test_spoken_reason_is_the_transcript_source_reason():
    from oncofiles.curated import transcript

    assert exercises.SPOKEN_SOURCE_REASONS["transcript"] == transcript.SOURCE_REASON


# ── the store: insert and read back ───────────────────────────────────────


async def test_insert_from_a_model_and_read_back(env):
    row = await env.db.insert_exercise_prescription(
        ExercisePrescription(**_dead_bug(env)), patient_id=PRIMARY_TEST_UUID
    )
    assert row["exercise_code"] == "dead_bug"
    assert row["exercise_name_sk"] == "Chrobák (dead bug)"
    assert row["exercise_default_body_regions"] == ["core", "lumbar_spine"]
    assert row["instructions"] == ["Driek stále pritlačený k podložke", "Pomaly a s výdychom"]
    assert row["mistakes"] == ["Neprehýbať sa v driekovej chrbtici"]
    assert row["prescribed_date"] == "2027-03-04"
    assert row["hold_s"] == 5.0 and row["reps_per_side"] == 10
    assert row["verification"] == "unverified"
    assert row["unverified_reasons"] == ["spoken_transcript"]
    assert row["version"] == 1 and row["fhir_id"] and row["patient_id"] == PRIMARY_TEST_UUID
    again = await env.db.get_exercise_prescription(row["id"], patient_id=PRIMARY_TEST_UUID)
    assert again == row
    listed = await env.db.list_exercise_prescriptions(
        patient_id=PRIMARY_TEST_UUID, source_document_id=env.transcript
    )
    assert [r["id"] for r in listed] == [row["id"]]


async def test_transcript_and_video_sources_are_never_machine(env):
    db = env.db
    with pytest.raises(ExerciseError) as exc:
        await db.insert_exercise_prescription(
            _dead_bug(env, verification="machine"), patient_id=PRIMARY_TEST_UUID
        )
    assert exc.value.code == "spoken_source_never_machine"
    video = await db.insert_exercise_prescription(
        {"name_as_spoken": "kroky do strany", "source_document_id": env.video,
         "source_offset_s": 3.0},
        patient_id=PRIMARY_TEST_UUID,
    )  # fmt: skip
    assert video["unverified_reasons"] == ["video_frames"]
    # a printed-source item may be machine, but then carries no reasons
    machine = await db.insert_exercise_prescription(
        {"name_as_spoken": "drep", "verification": "machine"}, patient_id=PRIMARY_TEST_UUID
    )
    assert machine["verification"] == "machine" and machine["unverified_reasons"] == []
    with pytest.raises(ExerciseError, match="machine_with_reasons"):
        await db.insert_exercise_prescription(
            {"name_as_spoken": "drep", "verification": "machine",
             "unverified_reasons": ["ocr_uncertain"]},
            patient_id=PRIMARY_TEST_UUID,
        )  # fmt: skip


@pytest.mark.parametrize(
    "over, code",
    [
        ({"sets": 0}, "out_of_range"),
        ({"sets": 51}, "out_of_range"),
        ({"reps": 1.5}, "not_integer"),
        ({"reps": True}, "not_integer"),
        ({"hold_s": -1}, "out_of_range"),
        ({"rest_s": "ten"}, "not_number"),
        ({"frequency_per_week": 0}, "out_of_range"),
        ({"body_region": "elbow"}, "unknown_code"),
        ({"side": "upwards"}, "unknown_code"),
        ({"prescribed_date": "2027-13-01"}, "not_a_date"),
        ({"exercise_code": "invented_hop"}, "unknown_exercise_code"),
        ({"dosage": "3x10"}, "unknown_field"),
        ({"name_as_spoken": None, "exercise_code": None}, "name_or_code_required"),
        ({"instructions": "one string"}, "not_a_list"),
        ({"instructions": ["x" * 501]}, "too_long"),
        ({"position": "ok\x00"}, "control_character"),
        ({"metadata": {"corrected_from": []}}, "reserved_metadata_key"),
        ({"unverified_reasons": ["Not A Code"]}, "bad_reason_code"),
        ({"verification": "verified"}, "verification_not_writable"),
        ({"source_document_id": None}, "offset_without_source"),
        ({"page_number": 0}, "bad_page_number"),
    ],
)
async def test_write_checks_refuse_and_write_nothing(env, over, code):
    with pytest.raises(ExerciseError) as exc:
        await env.db.insert_exercise_prescription(
            _dead_bug(env, **over), patient_id=PRIMARY_TEST_UUID
        )
    assert exc.value.code == code
    assert await _count(env.db, "exercise_prescriptions") == 0


@pytest.mark.parametrize("bad", [None, "", "   ", NO_PATIENT_ACCESS_SENTINEL])
async def test_writes_need_a_real_patient(env, bad):
    with pytest.raises(ValueError):
        await env.db.insert_exercise_prescription({"name_as_spoken": "drep"}, patient_id=bad)


# ── patient scope ─────────────────────────────────────────────────────────


async def test_a_foreign_id_is_not_found_and_a_foreign_source_is_refused(env):
    db = env.db
    row = await db.insert_exercise_prescription(_dead_bug(env), patient_id=PRIMARY_TEST_UUID)
    rid = row["id"]
    assert await db.get_exercise_prescription(rid, patient_id=OTHER_UUID) is None
    assert await db.list_exercise_prescriptions(patient_id=OTHER_UUID) == []
    assert await db.list_exercise_prescriptions(patient_id=NO_PATIENT_ACCESS_SENTINEL) == []
    assert not await db.soft_delete_exercise_prescription(
        rid, patient_id=OTHER_UUID, deleted_by="test"
    )
    out = await db.set_exercise_verification(
        rid, patient_id=OTHER_UUID, verification="verified", agent_user="test"
    )
    assert out == {"status": "not_found"}
    with pytest.raises(ExerciseError, match="prescription_not_found"):
        await db.link_exercise_source(rid, env.b_transcript, patient_id=OTHER_UUID,
                                      role="transcript")  # fmt: skip
    # the other patient cannot point at this patient's document, and vice versa
    with pytest.raises(ExerciseError, match="source_not_found"):
        await db.insert_exercise_prescription(_dead_bug(env), patient_id=OTHER_UUID)
    with pytest.raises(ExerciseError, match="source_not_found"):
        await db.link_exercise_source(rid, env.b_transcript, patient_id=PRIMARY_TEST_UUID,
                                      role="transcript")  # fmt: skip
    # nothing of the patient changed
    assert await db.get_exercise_prescription(rid, patient_id=PRIMARY_TEST_UUID) == row


# ── soft delete ───────────────────────────────────────────────────────────


async def test_soft_delete_hides_the_item_and_its_links_and_removes_no_row(env):
    db = env.db
    row = await db.insert_exercise_prescription(_dead_bug(env), patient_id=PRIMARY_TEST_UUID)
    await db.link_exercise_source(row["id"], env.video, patient_id=PRIMARY_TEST_UUID,
                                  role="video", offset_start_s=4.0)  # fmt: skip
    assert await db.soft_delete_exercise_prescription(
        row["id"], patient_id=PRIMARY_TEST_UUID, deleted_by="caregiver-review"
    )
    assert await db.get_exercise_prescription(row["id"], patient_id=PRIMARY_TEST_UUID) is None
    gone = await db.get_exercise_prescription(
        row["id"], patient_id=PRIMARY_TEST_UUID, include_deleted=True
    )
    assert gone["deleted_by"] == "caregiver-review" and gone["deleted_at"]
    assert await db.list_exercise_prescriptions(patient_id=PRIMARY_TEST_UUID) == []
    assert await db.list_exercise_sources(patient_id=PRIMARY_TEST_UUID) == []
    assert not await db.soft_delete_exercise_prescription(
        row["id"], patient_id=PRIMARY_TEST_UUID, deleted_by="again"
    )
    assert await _count(db, "exercise_prescriptions") == 1
    assert await _count(db, "exercise_sources") == 1


# ── a person's review ─────────────────────────────────────────────────────


async def test_verify_unverify_and_correct(env):
    db, pid = env.db, PRIMARY_TEST_UUID
    rid = (await db.insert_exercise_prescription(_dead_bug(env), patient_id=pid))["id"]

    def review(**kw):
        return db.set_exercise_verification(rid, patient_id=pid, agent_user="test-person", **kw)

    out = await review(verification="verified", note="matches the video")
    assert out["status"] == "verified" and out["prescription"]["verification"] == "verified"
    assert out["prescription"]["version"] == 2
    assert (await review(verification="verified"))["status"] == "already_verified"

    out = await review(verification="unverified")
    assert out["status"] == "unverified"
    assert out["prescription"]["verification"] == "unverified"
    assert "verified_from" not in out["prescription"]["metadata"]
    assert (await review(verification="unverified"))["status"] == "not_verified"

    out = await review(
        verification="corrected",
        corrections={"reps_per_side": 12, "instructions": ["Driek pritlačený k podložke"],
                     "exercise_code": "dead_bug"},
    )  # fmt: skip
    fixed = out["prescription"]
    assert out["status"] == "corrected" and fixed["verification"] == "corrected"
    assert fixed["reps_per_side"] == 12
    assert fixed["instructions"] == ["Driek pritlačený k podložke"]
    assert fixed["metadata"]["corrected_from"] == [
        {
            "fields": {
                "instructions": ["Driek stále pritlačený k podložke", "Pomaly a s výdychom"],
                "reps_per_side": 10,
            }
        }
    ]
    assert fixed["version"] == 4
    assert fixed["unverified_reasons"] == ["spoken_transcript"]  # history kept
    # a corrected item is not verified again; the same values are no change
    assert (await review(verification="verified"))["status"] == "corrected"
    assert (await review(verification="corrected", corrections={"reps_per_side": 12}))[
        "status"
    ] == "no_change"
    out = await review(verification="corrected", corrections={"exercise_code": "bird_dog"})
    assert out["prescription"]["exercise_code"] == "bird_dog"
    for bad, code in (
        ({"exercise_code": None, "name_as_spoken": None}, "name_or_code_required"),
        ({"evidence": "x"}, "not_correctable"),
        ({}, "corrections_required"),
        ({"sets": 0}, "out_of_range"),
    ):
        with pytest.raises(ExerciseError) as exc:
            await review(verification="corrected", corrections=bad)
        assert exc.value.code == code
    with pytest.raises(ValueError, match="agent_user"):
        await db.set_exercise_verification(
            rid, patient_id=pid, verification="verified", agent_user=""
        )
    prov = await db.list_provenance("exercise_prescription", rid, patient_id=pid)
    assert [(p.activity, p.agent_role) for p in prov] == [
        ("verify", "verifier"),
        ("manual", "verifier"),
        ("correct", "verifier"),
        ("correct", "verifier"),
    ]
    assert prov[0].reason == "verify: matches the video"
    assert prov[2].reason == "correct: instructions,reps_per_side"
    assert [p.target_version for p in prov] == list(range(2, 6))
    assert prov[0].source_document_id == env.transcript


async def test_unverify_restores_machine(env):
    db, pid = env.db, PRIMARY_TEST_UUID
    rid = (
        await db.insert_exercise_prescription(
            {"name_as_spoken": "plank", "verification": "machine"}, patient_id=pid
        )
    )["id"]
    await db.set_exercise_verification(rid, patient_id=pid, verification="verified",
                                       agent_user="p")  # fmt: skip
    out = await db.set_exercise_verification(
        rid, patient_id=pid, verification="unverified", agent_user="p"
    )
    assert out["prescription"]["verification"] == "machine"


# ── links to further documents ────────────────────────────────────────────


async def test_links_check_role_offsets_and_confirmation(env):
    db, pid = env.db, PRIMARY_TEST_UUID
    rid = (await db.insert_exercise_prescription(_dead_bug(env), patient_id=pid))["id"]
    first = await db.link_exercise_source(
        rid, env.video, patient_id=pid, role="video", offset_start_s=4.0, offset_end_s=19.5,
        created_by="synthetic-test",
    )  # fmt: skip
    assert (first["role"], first["offset_start_s"], first["offset_end_s"]) == ("video", 4.0, 19.5)
    assert first["is_confirmed"] == 0
    again = await db.link_exercise_source(
        rid, env.video, patient_id=pid, role="video", offset_end_s=21.0, is_confirmed=True
    )
    assert again["id"] == first["id"]
    assert (again["offset_start_s"], again["offset_end_s"], again["is_confirmed"]) == (
        4.0, 21.0, 1,
    )  # fmt: skip
    kept = await db.link_exercise_source(rid, env.video, patient_id=pid, role="video")
    assert kept["is_confirmed"] == 1  # a confirmation is never undone here
    for kwargs, code in (
        ({"document_id": env.video, "role": "transcript"}, "role_does_not_match_document"),
        ({"document_id": env.labs, "role": "video"}, "role_does_not_match_document"),
        ({"document_id": env.video, "role": "audio"}, "unknown_code"),
        ({"document_id": env.video, "role": "video", "offset_start_s": 30.0},
         "end_before_start"),
        ({"document_id": 999_999, "role": "video"}, "source_not_found"),
    ):  # fmt: skip
        doc = kwargs.pop("document_id")
        with pytest.raises(ExerciseError) as exc:
            await db.link_exercise_source(rid, doc, patient_id=pid, **kwargs)
        assert exc.value.code == code
    transcript = await db.link_exercise_source(
        rid, env.transcript, patient_id=pid, role="transcript", offset_start_s=118.0
    )
    assert {r["role"] for r in await db.list_exercise_sources(patient_id=pid)} == {
        "video", "transcript",
    }  # fmt: skip
    assert await db.unlink_exercise_source(transcript["id"], patient_id=pid, deleted_by="t")
    assert not await db.unlink_exercise_source(transcript["id"], patient_id=pid, deleted_by="t")
    assert not await db.unlink_exercise_source(first["id"], patient_id=OTHER_UUID, deleted_by="t")
    assert [r["role"] for r in await db.list_exercise_sources(patient_id=pid, role="video")] == [
        "video"
    ]
    assert await db.list_exercise_sources(patient_id=OTHER_UUID) == []


# ── the read tool ─────────────────────────────────────────────────────────


async def _program(env) -> dict:
    db, pid = env.db, PRIMARY_TEST_UUID
    dead = await db.insert_exercise_prescription(_dead_bug(env), patient_id=pid)
    await db.link_exercise_source(dead["id"], env.video, patient_id=pid, role="video",
                                  offset_start_s=4.0, offset_end_s=19.5)  # fmt: skip
    walk = await db.insert_exercise_prescription(
        {"name_as_spoken": "monster walk s gumou", "exercise_code": "banded_side_step",
         "equipment": "odporová guma nad kolenami", "sets": 2, "steps": 10,
         "frequency_text": "každý druhý deň", "source_document_id": env.transcript,
         "source_offset_s": 300.0, "prescribed_date": "2027-03-04"},
        patient_id=pid,
    )  # fmt: skip
    blades = await db.insert_exercise_prescription(
        {"name_as_spoken": "stiahnutie lopatiek pri stene", "body_region":
         "scapula_shoulder_girdle", "reps": 8, "rest_s": 30, "verification": "machine"},
        patient_id=pid,
    )  # fmt: skip
    loose = await db.insert_exercise_prescription(
        {"name_as_spoken": "rozcvička podľa videa", "source_document_id": env.video},
        patient_id=pid,
    )
    return {"dead": dead, "walk": walk, "blades": blades, "loose": loose}


async def test_program_groups_by_region_with_sources_and_speakable(env):
    made = await _program(env)
    out = json.loads(await tool.exercise_program(env.ctx))
    assert "does not recommend" in out["note"] and "neodporúča" in out["note_sk"]
    assert out["count"] == 4 and out["unverified_count"] == 3
    assert [g["body_region"] for g in out["groups"]] == [
        "core", "scapula_shoulder_girdle", "hip", None,
    ]  # fmt: skip
    assert out["groups"][0]["label"] == {"sk": "Stred tela (core)", "en": "Core"}
    assert out["groups"][-1]["label"]["en"] == "Body region not stated"

    dead = out["groups"][0]["exercises"][0]
    assert dead["id"] == made["dead"]["id"] and dead["exercise_code"] == "dead_bug"
    assert dead["name"] == {"sk": "Chrobák (dead bug)", "en": "Dead bug"}
    assert dead["body_region_source"] == "stated"
    assert dead["side_label"]["en"] == "Alternating sides"
    assert dead["dose"] == {
        "sets": 3, "reps": None, "reps_per_side": 10, "hold_s": 5.0, "transition_s": 2.0,
        "rest_s": None, "steps": None,
    }  # fmt: skip
    assert dead["frequency"] == {"text": None, "per_week": 3.0}
    assert dead["unverified"] is True and dead["verification"] == "unverified"
    assert dead["unverified_reasons"] == ["spoken_transcript"]
    ref = dead["source_ref"]
    assert ref["document_id"] == env.transcript and ref["offset_s"] == 120.5
    assert ref["drive_url"] == "https://drive.google.com/file/d/synthExerciseDoc0001/view"
    assert ref["dashboard_url"] == f"https://oncofiles.com/dashboard#doc={env.transcript}"
    assert (ref["date"], ref["date_kind"]) == ("2027-03-04", "event")
    assert ref["evidence"].startswith("chrobák")
    assert ref["verification"] == "unverified"
    [video] = dead["videos"]
    assert video["document_id"] == env.video
    assert (video["offset_s"], video["offset_end_s"], video["is_confirmed"]) == (4.0, 19.5, False)
    assert video["drive_url"] == "https://drive.google.com/file/d/synthExerciseDoc0002/view"
    assert video["dashboard_url"] == f"https://oncofiles.com/dashboard#doc={env.video}"
    assert dead["transcripts"] == []

    sk, en = dead["speakable"]["sk"], dead["speakable"]["en"]
    assert sk.startswith("Chrobák (dead bug). Striedavo na oboch stranách. Poloha: ležanie")
    assert "3 série po 10 opakovaní na každú stranu." in sk
    assert "Výdrž 5 sekúnd. Prechod 2 sekundy." in sk
    assert "3-krát týždenne." in sk
    assert "Pokyny: Driek stále pritlačený k podložke. Pomaly a s výdychom." in sk
    assert "Chyby, ktorým sa vyhnúť: Neprehýbať sa v driekovej chrbtici." in sk
    assert sk.endswith("Tieto údaje zatiaľ nikto neoveril.")
    assert en.startswith("Dead bug. Alternate sides. Position: ležanie")
    assert "3 sets of 10 repetitions per side." in en
    assert "Hold 5 seconds. Transition 2 seconds." in en
    assert "3 times a week." in en and "Mistakes to avoid:" in en
    assert en.endswith("Nobody has checked these details yet.")

    blades = out["groups"][1]["exercises"][0]
    assert blades["unverified"] is False and blades["verification"] == "machine"
    assert blades["name"] == {"sk": "stiahnutie lopatiek pri stene",
                              "en": "stiahnutie lopatiek pri stene"}  # fmt: skip
    assert blades["source_ref"]["document_id"] is None
    assert blades["speakable"]["en"] == (
        "stiahnutie lopatiek pri stene. 8 repetitions. Rest 30 seconds."
    )

    walk = out["groups"][2]["exercises"][0]
    assert (walk["body_region"], walk["body_region_source"]) == ("hip", "exercise_code")
    assert "2 sets of 10 steps." in walk["speakable"]["en"]
    assert "2 série po 10 krokov." in walk["speakable"]["sk"]
    assert "Ako často: každý druhý deň." in walk["speakable"]["sk"]
    assert "Equipment: odporová guma nad kolenami." in walk["speakable"]["en"]

    loose = out["groups"][3]["exercises"][0]
    assert loose["unverified_reasons"] == ["video_frames"] and loose["unverified"] is True


async def test_program_filter_verification_and_soft_delete(env):
    made = await _program(env)
    only_hip = json.loads(await tool.exercise_program(env.ctx, body_region="hip"))
    assert only_hip["count"] == 1 and only_hip["groups"][0]["body_region"] == "hip"
    bad = json.loads(await tool.exercise_program(env.ctx, body_region="elbow"))
    assert bad["error"] == "unknown_body_region" and "elbow_wrist_hand" in bad["allowed"]
    await env.db.set_exercise_verification(
        made["dead"]["id"], patient_id=PRIMARY_TEST_UUID, verification="verified", agent_user="p"
    )
    await env.db.soft_delete_exercise_prescription(
        made["loose"]["id"], patient_id=PRIMARY_TEST_UUID, deleted_by="p"
    )
    out = json.loads(await tool.exercise_program(env.ctx))
    assert out["count"] == 3 and out["unverified_count"] == 1
    dead = out["groups"][0]["exercises"][0]
    assert dead["verification"] == "verified" and dead["unverified"] is False
    assert dead["verification_label"]["en"] == "verified by a person"
    assert "nikto neoveril" not in dead["speakable"]["sk"]


async def test_program_scope_admin_and_foreign_patient(env, admin):
    await _program(env)
    await env.db.insert_exercise_prescription(
        {"name_as_spoken": "výpady", "exercise_code": "lunge",
         "source_document_id": env.b_transcript},
        patient_id=OTHER_UUID,
    )  # fmt: skip
    with pytest.raises(ValueError, match="patient_slug"):
        await tool.exercise_program(env.ctx)  # admin without a slug
    other = json.loads(await tool.exercise_program(env.ctx, patient_slug=OTHER_SLUG))
    assert other["count"] == 1
    assert other["groups"][0]["exercises"][0]["exercise_code"] == "lunge"
    mine = json.loads(await tool.exercise_program(env.ctx, patient_slug=env.a_slug))
    assert mine["count"] == 4
    token = _verified_caller_is_admin.set(False)
    try:
        with pytest.raises(ValueError, match="access denied"):
            await tool.exercise_program(env.ctx, patient_slug=OTHER_SLUG)
        own = json.loads(await tool.exercise_program(env.ctx))
        assert own["count"] == 4
        assert "lunge" not in json.dumps(own)
    finally:
        _verified_caller_is_admin.reset(token)


async def test_empty_program(env):
    out = json.loads(await tool.exercise_program(env.ctx))
    assert out["count"] == 0 and out["groups"] == [] and out["note"]


# ── speakable (pure) ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "value, kind, lang, text",
    [
        (1, "sets", "sk", "1 séria"),
        (2, "sets", "sk", "2 série"),
        (5, "sets", "sk", "5 sérií"),
        (1, "sets", "en", "1 set"),
        (4, "reps", "en", "4 repetitions"),
        (2.5, "seconds", "sk", "2,5 sekundy"),
        (2.5, "seconds", "en", "2.5 seconds"),
        (1, "seconds", "sk", "1 sekunda"),
        (21, "steps", "sk", "21 krokov"),
    ],
)
def test_count_phrase(value, kind, lang, text):
    assert exercises.count_phrase(value, kind, lang) == text


@pytest.mark.parametrize(
    "per_week, sk, en",
    [
        (1, "Raz týždenne.", "Once a week."),
        (2, "2-krát týždenne.", "Twice a week."),
        (3.5, "3,5-krát týždenne.", "3.5 times a week."),
    ],
)
def test_speakable_frequency(per_week, sk, en):
    item = {"name": {"sk": "Drep", "en": "Squat"}, "frequency_per_week": per_week}
    assert exercises.speakable(item, "sk") == f"Drep. {sk}"
    assert exercises.speakable(item, "en") == f"Squat. {en}"


def test_speakable_reps_total_and_steps_alone():
    item = {"name": {"en": "Clamshell"}, "reps_per_side": 10, "reps": 20, "steps": 6}
    assert exercises.speakable(item, "en") == (
        "Clamshell. 10 repetitions per side, in total 20 repetitions. 6 steps."
    )
    assert exercises.speakable({"name_as_spoken": "kroky"}, "sk") == "kroky."


# ── registration ──────────────────────────────────────────────────────────


def test_tool_is_a_read_only_user_tool_with_titles_and_viewer_access():
    from oncofiles import sharing, sk_connector, tool_surface
    from oncofiles.server import mcp

    assert "exercise_program" in tool_surface.USER_TOOLS
    assert tool_surface.USER_TOOL_TITLES["exercise_program"]
    assert sk_connector.USER_TOOL_TITLES_SK["exercise_program"]
    assert "exercise_program" in sharing.VIEWER_TOOLS
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    ann = tools["exercise_program"].annotations
    assert ann.readOnlyHint is True and ann.destructiveHint is False


def test_the_store_never_deletes_a_row():
    from pathlib import Path

    import oncofiles.database._exercises as store

    text = Path(store.__file__).read_text(encoding="utf-8")
    assert "DELETE FROM" not in text.upper()


# ── back-links from a document to its exercises ───────────────────────────


async def test_exercises_of_document_names_source_and_linked_video(env):
    from oncofiles.tools.exercises import exercises_of_document

    db = env.db
    row = await db.insert_exercise_prescription(_dead_bug(env), patient_id=PRIMARY_TEST_UUID)
    await db.link_exercise_source(row["id"], env.video, patient_id=PRIMARY_TEST_UUID,
                                  role="video", offset_start_s=4.0)  # fmt: skip
    src = await exercises_of_document(db, PRIMARY_TEST_UUID, env.transcript)
    assert [(e["id"], e["role"], e["offset_s"]) for e in src] == [(row["id"], "source", 120.5)]
    vid = await exercises_of_document(db, PRIMARY_TEST_UUID, env.video)
    assert [(e["id"], e["role"], e["is_confirmed"]) for e in vid] == [(row["id"], "video", False)]
    assert vid[0]["name"]["sk"]
    assert await exercises_of_document(db, PRIMARY_TEST_UUID, env.labs) == []
    # another patient sees nothing of this patient's program
    assert await exercises_of_document(db, OTHER_UUID, env.transcript) == []


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("banded lateral steps", "banded_side_step"),
        ("lateral bridge hold", "side_plank"),
        ("side bridge", "side_plank"),
    ],
)
async def test_migration_135_aliases(db: Database, name, code):
    assert await db.match_exercise_code(name) == code
