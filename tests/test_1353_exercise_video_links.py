# ruff: noqa: F811  (the env / admin fixtures are imported from the program tests)
"""Exercise programs: links from prescribed exercises to the patient's videos (#1353).

Locks: the audio-transcript segment parser (times as printed, end = next
segment), whole-word folded matching, a spelling of two codes and a hit
inside a longer hit of another exercise never link, the file-name fallback,
no link to another patient's video, the operator tool (admin, slug, dry run
writes nothing, a real run stores unverified proposals once, never touches a
confirmed or a removed link, one activity_log row) and the read side
(``videos[].verification`` / ``match_reason``).

Everything is invented: imaginary spoken words, example ids, dates 2027.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from oncofiles import exercise_video_links as evl
from oncofiles.curated import video
from oncofiles.models import DocumentCategory
from oncofiles.tools import exercise_videos as linker
from oncofiles.tools import exercises as program_tool
from tests.helpers import PRIMARY_TEST_UUID, make_doc
from tests.test_1353_exercise_programs import (  # noqa: F401  (fixtures)
    OTHER_SLUG,
    OTHER_UUID,
    _dead_bug,
    admin,
    env,
)

SIDECAR = """## Video summary

- Duration: 95.0 s
- Audio: transcribed by the local speech-to-text model (3 segments, unverified)

## Frames

### 00:04

A person lies on a mat; the frame looks like a glute bridge.

## Audio transcript

Spoken words as heard by the local speech-to-text model: unverified, they may hold errors.

[00:02] Dobre, ideme na to.
[00:14] Teraz chrobák, ruka a opačná noha, pomaly.
[01:05] A potom kroky do strany s gumou, desať krokov.
"""


async def _video(db, pid, *, n: int, filename: str, text: str | None) -> int:
    doc = make_doc(
        file_id=f"gdrive:synthExerciseVid{n:04d}",
        gdrive_id=f"synthExerciseVid{n:04d}",
        filename=filename,
        original_filename=f"synthetic_{n}.mov",
        document_date=date(2027, 3, 5),
        institution="Unknown",
        category=DocumentCategory.VIDEO,
        mime_type="video/quicktime",
    )
    did = (await db.insert_document(doc, patient_id=pid)).id
    if text is not None:
        await db.save_ocr_page(did, 1, text, "curated-sidecar")
    return did


def _codes():
    return [
        {"code": "dead_bug", "name_sk": "Chrobák (dead bug)", "name_en": "Dead bug",
         "aliases": ["dead bug", "chrobák"]},
        {"code": "side_step", "name_sk": "Krok do strany", "name_en": "Side step",
         "aliases": ["kroky do strany"]},
        {"code": "banded_side_step", "name_sk": "Krok do strany s gumou",
         "name_en": "Banded side step", "aliases": ["kroky do strany s gumou"]},
        {"code": "glute_bridge", "name_sk": "Mostík", "name_en": "Glute bridge",
         "aliases": ["mostík", "bridge"]},
    ]  # fmt: skip


# ── pure rules ────────────────────────────────────────────────────────────


def test_audio_heading_is_the_video_sidecar_heading():
    assert evl.AUDIO_HEADING == video.AUDIO_HEADING


def test_segments_take_the_printed_times_and_end_at_the_next():
    segs = evl.audio_segments(SIDECAR)
    assert [(s.start_s, s.end_s) for s in segs] == [(2.0, 14.0), (14.0, 65.0), (65.0, None)]
    assert segs[1].text.startswith("Teraz chrobák")
    long = "## Audio transcript\n\n[120:05] a\n[1:02:03] b\n## Other\n[00:01] c\n"
    assert [(s.start_s, s.end_s) for s in evl.audio_segments(long)] == [
        (7205.0, None),  # the next one starts earlier: never a backwards range
        (3723.0, None),
    ]
    assert evl.audio_segments("[00:01] no section") == []
    assert evl.audio_segments(None) == []


def test_match_is_whole_word_and_a_longer_hit_wins():
    rows = [
        {"id": 1, "exercise_code": "dead_bug", "name_as_spoken": "chrobák"},
        {"id": 2, "exercise_code": "side_step", "name_as_spoken": "kroky do strany"},
        {"id": 3, "exercise_code": "banded_side_step", "name_as_spoken": "monster walk"},
        {"id": 4, "exercise_code": "glute_bridge", "name_as_spoken": "mostík"},
    ]
    videos = [{"id": 50, "filename": "20270305_Synthetic_Unknown_Video_Rozcvicka.mov",
               "text": SIDECAR}]  # fmt: skip
    got = [c.as_dict() for c in evl.propose(rows, videos, _codes())]
    assert got == [
        {"prescription_id": 1, "document_id": 50, "reason": evl.REASON_AUDIO,
         "start_s": 14.0, "end_s": 65.0},
        {"prescription_id": 3, "document_id": 50, "reason": evl.REASON_AUDIO,
         "start_s": 65.0, "end_s": None},
    ]  # fmt: skip
    # side_step is only said inside "kroky do strany s gumou"; the glute bridge
    # is only in a frame description (a model's words), never searched


def test_file_name_fallback_camel_case_and_uncoded_spoken_names():
    rows = [
        {"id": 1, "exercise_code": "glute_bridge", "name_as_spoken": "mostík"},
        {"id": 2, "exercise_code": None, "name_as_spoken": "lopatky k sebe"},
        {"id": 3, "exercise_code": None, "name_as_spoken": "rozcvička"},  # one word: never
    ]
    videos = [
        {"id": 701, "filename": "20270305_Synthetic_Unknown_Video_MostikALopatkyKSebe.mp4",
         "text": "## Video summary\n"},
        {"id": 702, "filename": "20270306_Synthetic_Unknown_Video_Rozcvicka.mp4", "text": ""},
    ]  # fmt: skip
    got = [(c.prescription_id, c.document_id, c.reason, c.start_s) for c in
           evl.propose(rows, videos, _codes())]  # fmt: skip
    expected = [(pid, 701, evl.REASON_FILE_NAME, None) for pid in (1, 2)]
    assert got == expected


def test_a_spelling_of_two_codes_is_never_used():
    codes = _codes() + [{"code": "x_other", "name_sk": "Iné", "name_en": "Other",
                         "aliases": ["mostík"]}]  # fmt: skip
    rows = [{"id": 1, "exercise_code": "glute_bridge", "name_as_spoken": "mostík"}]
    text = "## Audio transcript\n\n[00:03] Teraz mostík.\n"
    assert evl.propose(rows, [{"id": 9, "filename": "a.mov", "text": text}], codes) == []
    text = "## Audio transcript\n\n[00:03] Teraz bridge.\n"
    assert len(evl.propose(rows, [{"id": 9, "filename": "a.mov", "text": text}], codes)) == 1


def test_at_most_a_few_videos_per_exercise():
    rows = [{"id": 1, "exercise_code": "dead_bug", "name_as_spoken": "chrobák"}]
    videos = [{"id": i, "filename": f"v{i}.mov", "text": SIDECAR} for i in range(1, 12)]
    got = evl.propose(rows, videos, _codes())
    assert [c.document_id for c in got] == list(range(1, evl.MAX_VIDEOS_PER_EXERCISE + 1))


def test_reason_of_reads_only_this_linkers_tags():
    assert evl.reason_of(evl.created_by(evl.REASON_AUDIO)) == evl.REASON_AUDIO
    assert evl.reason_of("llm-exercise-v1/model") is None
    assert evl.reason_of("exercise-video-links-v1:made_up") is None
    assert evl.reason_of(None) is None


# ── the operator tool and the read side ──────────────────────────────────


async def _setup(env):
    db, pid = env.db, PRIMARY_TEST_UUID
    dead = await db.insert_exercise_prescription(_dead_bug(env), patient_id=pid)
    walk = await db.insert_exercise_prescription(
        {"name_as_spoken": "monster walk", "exercise_code": "banded_side_step",
         "source_document_id": env.transcript, "prescribed_date": "2027-03-04"},
        patient_id=pid,
    )  # fmt: skip
    vid = await _video(db, pid, n=1, filename="20270305_Synthetic_Unknown_Video_Cviky.mov",
                       text=SIDECAR)  # fmt: skip
    # another patient's video naming the same exercise: never linked
    foreign = await _video(
        db, OTHER_UUID, n=2, filename="20270305_Other_Unknown_Video_Chrobak.mov", text=SIDECAR
    )
    return dead, walk, vid, foreign


async def _rows(db, table: str) -> int:
    async with db.db.execute(f"SELECT COUNT(*) FROM {table}") as cur:
        return (await cur.fetchone())[0]


async def test_tool_needs_admin_and_a_slug(env):
    out = json.loads(await linker.exercise_video_links(env.ctx, patient_slug=env.a_slug))
    assert "requires admin" in out["error"]


async def test_dry_run_writes_nothing_and_a_real_run_links_once(env, admin):
    dead, walk, vid, foreign = await _setup(env)
    db = env.db
    assert json.loads(await linker.exercise_video_links(env.ctx, patient_slug=" "))["error"]
    before = await _rows(db, "exercise_sources")
    out = json.loads(await linker.exercise_video_links(env.ctx, patient_slug=env.a_slug))
    assert out["result"] == "previewed" and out["dry_run"] is True
    assert {(lk["prescription_id"], lk["document_id"], lk["start_s"], lk["end_s"])
            for lk in out["links"]} == {(dead["id"], vid, 14.0, 65.0),
                                        (walk["id"], vid, 65.0, None)}  # fmt: skip
    assert all(lk["document_id"] != foreign for lk in out["links"])
    assert out["counts"]["videos"] == 2  # the env fixture video has no text
    assert out["counts"]["videos_with_audio_transcript"] == 1
    assert out["counts"]["by_reason"] == {evl.REASON_AUDIO: 2}
    assert "chrob" not in json.dumps(out)  # ids and codes only, never spoken words
    assert await _rows(db, "exercise_sources") == before

    out = json.loads(await linker.exercise_video_links(env.ctx, patient_slug=env.a_slug,
                                                       dry_run=False))  # fmt: skip
    assert out["result"] == "linked" and out["counts"]["stored"] == 2
    links = await db.list_exercise_sources(patient_id=PRIMARY_TEST_UUID, role="video")
    assert {(lk["is_confirmed"], lk["created_by"]) for lk in links} == {
        (0, evl.created_by(evl.REASON_AUDIO))
    }
    async with db.db.execute(
        "SELECT patient_id, output_summary FROM activity_log WHERE tool_name = ?",
        (linker.TOOL,),
    ) as cur:
        audit = [dict(r) for r in await cur.fetchall()]
    assert len(audit) == 1 and audit[0]["patient_id"] == PRIMARY_TEST_UUID
    assert json.loads(audit[0]["output_summary"])["counts"]["stored"] == 2

    # read side: the program shows the proposal as unverified with its reason
    prog = json.loads(await program_tool.exercise_program(env.ctx, patient_slug=env.a_slug))
    items = {i["id"]: i for g in prog["groups"] for i in g["exercises"]}
    [shown] = items[dead["id"]]["videos"]
    assert shown["document_id"] == vid and shown["offset_s"] == 14.0
    assert shown["offset_end_s"] == 65.0
    assert (shown["verification"], shown["match_reason"]) == ("unverified", evl.REASON_AUDIO)
    assert shown["source_ref"]["dashboard_url"].endswith(f"#doc={vid}")

    # a person confirms one link and removes the other: a rerun touches neither
    dead_link = next(lk for lk in links if lk["exercise_prescription_id"] == dead["id"])
    walk_link = next(lk for lk in links if lk["exercise_prescription_id"] == walk["id"])
    await db.link_exercise_source(dead["id"], vid, patient_id=PRIMARY_TEST_UUID, role="video",
                                  is_confirmed=True)  # fmt: skip
    await db.unlink_exercise_source(walk_link["id"], patient_id=PRIMARY_TEST_UUID,
                                    deleted_by="person")  # fmt: skip
    again = json.loads(await linker.exercise_video_links(env.ctx, patient_slug=env.a_slug,
                                                         dry_run=False))  # fmt: skip
    assert again["links"] == [] and again["counts"]["stored"] == 0
    assert (again["counts"]["already_linked"], again["counts"]["removed_before"]) == (1, 1)
    live = await db.list_exercise_sources(patient_id=PRIMARY_TEST_UUID, role="video")
    assert [(lk["id"], lk["is_confirmed"], lk["offset_start_s"]) for lk in live] == [
        (dead_link["id"], 1, 14.0)
    ]
    prog = json.loads(await program_tool.exercise_program(env.ctx, patient_slug=env.a_slug))
    items = {i["id"]: i for g in prog["groups"] for i in g["exercises"]}
    assert items[dead["id"]]["videos"][0]["verification"] == "verified"

    # the other patient's run sees only its own video (nothing prescribed there)
    other = json.loads(await linker.exercise_video_links(env.ctx, patient_slug=OTHER_SLUG))
    assert other["links"] == [] and other["counts"]["videos"] == 1


async def test_real_run_waits_while_the_patient_is_busy(env, admin, monkeypatch):
    await _setup(env)
    from oncofiles.tools import curated

    monkeypatch.setattr(curated, "patient_work_reason", lambda pid, **kw: "run_active")
    out = json.loads(await linker.exercise_video_links(env.ctx, patient_slug=env.a_slug,
                                                       dry_run=False))  # fmt: skip
    assert out["error"] == "busy" and out["reason"] == "run_active"
    assert await env.db.list_exercise_sources(patient_id=PRIMARY_TEST_UUID, role="video") == []


async def test_video_texts_are_patient_scoped(env):
    await _setup(env)
    mine = await env.db.list_exercise_video_texts(patient_id=PRIMARY_TEST_UUID)
    assert [bool(v["text"]) for v in mine] == [True, False]  # newest first
    assert "## Audio transcript" in mine[0]["text"]
    from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL

    assert await env.db.list_exercise_video_texts(patient_id=NO_PATIENT_ACCESS_SENTINEL) == []


def test_tool_is_an_operator_write_tool():
    from oncofiles import tool_annotations, tool_surface

    assert "exercise_video_links" in tool_surface.OPERATOR_TOOLS
    assert "exercise_video_links" not in tool_surface.USER_TOOLS
    assert "exercise_video_links" in tool_annotations.WRITE_TOOLS


@pytest.mark.parametrize("path", ["src/oncofiles/exercise_video_links.py",
                                  "src/oncofiles/tools/exercise_videos.py"])  # fmt: skip
def test_no_model_call_and_no_delete(path):
    from pathlib import Path

    text = Path(__file__).resolve().parents[1].joinpath(path).read_text(encoding="utf-8")
    assert "llm.chat" not in text and "DELETE FROM" not in text.upper()
