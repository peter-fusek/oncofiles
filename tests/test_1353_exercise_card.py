"""#1353 dashboard card: GET /api/exercise-program and POST …/confirm.

Locks: the #867 ACL (foreign and unknown are the same 404, an admin reads but
gets 403 ``read_only`` on a write, so does the operator bearer), confirm as is,
a correction of the dose fields the card offers, the version conflict, the
validation refusals, one activity_log row per write, the demo twin's shape
equal to the real answer's, and the card's script (no innerHTML, every
data-action has its function, writes blocked in the demo, reading aloud
local) and markup (both languages).

Everything is invented: an imaginary therapist's words, dates 2027.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.responses import JSONResponse

from oncofiles import demo_dashboard, exercises, server
from oncofiles.database import Database
from oncofiles.models import DocumentCategory
from tests.dash_js import js_dates
from tests.helpers import PRIMARY_TEST_UUID, make_doc

A_UUID = PRIMARY_TEST_UUID
B_UUID = "00000000-0000-4000-8000-00000000c353"
A_EMAIL = "carer-ex-a@example.test"
B_EMAIL = "carer-ex-b@example.test"
ADMIN_EMAIL = "admin-ex@example.test"
SRC = Path(server.__file__).parent


@pytest.fixture
async def card(db: Database):
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ? WHERE patient_id = ?",
        ("ex-card-a", A_EMAIL, A_UUID),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) "
        "VALUES (?, ?, ?, ?)",
        (B_UUID, "ex-card-b", "Bea Invented", B_EMAIL),
    )
    await db.db.commit()
    doc = await db.insert_document(
        make_doc(
            file_id="gdrive:synthExerciseCard0001",
            gdrive_id="synthExerciseCard0001",
            filename="20270304_Synthetic_Unknown_Transcript_Visit.txt",
            document_date=date(2027, 3, 4),
            category=DocumentCategory.TRANSCRIPT,
            mime_type="text/plain",
        ),
        patient_id=A_UUID,
    )
    item = await db.insert_exercise_prescription(
        {
            "name_as_spoken": "chrobák",
            "exercise_code": "dead_bug",
            "body_region": "core",
            "side": "alternating",
            "position": "ležanie na chrbte",
            "equipment": "podložka",
            "sets": 3,
            "reps_per_side": 10,
            "hold_s": 5,
            "frequency_per_week": 3,
            "frequency_text": "ráno",
            "instructions": ["Driek pritlačený k podložke"],
            "mistakes": ["Neprehýbať sa v drieku"],
            "prescribed_date": "2027-03-04",
            "source_document_id": doc.id,
            "source_offset_s": 90.0,
        },
        patient_id=A_UUID,
    )
    return db, item


def _request(db, patient_id=None, *, body=None, headers=None) -> MagicMock:
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", **(headers or {})}
    request.app.state.fastmcp_server._lifespan_result = {"db": db, "files": None}
    request.json = AsyncMock(return_value=body if body is not None else {})
    return request


@contextmanager
def _caller(email, *, bearer=False, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=None if bearer else unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        yield


def _json(resp) -> dict:
    return json.loads(resp.body)


OPERATOR = {"authorization": "Bearer synthetic-operator"}


@pytest.fixture(autouse=True)
def _bearer(monkeypatch):
    # secrets_keys derives the audit hash key from the bearer at call time
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1353")


async def _get(db, patient_id, *, headers=None, **who):
    with _caller(**who):
        return await server.api_exercise_program(_request(db, patient_id, headers=headers))


async def _post(db, body, *, headers=None, **who):
    with _caller(**who):
        return await server.api_exercise_program_confirm(_request(db, body=body, headers=headers))


async def _activity(db) -> list[dict]:
    async with db.db.execute(
        "SELECT tool_name, input_summary, output_summary, caller_email_hash FROM activity_log "
        "WHERE tool_name = 'exercise_confirm' ORDER BY id"
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


# ── GET ───────────────────────────────────────────────────────────────────


async def test_caregiver_reads_the_program_like_the_tool(card):
    db, item = card
    resp = await _get(db, "ex-card-a", email=A_EMAIL)
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    out = _json(resp)
    assert out["count"] == 1 and out["unverified_count"] == 1
    ex = out["groups"][0]["exercises"][0]
    assert ex["id"] == item["id"] and ex["version"] == item["version"]
    assert ex["instructions"] == ["Driek pritlačený k podložke"]
    assert ex["unverified_reasons"] == ["spoken_transcript"]
    assert ex["source_ref"]["offset_s"] == 90.0
    assert set(ex["speakable"]) == {"sk", "en"}


async def test_foreign_and_unknown_patients_are_the_same_404(card):
    db, _ = card
    foreign = await _get(db, "ex-card-b", email=A_EMAIL)
    unknown = await _get(db, "no-such-patient", email=A_EMAIL)
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.body == unknown.body
    # the other caregiver sees their own empty program, never A's items
    assert _json(await _get(db, "ex-card-b", email=B_EMAIL))["count"] == 0


async def test_admin_and_operator_read_a_named_patient(card):
    db, _ = card
    admin = await _get(db, "ex-card-a", email=ADMIN_EMAIL, admin=True)
    assert admin.status_code == 200 and _json(admin)["count"] == 1
    operator = await _get(db, "ex-card-a", email=None, bearer=True, headers=OPERATOR)
    assert operator.status_code == 200 and _json(operator)["count"] == 1


async def test_unauthenticated_is_401(card):
    db, _ = card
    assert (await _get(db, "ex-card-a", email=None)).status_code == 401


def test_viewers_do_not_get_the_route():
    from oncofiles import sharing

    assert "/api/exercise-program" not in sharing.VIEWER_DASHBOARD_ROUTES
    assert "api_exercise_program" not in sharing.VIEWER_DASHBOARD_ROUTES


# ── POST confirm / correct ────────────────────────────────────────────────


async def test_confirm_as_is(card):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"]}  # fmt: skip
    resp = await _post(db, body, email=A_EMAIL)
    assert resp.status_code == 200
    out = _json(resp)
    assert out == {"status": "verified", "version": item["version"] + 1,
                   "verification": "verified"}  # fmt: skip
    again = await _post(db, {**body, "expected_version": out["version"]}, email=A_EMAIL)
    assert _json(again)["status"] == "already_verified"
    rows = await _activity(db)
    assert len(rows) == 2 and all(r["caller_email_hash"] for r in rows)
    assert A_EMAIL not in json.dumps(rows)
    assert json.loads(rows[0]["input_summary"])["prescription_id"] == item["id"]


async def test_correct_the_dose(card):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"],
            "corrections": {"sets": 4, "hold_s": 7.5, "frequency_text": "večer"}}  # fmt: skip
    resp = await _post(db, body, email=A_EMAIL)
    assert resp.status_code == 200 and _json(resp)["status"] == "corrected"
    row = await db.get_exercise_prescription(item["id"], patient_id=A_UUID)
    assert (row["sets"], row["hold_s"], row["frequency_text"]) == (4, 7.5, "večer")
    assert row["verification"] == "corrected"
    assert row["metadata"]["corrected_from"][-1]["fields"]["sets"] == 3
    logged = json.loads((await _activity(db))[0]["input_summary"])
    assert logged["fields"] == ["frequency_text", "hold_s", "sets"]
    # confirming a corrected item changes nothing
    again = await _post(
        db,
        {"patient_id": "ex-card-a", "prescription_id": item["id"],
         "expected_version": row["version"]},
        email=A_EMAIL,
    )  # fmt: skip
    assert _json(again)["status"] == "already_corrected"


async def test_version_conflict_writes_nothing(card):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"] + 5}  # fmt: skip
    resp = await _post(db, body, email=A_EMAIL)
    assert resp.status_code == 409
    assert _json(resp) == {"error": "conflict", "current_version": item["version"]}
    row = await db.get_exercise_prescription(item["id"], patient_id=A_UUID)
    assert row["verification"] == "unverified" and row["version"] == item["version"]
    assert await _activity(db) == []


@pytest.mark.parametrize(
    ("corrections", "code", "field"),
    [
        ({"sets": 0}, "out_of_range", "sets"),
        ({"sets": 51}, "out_of_range", "sets"),
        ({"hold_s": -1}, "out_of_range", "hold_s"),
        ({"position": "stoj"}, "not_correctable", "position"),
        ({"instructions": ["iné"]}, "not_correctable", "instructions"),
        ({}, "corrections_required", "corrections"),
        ({"sets": "tri"}, None, "sets"),
    ],
)
async def test_validation_refusals(card, corrections, code, field):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"], "corrections": corrections}  # fmt: skip
    resp = await _post(db, body, email=A_EMAIL)
    assert resp.status_code == 400
    out = _json(resp)
    assert out["field"] == field
    if code:
        assert out["error"] == code
    row = await db.get_exercise_prescription(item["id"], patient_id=A_UUID)
    assert row["version"] == item["version"]


@pytest.mark.parametrize(
    "bad",
    [
        {"prescription_id": None},
        {"prescription_id": "1"},
        {"prescription_id": True},
        {"expected_version": None},
        {"expected_version": 0},
    ],
)
async def test_malformed_bodies_are_400(card, bad):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"], **bad}  # fmt: skip
    assert (await _post(db, body, email=A_EMAIL)).status_code == 400


async def test_foreign_or_unknown_ids_are_the_one_404(card):
    db, item = card
    unknown_item = await _post(
        db, {"patient_id": "ex-card-a", "prescription_id": 999_999, "expected_version": 1},
        email=A_EMAIL,
    )  # fmt: skip
    # B's caregiver naming A's item through B's own patient: not found
    cross_item = await _post(
        db, {"patient_id": "ex-card-b", "prescription_id": item["id"], "expected_version": 1},
        email=B_EMAIL,
    )  # fmt: skip
    foreign_patient = await _post(
        db, {"patient_id": "ex-card-a", "prescription_id": item["id"], "expected_version": 1},
        email=B_EMAIL,
    )  # fmt: skip
    assert unknown_item.status_code == cross_item.status_code == foreign_patient.status_code == 404
    assert unknown_item.body == cross_item.body == foreign_patient.body
    row = await db.get_exercise_prescription(item["id"], patient_id=A_UUID)
    assert row["verification"] == "unverified"


async def test_admin_read_only_and_operator_bearer_get_read_only(card):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"]}  # fmt: skip
    admin = await _post(db, body, email=ADMIN_EMAIL, admin=True)
    operator = await _post(db, body, email=None, bearer=True, headers=OPERATOR)
    assert admin.status_code == operator.status_code == 403
    assert _json(admin)["error"] == _json(operator)["error"] == "read_only"
    row = await db.get_exercise_prescription(item["id"], patient_id=A_UUID)
    assert row["verification"] == "unverified"


async def test_cross_origin_post_is_refused(card):
    db, item = card
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"],
            "expected_version": item["version"]}  # fmt: skip
    with _caller(A_EMAIL):
        resp = await server.api_exercise_program_confirm(
            _request(db, body=body, headers={"origin": "https://evil.example", "host": "x.test"})
        )
    assert resp.status_code == 403


async def test_store_conflict_on_a_changed_version(card):
    db, item = card
    out = await db.set_exercise_verification(
        item["id"], patient_id=A_UUID, verification="verified", agent_user="t",
        expected_version=item["version"] + 1,
    )  # fmt: skip
    assert out == {"status": "conflict", "current_version": item["version"]}
    ok = await db.set_exercise_verification(
        item["id"], patient_id=A_UUID, verification="verified", agent_user="t",
        expected_version=item["version"],
    )  # fmt: skip
    assert ok["status"] == "verified"


def test_dashboard_correction_fields_are_correctable():
    assert exercises.DASHBOARD_CORRECTION_FIELDS <= exercises.CORRECTABLE_FIELDS


# ── demo twin ─────────────────────────────────────────────────────────────


def _shape(value):
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    return None


async def test_demo_twin_has_the_real_shape(card):
    db, _ = card
    real = _json(await _get(db, "ex-card-a", email=A_EMAIL))
    demo = demo_dashboard._exercise_program_demo()
    assert set(demo) == set(real)
    real_item = real["groups"][0]["exercises"][0]
    for group in demo["groups"]:
        assert set(group) == set(real["groups"][0])
        for ex in group["exercises"]:
            # demo rows add English twins of the therapist's words; nothing else
            assert set(ex) - set(demo_dashboard.EXERCISE_TWIN_KEYS) == set(real_item)
            assert set(ex["dose"]) == set(real_item["dose"])
            assert set(ex["frequency"]) - {"text_en"} == set(real_item["frequency"])
            assert set(ex["source_ref"]) == set(real_item["source_ref"])
            assert set(ex["speakable"]) == {"sk", "en"} and ex["speakable"]["sk"]
            assert ex["source_ref"]["dashboard_url"].startswith("https://oncofiles.com/demo#doc=")
            assert ex["prescribed_date"].startswith("2027")
    assert demo["count"] >= 3 and demo["unverified_count"] >= 1
    built = demo_dashboard.build([], "0.0.0")
    assert built["exercise_program"] == demo


# ── the card's script and markup ──────────────────────────────────────────


def _js_block() -> str:
    js = (SRC / "dashboard.js").read_text()
    start = js.index("// ── Exercise program (#1353)")
    end = js.index("function hasActivePatient()", start)
    return js[start:end]


ACTIONS = ("confirmExercise", "saveExerciseCorrection", "editExercise", "cancelExerciseEdit",
           "speakExercise", "openExerciseSource", "showExercise", "openExerciseLink",
           "saveExerciseLink", "cancelExerciseLink", "unlinkExerciseVideo")  # fmt: skip


def test_script_uses_no_innerhtml_and_every_action_exists():
    block = _js_block()
    assert "innerHTML" not in block and "insertAdjacentHTML" not in block
    js = (SRC / "dashboard.js").read_text()
    used = set(re.findall(r"'([A-Za-z]+)(?:\|[^']*)?'\)?\)?;?", block)) & set(ACTIONS)
    assert used == set(ACTIONS)
    for name in ACTIONS:
        assert re.search(rf"(async )?function {name}\(", js), name
    assert "await loadExerciseProgram();" in js
    assert "path === '/api/exercise-program'" in js


def test_writes_are_blocked_in_the_demo_and_reading_aloud_is_local():
    js = (SRC / "dashboard.js").read_text()
    blocked = js[
        js.index("var DEMO_BLOCKED_ACTIONS = {") : js.index(
            "};", js.index("var DEMO_BLOCKED_ACTIONS")
        )
    ]
    assert "confirmExercise: 1" in blocked and "saveExerciseCorrection: 1" in blocked
    assert "saveExerciseLink: 1" in blocked and "unlinkExerciseVideo: 1" in blocked
    assert "speakExercise: 1" not in blocked
    block = _js_block()
    assert "speechSynthesis" in block and "'sk-SK'" in block and "'en-GB'" in block
    speak = block[
        block.index("function speakExercise") : block.index("async function postExercise")
    ]
    assert "fetch(" not in speak and "apiFetch(" not in speak


def test_markup_has_both_languages():
    html = (SRC / "dashboard.html").read_text()
    start = html.index('id="exercise-card"')
    section = html[start : html.index("</section>", start)]
    assert 'data-sk="Cvičebný program" data-en="Exercise program"' in section
    for tag in re.findall(r"<(?:h2|p)[^>]*>", section):
        if "exercise-status" in tag:
            continue
        assert "data-sk=" in tag and "data-en=" in tag, tag
    block = _js_block()
    pairs = (
        ("Pokyny", "Instructions"),
        ("Chyby, ktorým sa vyhnúť", "Mistakes to avoid"),
        ("z prepisu, neoverené", "from a transcript, unverified"),
        ("Prečítať nahlas", "Read aloud"),
        ("Potvrdiť cvik", "Confirm exercise"),
        ("Upraviť", "Edit"),
    )
    for sk, en in pairs:
        assert f"'{sk}', '{en}'" in block, sk


async def test_real_answer_has_no_english_twins(card):
    """Real rows stay as spoken: the route never adds a ``*_en`` twin."""
    db, _ = card
    real = _json(await _get(db, "ex-card-a", email=A_EMAIL))
    for group in real["groups"]:
        for ex in group["exercises"]:
            assert not [k for k in ex if k.endswith("_en")]
            assert "text_en" not in ex["frequency"]


def test_demo_free_text_has_english_twins():
    demo = demo_dashboard._exercise_program_demo()
    items = [ex for g in demo["groups"] for ex in g["exercises"]]
    for ex in items:
        for key in ("position", "equipment"):
            if ex[key]:
                assert ex[f"{key}_en"] and ex[f"{key}_en"] != ex[key], key
        for key in ("instructions", "mistakes"):
            if ex[key]:
                assert len(ex[f"{key}_en"]) == len(ex[key]), key
                assert all(en != sk for en, sk in zip(ex[f"{key}_en"], ex[key], strict=True))
        if ex["frequency"]["text"]:
            assert ex["frequency"]["text_en"] != ex["frequency"]["text"]
        # read aloud in English uses the English twins, never the Slovak quotes
        for quote in ex["instructions"] + ex["mistakes"]:
            assert quote not in ex["speakable"]["en"]
            assert quote in ex["speakable"]["sk"]
        for quote in ex["instructions_en"] + ex["mistakes_en"]:
            assert quote in ex["speakable"]["en"]


def test_demo_source_is_cited_by_page_not_by_time():
    """The demo source is a one-page PDF: a page, never a recording time."""
    demo = demo_dashboard._exercise_program_demo()
    for g in demo["groups"]:
        for ex in g["exercises"]:
            assert ex["source_ref"]["page"] == 1
            assert ex["source_ref"]["offset_s"] is None


def test_source_chip_names_page_and_recording_time():
    block = _js_block()
    start = block.index("function exerciseSourceChip")
    chip = block[start : block.index("function exerciseEditForm")]
    assert "', strana '" in chip and "', page '" in chip
    assert "', čas '" in chip and "', at '" in chip
    # a bare "· 1:00" (no word) is gone; no separator dots (#1645 U-118)
    assert "' · '" not in chip


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_source_chip_renders_unambiguous_text():
    block = _js_block()
    start = block.index("    // The therapist's words stay")
    helpers = block[start : block.index("function exerciseEditForm")]
    script = (
        "var dashLang = 'en';"
        "function setI18n(el, sk, en) { el.sk = sk; el.en = en; return el; }"
        "var document = { createElement: function () { return {"
        "  setAttribute: function () {}, appendChild: function () {} }; } };"
        + js_dates()
        + helpers
        + "var out = [];"
        "function chip(ref) { var c = exerciseSourceChip({source_ref: ref}); return [c.sk, c.en]; }"
        "var label = {sk: 'Prepis návštevy', en: 'Visit transcript'};"
        "out.push(chip({document_id: 3, label: label, date: '2027-02-11', offset_s: 60}));"
        "out.push(chip({document_id: 3, label: label, offset_s: 3725}));"
        "out.push(chip({document_id: 3, label: label, date: '2027-02-11', page: 2}));"
        "out.push(chip({document_id: 3, label: label, page: 4, offset_s: 47}));"
        "out.push(chip({document_id: 3, label: label}));"
        "out.push(exerciseTwin({position: 'kľak', position_en: 'kneeling'}, 'position'));"
        "out.push(exerciseTwin({position: 'kľak'}, 'position'));"
        "console.log(JSON.stringify(out));"
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out[0] == [
        "Zdroj: prepis návštevy, 11. 2. 2027, čas 1:00",
        "From: Visit transcript, 11 Feb 2027, at 1:00",
    ]
    assert out[1] == [
        "Zdroj: prepis návštevy, čas 1:02:05",
        "From: Visit transcript, at 1:02:05",
    ]
    assert out[2] == [
        "Zdroj: prepis návštevy, 11. 2. 2027, strana 2",
        "From: Visit transcript, 11 Feb 2027, page 2",
    ]
    assert out[3] == ["Zdroj: prepis návštevy, čas 0:47", "From: Visit transcript, at 0:47"]
    assert out[4] == ["Zdroj: prepis návštevy", "From: Visit transcript"]
    assert out[5] == "kneeling" and out[6] == "kľak"


# ── a transcript / video detail links back to its exercises ───────────────


async def _detail(db, doc_id, patient_id, **who):
    request = _request(db, patient_id)
    request.path_params = {"doc_id": str(doc_id)}
    with _caller(**who):
        return await server.api_doc_detail(request)


async def test_doc_detail_lists_the_exercises_the_document_backs(card):
    db, item = card
    out = _json(await _detail(db, item["source_document_id"], "ex-card-a", email=A_EMAIL))
    assert [(e["id"], e["role"], e["offset_s"]) for e in out["exercises"]] == [
        (item["id"], "source", 90.0)
    ]
    foreign = await _detail(db, item["source_document_id"], "ex-card-b", email=B_EMAIL)
    assert foreign.status_code == 404


async def test_a_read_only_viewer_gets_no_exercise_links(card):
    db, _ = card
    with _caller(email="viewer-ex@example.test"):
        assert not await server._not_a_viewer(_request(db), db, A_UUID)
    with _caller(email=A_EMAIL):
        assert await server._not_a_viewer(_request(db), db, A_UUID)
    with _caller(email=None, bearer=True):
        assert await server._not_a_viewer(_request(db), db, A_UUID)


def test_card_renders_video_chips_and_a_document_back_link():
    js = (SRC / "dashboard.js").read_text()
    assert "li.id = 'exercise-' + String(ex.id)" in js
    assert "(ex.videos || []).forEach" in js
    assert "buildExerciseBackLinks(data)" in js and "'showExercise|'" in js


# ── linking a video to an exercise by hand ─────────────────────────────────


async def _link(db, body, **who):
    with _caller(**who):
        return await server.api_exercise_program_link(_request(db, body=body))


async def _video(db, patient_id=A_UUID, n=1):
    doc = await db.insert_document(
        make_doc(
            file_id=f"gdrive:synthExerciseVideo000{n}",
            gdrive_id=f"synthExerciseVideo000{n}",
            filename=f"20270304_Synthetic_Unknown_Video_Exercises{n}.mov",
            document_date=date(2027, 3, 4),
            category=DocumentCategory.VIDEO,
            mime_type="video/quicktime",
        ),
        patient_id=patient_id,
    )
    return doc.id


async def test_caregiver_links_and_unlinks_a_video(card):
    db, item = card
    vid = await _video(db)
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"], "document_id": vid}
    resp = await _link(db, body, email=A_EMAIL)
    assert resp.status_code == 200 and _json(resp) == {"status": "linked"}
    (link,) = await db.list_exercise_sources(patient_id=A_UUID, role="video")
    assert link["document_id"] == vid and link["is_confirmed"] == 1
    program = _json(await _get(db, "ex-card-a", email=A_EMAIL))
    (ex,) = program["groups"][0]["exercises"]
    assert [v["document_id"] for v in ex["videos"]] == [vid]
    resp = await _link(db, {**body, "unlink": True}, email=A_EMAIL)
    assert _json(resp) == {"status": "unlinked"}
    assert await db.list_exercise_sources(patient_id=A_UUID, role="video") == []


async def test_link_refuses_foreign_ids_other_categories_and_read_only_callers(card):
    db, item = card
    foreign_video = await _video(db, patient_id=B_UUID, n=2)
    body = {"patient_id": "ex-card-a", "prescription_id": item["id"], "document_id": foreign_video}
    assert (await _link(db, body, email=A_EMAIL)).status_code == 404
    lab = await db.insert_document(
        make_doc(file_id="gdrive:synthExerciseLab0001", gdrive_id="synthExerciseLab0001",
                 filename="20270304_Synthetic_Unknown_Labs_Blood.pdf",
                 category=DocumentCategory.LABS),
        patient_id=A_UUID,
    )  # fmt: skip
    resp = await _link(db, {**body, "document_id": lab.id}, email=A_EMAIL)
    assert resp.status_code == 400
    own = await _video(db, n=3)
    resp = await _link(db, {**body, "document_id": own}, email=ADMIN_EMAIL, admin=True)
    assert resp.status_code == 403
    resp = await _link(db, {**body, "document_id": own}, email=B_EMAIL)
    assert resp.status_code == 404
    assert await db.list_exercise_sources(patient_id=A_UUID, role="video") == []
