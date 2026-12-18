"""Exercise programs from visit transcripts (#1353 phase 2): local extraction.

Locks: every worked example verifies; the generic verifier drops a number
outside the evidence, a quote that is not on the page, an offset that is no
speaker line or comes after the evidence, a name nobody said, and never
guesses a body region; chatter gives nothing; the call goes through the
shared path with the caller code ``extract_exercise``; the jobs (admin only,
operator surface, transcripts only, preview writes nothing, a write stores
unverified rows linked to their transcript, re-running needs ``replace`` and
never touches a verified row, a page not assessed stores nothing, tenant
isolation, the off-switch, one activity_log row without values).

Everything is invented: an imaginary therapist's words, example document ids,
dates 2027 and later. The model is mocked.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from oncofiles import config, pre_store, tool_surface
from oncofiles.cloud_guard import CloudForbiddenError, local_only
from oncofiles.curated import llm, transcript
from oncofiles.curated import llm_extract_exercise as lx
from oncofiles.curated import verifier_exercise as vx
from oncofiles.persistent_oauth import _verified_caller_email, _verified_caller_is_admin
from oncofiles.tools import curated as cur
from oncofiles.tools import exercise_extract as tool
from tests.helpers import PRIMARY_TEST_UUID

OTHER_UUID = "00000000-0000-4000-8000-000000013532"
OTHER_SLUG = "other-exercise-extract"
DOB = "2027-01-02"  # invented
DAY = "2027-05-14"  # the invented visit date
DEAD_BUG, SIDE_STEP, WEIGHT_SHIFT, CHATTER, BRIDGE, SIDE_PLANK, WALL_SIT = (
    p for p, _ in lx.EXAMPLES
)
ANSWERS = dict(lx.EXAMPLES)
_VIEW_LINE = re.compile(r"^\[(?P<time>[^\]]+)\] Speaker (?P<spk>\S+): (?P<text>.*)$")
_NAMED_LINE = re.compile(r"^\[(?P<time>[^\]]+)\] (?P<name>[A-Z][a-z]+): (?P<text>.*)$")


def stored(view: str) -> str:
    """A worked-example page in the shape a recording app exports it: a
    numbered speaker's marker line, or a time and a renamed speaker."""
    out = []
    for line in view.split("\n"):
        if m := _VIEW_LINE.match(line):
            out += [f"Speaker {m['spk']} {m['time']}", m["text"]]
        elif m := _NAMED_LINE.match(line):
            out += [f"{m['time']} {m['name']}", m["text"]]
        else:
            out.append(line)
    return "\n".join(out)


def _example_answer(page: str) -> dict:
    return ANSWERS.get(page, {"exercises": []})


calls: list[dict] = []


def model_chat(system, user, info=None, **kw):
    """The mocked local model: the worked-example answer of the page it reads."""
    assert system == lx.SYSTEM_PROMPT
    calls.append(kw)
    if info is not None:
        info["finish_reason"] = "stop"
    return json.dumps(_example_answer(user.partition("\n")[2]), ensure_ascii=False)


def _index(page: str) -> vx.PageIndex:
    return vx.PageIndex(stored(page))


def _first(page: str) -> dict:
    """The one exercise item of a worked-example page."""
    (item,) = ANSWERS[page]["exercises"]
    return item


def _cand(**raw) -> dict:
    cand, why = lx.normalize_item({**lx._item(), **raw})
    assert cand is not None, why
    return cand


# ── prompt, examples, the verifier ──────────────────────────────────────


def test_every_worked_example_verifies_without_a_single_drop():
    assert lx.EXTRACTOR_VERSION == "llm-exercise-v5"
    assert lx.EXTRACTOR_VERSION.startswith(lx.EXTRACTOR_FAMILY)
    assert len(lx.SYSTEM_PROMPT) < lx.MAX_SYSTEM_PROMPT_CHARS
    items = 0
    for page, answer in lx.EXAMPLES:
        # the model's view of a stored transcript is the example page itself
        assert vx.model_text(vx.parse_turns(stored(page))) == page
        index = _index(page)
        for raw in answer["exercises"]:
            verdict = vx.verify_item(_cand(**raw), index=index)
            assert verdict.item is not None and not verdict.dropped, verdict.dropped
            item = verdict.item
            for field in ("sets", "reps", "reps_per_side", "steps", "hold_s", "transition_s",
                          "rest_s"):  # fmt: skip
                if raw.get(field) is not None:
                    assert item[field] == raw[field], field
            assert item["instructions"] == raw["instructions"]
            assert item["mistakes"] == raw["mistakes"]
            assert item["source_offset_s"] == vx.parse_offset(raw["offset"])
            items += 1
    assert items == len(
        ["dead bug", "side step", "weight shift", "bridge", "side plank", "wall sit"]
    )
    assert _example_answer(CHATTER) == {"exercises": []}


def test_prompt_and_context_size_guard():
    from oncofiles.curated import llm_extract_clinical as lc

    assert len(lx.SYSTEM_PROMPT) < lx.MAX_SYSTEM_PROMPT_CHARS
    cap = lx.MAX_SYSTEM_PROMPT_CHARS / lc.CHARS_PER_TOKEN
    assert cap + config.LLM_EXTRACT_ANSWER_BUDGET + lc.PAGE_TOKEN_ALLOWANCE < lc.CONTEXT_TOKENS


def test_speakers_are_not_labelled_by_role():
    """v3: the prompt never assumes a therapist label and keeps "never recommend"."""
    assert "NOT labelled by role" in lx.SYSTEM_PROMPT
    assert "Skip what the patient says" not in lx.SYSTEM_PROMPT
    assert "Never recommend, rank or add an exercise or a dose." in lx.SYSTEM_PROMPT
    # example 6: a NAMED patient asks for the exercise, "Speaker 2" doses it
    lines = SIDE_PLANK.split("\n")
    assert _NAMED_LINE.match(lines[0]) and "bočný plank" in lines[0]
    (item,) = ANSWERS[SIDE_PLANK]["exercises"]
    turn = next(line for line in lines if item["offset"] in line)
    assert "Speaker 2:" in turn
    turns = vx.parse_turns(stored(SIDE_PLANK))
    assert turns[0].label == "Marek" and turns[0].speaker is None


def test_examples_are_invented_dialogue_without_dates():
    for page, _ in lx.EXAMPLES:
        assert not re.search(r"\d{4}", page)  # no year, so no date


def test_a_number_outside_the_evidence_is_dropped_not_stored():
    raw = dict(_first(SIDE_STEP), sets=7, rest_s=45)  # never said
    verdict = vx.verify_item(_cand(**raw), index=_index(SIDE_STEP))
    assert verdict.item["sets"] is None and verdict.item["rest_s"] is None
    assert verdict.item["steps"] == 10  # said inside the evidence
    assert verdict.dropped == {"sets:not_in_evidence": 1, "rest_s:not_in_evidence": 1}
    assert verdict.item["dropped_fields"] == ["rest_s:not_in_evidence", "sets:not_in_evidence"]


def test_a_number_said_elsewhere_on_the_page_is_not_enough():
    # said in another turn of the page, but not inside this item's evidence
    raw = dict(_first(WEIGHT_SHIFT), sets=7)
    verdict = vx.verify_item(_cand(**raw), index=_index(WEIGHT_SHIFT))
    assert verdict.item["sets"] is None and verdict.dropped["sets:not_in_evidence"] == 1


def test_a_quote_not_on_the_page_is_dropped():
    raw = dict(_first(DEAD_BUG))
    raw["instructions"] = [*raw["instructions"], "Dýchajte pomaly do brucha."]  # never said
    raw["mistakes"] = ["Nezadržujte dych."]
    verdict = vx.verify_item(_cand(**raw), index=_index(DEAD_BUG))
    assert verdict.item["instructions"] == _first(DEAD_BUG)["instructions"]
    assert verdict.item["mistakes"] == []
    assert verdict.dropped == {"instructions:not_on_page": 1, "mistakes:not_on_page": 1}


def test_evidence_not_on_the_page_drops_the_item():
    raw = dict(_first(SIDE_STEP), evidence="urobte 12 krokov doprava")
    assert vx.verify_item(_cand(**raw), index=_index(SIDE_STEP)).dropped == {
        "evidence_not_on_page": 1
    }


def test_a_copied_time_or_speaker_label_does_not_break_a_quote():
    raw = dict(_first(WEIGHT_SHIFT))
    raw["evidence"] = "[00:11:40] Speaker 1: " + raw["evidence"].replace(
        " Prechod", " Speaker 1 00:11:55 Prechod"
    )
    verdict = vx.verify_item(_cand(**raw), index=_index(WEIGHT_SHIFT))
    assert verdict.item is not None and not verdict.dropped


@pytest.mark.parametrize(
    ("offset", "reason"),
    [
        ("00:07:10", "offset_not_a_turn"),  # no speaker line at that time
        ("00:07:27", "offset_after_evidence"),
        ("not a time", None),  # dropped before the verifier
    ],
)
def test_the_offset_must_be_a_speaker_line_at_or_before_the_evidence(offset, reason):
    raw = dict(_first(SIDE_STEP), offset=offset)
    if reason is None:
        assert lx.normalize_item({**lx._item(), **raw}) == (None, "bad_offset")
        return
    assert vx.verify_item(_cand(**raw), index=_index(SIDE_STEP)).dropped == {reason: 1}


def test_an_offset_long_before_the_evidence_is_dropped():
    page = "[00:00:05] Speaker 1: Začneme.\n" + DEAD_BUG.replace("00:03:", "00:09:")
    raw = dict(_first(DEAD_BUG), offset="00:00:05")
    verdict = vx.verify_item(_cand(**raw), index=_index(page))
    assert verdict.dropped == {"offset_too_early": 1}


def test_a_name_nobody_said_drops_the_item():
    raw = dict(_first(SIDE_STEP), name_as_spoken="výpady vpred")
    assert vx.verify_item(_cand(**raw), index=_index(SIDE_STEP)).dropped == {"name_not_spoken": 1}


def test_chatter_gives_nothing_even_when_the_model_invents_an_item():
    raw = {"name_as_spoken": "drepy", "sets": 3, "evidence": "3 dni sme hrabali lístie",
           "offset": "00:00:07"}  # fmt: skip
    verdict = vx.verify_item(_cand(**raw), index=_index(CHATTER))
    assert verdict.item is None and verdict.dropped == {"name_not_spoken": 1}


def test_body_region_only_when_said_and_matching_one_label():
    page = "[00:01:00] Na koleno: mostík, 2 série po 8 opakovaní."
    base = {"name_as_spoken": "mostík", "sets": 2, "reps": 8, "offset": "00:01:00",
            "evidence": "mostík, 2 série po 8 opakovaní."}  # fmt: skip
    said = vx.verify_item(_cand(**base, body_region_spoken="koleno"), index=vx.PageIndex(page))
    assert said.item["body_region"] == "knee" and not said.dropped
    none = vx.verify_item(_cand(**base), index=vx.PageIndex(page))
    assert none.item["body_region"] is None  # never guessed from the exercise
    unsaid = vx.verify_item(_cand(**base, body_region_spoken="bedro"), index=vx.PageIndex(page))
    assert unsaid.item["body_region"] is None
    assert unsaid.dropped == {"body_region:not_spoken": 1}
    assert vx.body_region_of("chrbát") is None  # no label says it: no region
    assert vx.body_region_of("Lower back") == "lumbar_spine"


def test_a_side_nobody_said_is_dropped():
    raw = dict(_first(DEAD_BUG), side="left", instructions=[])
    page = DEAD_BUG.replace("pravú ruku a ľavú nohu", "ruku a nohu")
    verdict = vx.verify_item(_cand(**raw), index=_index(page))
    assert verdict.item["side"] is None and verdict.dropped == {"side:not_spoken": 1}


def test_parse_marker_reads_every_transcript_shape():
    speaker_first = transcript.parse_marker("Speaker 4 00:01:15")
    time_first = transcript.parse_marker("00:01:15 Speaker 4")
    assert speaker_first == time_first
    assert (speaker_first.seconds, speaker_first.speaker) == (75, 4)
    bracket = transcript.parse_marker("[01:15] Ďalej.")
    assert bracket == transcript.Marker(75, None, "Ďalej.")
    assert transcript.parse_marker("Ďalej o 10:15.") is None
    assert transcript.parse_marker("[00:61] x") is None


# ── the call path ───────────────────────────────────────────────────────


# ── llm-exercise-v4: JSON only, evidence of verbatim pieces (verifier v3) ──

PIECE_A = "Posledné bude drep pri stene, oprite sa chrbtom o stenu."
PIECE_B = "vydržte dole 20 sekúnd, potom hore."
PIECE_C = "Spravte 5 opakovaní, 3x týždenne."


def _wall_sit(**raw) -> vx.Verdict:
    return vx.verify_item(_cand(**dict(_first(WALL_SIT), **raw)), index=_index(WALL_SIT))


def test_prompt_says_json_only_and_describes_pieces():
    assert vx.VERIFIER_VERSION == 4
    assert "JSON only" in lx.SYSTEM_PROMPT
    assert "no text" in lx.SYSTEM_PROMPT and '" ... "' in lx.SYSTEM_PROMPT
    assert any(" ... " in it["evidence"] for _, a in lx.EXAMPLES for it in a["exercises"])


def test_evidence_of_pieces_is_accepted_and_counted():
    verdict = _wall_sit()
    assert verdict.item is not None and not verdict.dropped
    item = verdict.item
    assert item["evidence_pieces"] == 3
    assert item["evidence"] == f"{PIECE_A} ... {PIECE_B} ... {PIECE_C}"
    assert item["reps"] == 5
    assert item["hold_s"] == 20
    assert item["frequency_per_week"] == 3
    assert item["source_offset_s"] == vx.parse_offset("00:26:02")
    row = tool._prescription(item, document_id=1, day=DAY, extracted_by="x")
    assert row["metadata"]["evidence_pieces"] == 3


def test_one_passage_counts_one_piece_and_stores_no_key():
    item = vx.verify_item(_cand(**_first(SIDE_STEP)), index=_index(SIDE_STEP)).item
    assert item["evidence_pieces"] == 1
    row = tool._prescription(item, document_id=1, day=DAY, extracted_by="x")
    assert "evidence_pieces" not in row["metadata"]


def test_a_plain_ellipsis_and_copied_labels_still_split():
    evidence = f"[00:26:02] Speaker 1: {PIECE_A}...{PIECE_B}… Speaker 1: {PIECE_C}"
    verdict = _wall_sit(evidence=evidence)
    assert verdict.item is not None and verdict.item["evidence_pieces"] == 3


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (f"{PIECE_B} ... {PIECE_A} ... {PIECE_C}", "evidence_not_on_page"),  # out of order
        (f"{PIECE_A} ... vydržte dole 30 sekúnd, potom hore.", "evidence_not_on_page"),
        (f"{PIECE_A} ... drep si dajte 5-krát do týždňa", "evidence_not_on_page"),  # paraphrase
        (f"{PIECE_A} ... 20 sekúnd ... {PIECE_C}", "evidence_piece_too_short"),
        (
            " ... ".join([PIECE_A, "A nohy kam?", PIECE_B, PIECE_C, PIECE_C]),
            "evidence_too_many_pieces",
        ),
    ],
)
def test_refused_piece_evidence(evidence, reason):
    assert _wall_sit(evidence=evidence).dropped == {reason: 1}


def test_pieces_outside_the_window_are_refused():
    start = vx.parse_offset("00:26:03")
    filler = "\n".join(
        f"[{vx.hms(start + k)}] Speaker 2: Ešte jedna otázka k tomu." for k in range(14)
    )
    lines = WALL_SIT.split("\n")
    page = "\n".join([lines[0], filler, *(ln.replace("00:26:", "00:27:") for ln in lines[1:])])
    index = _index(page)
    raw = dict(_first(WALL_SIT))
    assert vx.verify_item(_cand(**raw), index=index).dropped == {"evidence_not_on_page": 1}
    # the same pieces within the window pass on the original page
    assert vx.verify_item(_cand(**raw), index=_index(WALL_SIT)).item is not None


def test_a_number_outside_the_pieces_is_dropped():
    # 3 is said in the page (``3x týždenne``) but only the first two pieces are quoted
    verdict = _wall_sit(evidence=f"{PIECE_A} ... {PIECE_B}")
    assert verdict.item is not None and verdict.item["evidence_pieces"] == 2
    assert verdict.item["hold_s"] == 20
    assert verdict.item["reps"] is None and verdict.item["frequency_per_week"] is None
    assert verdict.dropped == {"reps:not_in_evidence": 1, "frequency_per_week:not_in_evidence": 1}


def test_a_number_across_a_separator_is_never_joined():
    # "sekúnd...5" must not read as a number glued to the dots
    verdict = _wall_sit(evidence=f"{PIECE_B}...{PIECE_C}", offset="00:26:20")
    assert verdict.item is not None
    assert (verdict.item["hold_s"], verdict.item["reps"]) == (20, 5)


@pytest.mark.parametrize("offset", ["00:26:10", "00:26:20"])
def test_the_offset_of_pieces_is_the_first_piece_turn(offset):
    # a later turn than the first piece's; and one passage may be introduced
    # by an earlier turn, pieces may not
    assert _wall_sit(offset=offset).dropped == {"offset_after_evidence": 1}
    page_text = "[00:25:58] Speaker 1: Teraz ešte jedno.\n" + WALL_SIT
    raw = dict(_first(WALL_SIT), offset="00:25:58")
    assert vx.verify_item(_cand(**raw), index=_index(page_text)).dropped == {"offset_too_early": 1}


def test_a_long_reasoning_answer_with_a_fenced_object_still_parses():
    """The production shape (prose, a numbered list quoting times, then a
    fenced JSON object) is still read by the shared parser; v4 asks for JSON
    only so it should not appear."""
    item = json.dumps(_first(WALL_SIT), ensure_ascii=False)
    raw = (
        'Analýza:\n1. [00:26:02] meno\n2. [00:26:20] dávka\n```json\n{"exercises": ['
        + item
        + "]}\n```"
    )
    parsed = lx.parse_answer(raw)
    assert len(parsed["exercises"]) == 1


def test_caller_code_routes_to_the_clinical_extractor_model():
    assert "extract_exercise" in llm.CALLERS
    assert llm.CALLER_TASKS["extract_exercise"] == "extract_clinical"


def test_extract_document_on_a_stored_transcript():
    calls.clear()
    text = "\n".join(stored(p) for p in (CHATTER, DEAD_BUG, SIDE_STEP, WEIGHT_SHIFT))
    pages = [(1, text)]
    with local_only("test"):
        out = lx.extract_document(pages, chat=_split_chat)
    assert {i["name_as_spoken"] for i in out["items"]} == {
        "mŕtvy chrobák", "úkroky do strany", "presun váhy v stoji",
    }  # fmt: skip
    assert out["pages_not_assessed"] == [] and out["dropped"] == {}
    assert calls and all(kw["caller"] == "extract_exercise" for kw in calls)


def test_extraction_refuses_outside_local_only():
    with pytest.raises(CloudForbiddenError):
        lx.extract_page(stored(DEAD_BUG), page_number=1, chat=model_chat)


def test_an_unparseable_answer_leaves_the_page_not_assessed():
    def garbage(system, user, info=None, **kw):
        if info is not None:
            info["finish_reason"] = "stop"
        return "sorry"

    with local_only("test"):
        out = lx.extract_document([(1, stored(DEAD_BUG))], chat=garbage)
    assert out["pages_not_assessed"] == [1] and out["items"] == []


# ── the jobs ────────────────────────────────────────────────────────────


async def _doc(db, doc_id, pid, page, category="transcript"):
    meta = {"ocr_engine": "text", "curated": {"sidecar_id": f"s{doc_id}"}}
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, gdrive_id, structured_metadata, document_date) "
        "VALUES (?, ?, ?, ?, ?, 'text/plain', 1, ?, ?, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"visit{doc_id}.txt", f"visit{doc_id}.txt", category, pid,
         f"g{doc_id}", json.dumps(meta), DAY),
    )  # fmt: skip
    await db.save_ocr_page(doc_id, 1, page, "curated-sidecar")
    await db.db.commit()


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
async def env(db, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://local.invalid/v1")
    monkeypatch.setattr(config, "LOCAL_LLM_MODEL", "mock-model")
    monkeypatch.setattr(config, "LLM_EXERCISE_EXTRACT_DISABLED", False)
    monkeypatch.setattr(llm, "chat", model_chat)
    monkeypatch.setattr(cur, "_reocr_jobs", {})
    monkeypatch.setattr(cur, "_readme_births", {PRIMARY_TEST_UUID: {DOB}, OTHER_UUID: {DOB}})
    copies: list[str] = []

    def fake_copy(db, job):  # the in-memory test DB has no file to copy
        copies.append(job)
        return f"oncofiles-copy-{len(copies)}-{job}.db"

    monkeypatch.setattr(pre_store, "make_copy", fake_copy)
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_UUID, OTHER_SLUG, "Other Invented"),
    )
    await _doc(
        db, 9001, PRIMARY_TEST_UUID, "\n".join(stored(p) for p in (CHATTER, DEAD_BUG, SIDE_STEP))
    )
    await _doc(db, 9002, PRIMARY_TEST_UUID, stored(WEIGHT_SHIFT))
    await _doc(db, 9003, PRIMARY_TEST_UUID, stored(DEAD_BUG), category="report")
    await _doc(db, 9004, OTHER_UUID, stored(WEIGHT_SHIFT))
    async with db.db.execute(
        "SELECT slug FROM patients WHERE patient_id = ?", (PRIMARY_TEST_UUID,)
    ) as c:
        slug = (await c.fetchone())[0]
    token = _verified_caller_is_admin.set(True)
    calls.clear()
    yield {"db": db, "ctx": _Ctx(db), "slug": slug, "copies": copies}
    _verified_caller_is_admin.reset(token)


def _split_chat(system, user, info=None, **kw):
    """Two examples on one page: answer each example the page holds."""
    calls.append(kw)
    if info is not None:
        info["finish_reason"] = "stop"
    items = [it for page, a in lx.EXAMPLES if page in user for it in a["exercises"]]
    return json.dumps({"exercises": items}, ensure_ascii=False)


async def _run(env, *ids, **kw) -> dict:
    out = json.loads(await tool.curated_exercise_extract(env["ctx"], list(ids), env["slug"], **kw))
    if "task" not in cur._reocr_jobs.get(PRIMARY_TEST_UUID, {}):
        return out
    await asyncio.wait_for(cur._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    return cur._reocr_jobs[PRIMARY_TEST_UUID]


async def _rows(db, pid=PRIMARY_TEST_UUID, **kw):
    return await db.list_exercise_prescriptions(patient_id=pid, **kw)


async def _counts(db):
    out = {}
    for table in ("exercise_prescriptions", "exercise_sources", "activity_log"):
        async with db.db.execute(f"SELECT COUNT(*) FROM {table}") as c:  # noqa: S608
            out[table] = (await c.fetchone())[0]
    return out


async def test_preview_writes_nothing_and_reports_counts_only(env, monkeypatch):
    monkeypatch.setattr(llm, "chat", _split_chat)
    db = env["db"]
    before = await _counts(db)
    out = json.loads(
        await tool.curated_exercise_extract_preview(env["ctx"], [9001, 9002], env["slug"])
    )
    assert out["kind"] == "exercise_preview" and out["dry_run"] is True
    assert "exercise_preview" in cur._NO_WRITE_KINDS
    await asyncio.wait_for(cur._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = cur._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    docs = {d["document_id"]: d for d in job["report"]["documents"]}
    assert docs[9001]["kept"] == 2 and docs[9002]["kept"] == 1
    assert docs[9001]["mapped_to_code"] == 2 and docs[9001]["existing_rows"] == 0
    assert job["report"]["totals"]["kept"] == 3
    assert await _counts(db) == before and env["copies"] == []
    dumped = json.dumps(job["report"], ensure_ascii=False)
    assert "chrobák" not in dumped and "Pokrčte" not in dumped  # counts, never quotes


async def test_a_write_stores_unverified_rows_linked_to_their_transcript(env, monkeypatch):
    monkeypatch.setattr(llm, "chat", _split_chat)
    db = env["db"]
    token = _verified_caller_email.set("admin@example.test")
    try:
        job = await _run(env, 9001, dry_run=False)
    finally:
        _verified_caller_email.reset(token)
    assert job["state"] == "done", job
    assert env["copies"] == ["exercise"] and job["pre_store"].endswith("-exercise.db")
    rows = await _rows(db, source_document_id=9001)
    assert {r["exercise_code"] for r in rows} == {"dead_bug", "banded_side_step"}
    for r in rows:
        assert r["verification"] == "unverified"
        assert "spoken_transcript" in r["unverified_reasons"]
        assert r["extracted_by"] == "llm-exercise-v5/mock-model"
        assert r["prescribed_date"] == DAY and r["page_number"] == 1
    side = next(r for r in rows if r["exercise_code"] == "banded_side_step")
    assert (side["sets"], side["steps"], side["side"]) == (2, 10, "both")
    assert side["source_offset_s"] == vx.parse_offset("00:07:09")
    dead = next(r for r in rows if r["exercise_code"] == "dead_bug")
    assert dead["reps_per_side"] is None  # a spoken range is never one number
    assert dead["metadata"]["dose_as_spoken"] == "3-4x na každú stranu"
    links = await db.list_exercise_sources(patient_id=PRIMARY_TEST_UUID)
    assert {(lk["document_id"], lk["role"]) for lk in links} == {(9001, "transcript")}
    assert {lk["offset_start_s"] for lk in links} == {r["source_offset_s"] for r in rows}
    async with db.db.execute(
        "SELECT agent_id, input_summary, output_summary FROM activity_log "
        "WHERE tool_name = 'curated_exercise_extract'"
    ) as c:
        (log,) = [dict(r) for r in await c.fetchall()]
    assert "admin@example.test" not in json.dumps(log)
    assert json.loads(log["input_summary"])["document_ids"] == [9001]
    assert json.loads(log["output_summary"])["stored"]["inserted"] == 2
    assert "chrobák" not in json.dumps(log, ensure_ascii=False)


async def test_rerun_needs_replace_and_never_touches_a_verified_row(env, monkeypatch):
    monkeypatch.setattr(llm, "chat", _split_chat)
    db = env["db"]
    assert (await _run(env, 9001, dry_run=False))["state"] == "done"
    first = await _rows(db, source_document_id=9001)
    dead = next(r for r in first if r["exercise_code"] == "dead_bug")
    await db.set_exercise_verification(
        dead["id"], patient_id=PRIMARY_TEST_UUID, verification="verified", agent_user="test"
    )
    again = await _run(env, 9001, dry_run=False)
    (entry,) = again["report"]["documents"]
    assert entry["result"] == "skipped" and entry["reason"] == "already_extracted"
    assert len(await _rows(db, source_document_id=9001)) == 2

    replaced = await _run(env, 9001, dry_run=False, replace=True)
    (entry,) = replaced["report"]["documents"]
    assert entry["result"] == "stored", entry
    assert entry["stored"]["kept_verified"] == 1 and entry["stored"]["inserted"] == 1
    assert entry["stored"]["replaced_removed"] == 1
    live = await _rows(db, source_document_id=9001)
    assert sorted(r["exercise_code"] for r in live) == ["banded_side_step", "dead_bug"]
    assert next(r for r in live if r["id"] == dead["id"])["verification"] == "verified"
    every = await _rows(db, source_document_id=9001, include_deleted=True)
    gone = [r for r in every if r["deleted_at"]]
    assert [r["deleted_by"] for r in gone] == ["replace by llm-exercise-v5"]


async def test_a_page_not_assessed_stores_nothing(env, monkeypatch):
    def garbage(system, user, info=None, **kw):
        if info is not None:
            info["finish_reason"] = "stop"
        return "no json here"

    monkeypatch.setattr(llm, "chat", garbage)
    job = await _run(env, 9002, dry_run=False)
    (entry,) = job["report"]["documents"]
    assert entry["result"] == "skipped" and entry["pages_not_assessed"] == [1]
    assert await _rows(env["db"]) == []


async def test_only_transcripts_and_only_this_patient(env):
    db = env["db"]
    job = await _run(env, 9002, 9003, 9004, dry_run=False)
    docs = {d["document_id"]: d for d in job["report"]["documents"]}
    assert docs[9003]["reason"] == "not_a_transcript"
    assert docs[9004]["reason"] == "not_found"  # another patient's id looks unknown
    assert docs[9002]["result"] == "stored"
    assert [r["exercise_code"] for r in await _rows(db)] == ["lateral_weight_shift_hold"]
    assert await _rows(db, pid=OTHER_UUID) == []
    only_other = json.loads(
        await tool.curated_exercise_extract(env["ctx"], [9003], env["slug"], dry_run=False)
    )
    assert only_other["status"] == "nothing to do"


async def test_refusals(env, monkeypatch):
    ctx, slug = env["ctx"], env["slug"]
    out = json.loads(await tool.curated_exercise_extract(ctx, [9001], None))
    assert out["error"] == "patient_slug_required"
    out = json.loads(await tool.curated_exercise_extract(ctx, list(range(1, 12)), slug))
    assert out["error"] == "too_many"
    monkeypatch.setattr(config, "LLM_EXERCISE_EXTRACT_DISABLED", True)
    out = json.loads(await tool.curated_exercise_extract_preview(ctx, [9001], slug))
    assert out["error"] == "feature_disabled"
    monkeypatch.setattr(config, "LLM_EXERCISE_EXTRACT_DISABLED", False)
    token = _verified_caller_is_admin.set(False)
    try:
        out = json.loads(await tool.curated_exercise_extract(ctx, [9001], slug, dry_run=False))
    finally:
        _verified_caller_is_admin.reset(token)
    assert out["error"] == "forbidden"
    monkeypatch.setattr(cur, "_readme_births", {})
    monkeypatch.setattr(cur, "_birth_dates", lambda pid: set())
    out = json.loads(await tool.curated_exercise_extract(ctx, [9001], slug, dry_run=False))
    assert out["error"] == "no_birth_date"
    assert PRIMARY_TEST_UUID not in cur._reocr_jobs and env["copies"] == []


def test_operator_surface_and_prestore_kind():
    for name in ("curated_exercise_extract", "curated_exercise_extract_preview"):
        assert name in tool_surface.OPERATOR_TOOLS and name not in tool_surface.USER_TOOLS
    assert "exercise" in pre_store.JOBS
    assert pre_store.NAME_RE.fullmatch("oncofiles-20270101T000000000000Z-exercise.db")


# ── dry-run A/B overrides and per-part diagnostics (llm-exercise-v3) ────


def _counting_chat(system, user, info=None, **kw):
    """The example answers, with completion tokens like a real server."""
    answer = _split_chat(system, user, info=info, **kw)
    if info is not None:
        info["completion_tokens"] = 7
    return answer


def test_part_diagnostics_of_an_unsplit_page():
    with local_only("test"):
        out = lx.extract_document([(1, stored(DEAD_BUG))], chat=_counting_chat)
    parts = out["page_diagnostics"]["1"]["parts"]
    (part,) = parts
    shape = part.pop("answer")  # the masked answer shape (test_1353_exercise_answer_shape)
    assert part == {"items_returned": 1, "completion_tokens": 7, "finish": "stop"}
    assert shape["field"] == "content" and shape["top_level"] == "object"


def test_part_diagnostics_show_each_empty_part_of_a_split_page():
    turns = 60  # more than the proactive split's line count, all before the example
    filler = [f"[{vx.hms(m * 20)}] Speaker 2: Dobre." for m in range(turns)]
    page = "\n".join([*filler, SIDE_PLANK])
    with local_only("test"):
        out = lx.extract_document([(1, stored(page))], chat=_counting_chat)
    diag = out["page_diagnostics"]["1"]
    assert diag["split"] is True and diag["split_trigger"] == "proactive"
    parts = diag["parts"]
    assert len(parts) == diag["chunk_count"] > 1
    assert all(p["finish"] == "stop" and p["completion_tokens"] == 7 for p in parts)
    *empty, last = [p["items_returned"] for p in parts]
    assert not any(empty) and last
    dumped = json.dumps(diag, ensure_ascii=False)
    assert "plank" not in dumped and "Marek" not in dumped  # counts and codes only


async def test_preview_overrides_are_echoed_and_sent(env, monkeypatch):
    seen: list[str] = []

    async def allowed(model):
        seen.append(model)
        return None

    monkeypatch.setattr(cur, "_model_override_refusal", allowed)
    monkeypatch.setattr(llm, "chat", _split_chat)
    out = json.loads(
        await tool.curated_exercise_extract_preview(
            env["ctx"],
            [9002],
            env["slug"],
            thinking="on",
            reasoning_marker="off",
            timeout_s=120,
            model="bench-model",
        )  # fmt: skip
    )
    assert out["kind"] == "exercise_preview", out
    await asyncio.wait_for(cur._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = cur._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["state"] == "done", job
    settings = job["report"]["settings"]
    assert settings["thinking"] == "on" and settings["reasoning_marker"] == "off"
    assert settings["timeout_s"] == 120 and settings["model"] == "bench-model"
    assert settings["overrides"] == {
        "thinking": "on", "reasoning_marker": "off", "timeout_s": 120, "model": "bench-model",
    }  # fmt: skip
    assert seen == ["bench-model"]
    assert calls and all(kw["model"] == "bench-model" and kw["thinking"] is True for kw in calls)
    assert all(kw["timeout"] == 120 and kw["reasoning_marker"] is False for kw in calls)
    (doc,) = job["report"]["documents"]
    (page_diag,) = doc["page_diagnostics"].values()
    (part,) = page_diag["parts"]
    assert part["items_returned"] == len(ANSWERS[WEIGHT_SHIFT]["exercises"])


async def test_no_override_keeps_the_production_settings(env, monkeypatch):
    monkeypatch.setattr(llm, "chat", _split_chat)
    await tool.curated_exercise_extract_preview(env["ctx"], [9002], env["slug"])
    await asyncio.wait_for(cur._reocr_jobs[PRIMARY_TEST_UUID]["task"], 10)
    job = cur._reocr_jobs[PRIMARY_TEST_UUID]
    assert job["report"]["settings"]["overrides"] == {}
    assert calls and all("model" not in kw for kw in calls)


@pytest.mark.parametrize(
    "override",
    [{"thinking": "on"}, {"reasoning_marker": "off"}, {"timeout_s": 60}, {"model": "bench-model"}],
)
async def test_overrides_are_refused_on_a_write(env, override):
    out = json.loads(
        await tool.curated_exercise_extract(
            env["ctx"], [9002], env["slug"], dry_run=False, **override
        )
    )
    assert out["error"] == "override_on_write"
    assert PRIMARY_TEST_UUID not in cur._reocr_jobs and env["copies"] == []
    assert await _rows(env["db"]) == []


@pytest.mark.parametrize(
    "override",
    [{"thinking": "maybe"}, {"reasoning_marker": "yes"}, {"timeout_s": 5}, {"timeout_s": True},
     {"model": "bad model id!"}],
)  # fmt: skip
async def test_invalid_overrides_are_refused(env, override):
    out = json.loads(
        await tool.curated_exercise_extract_preview(env["ctx"], [9002], env["slug"], **override)
    )
    assert "error" in out and PRIMARY_TEST_UUID not in cur._reocr_jobs


async def test_a_model_not_in_the_litellm_list_is_refused(env, monkeypatch):
    monkeypatch.setattr(llm, "model_refusal", lambda model: "model_not_allowed")
    out = json.loads(
        await tool.curated_exercise_extract(
            env["ctx"], [9002], env["slug"], dry_run=True, model="bench-model"
        )
    )
    assert out["error"] == "model_not_allowed"
    assert PRIMARY_TEST_UUID not in cur._reocr_jobs


# ── llm-exercise-v5: an exercise shown or dosed but never named ───────────

UNNAMED = (
    "[00:05:02] Speaker 1: Ľahnite si na chrbát, nohy dajte na loptu.\n"
    "[00:05:09] Speaker 1: Teraz zdvihnite panvu a vydržte, potom pomaly dole.\n"
    "[00:05:20] Speaker 2: Koľkokrát?\n"
    "[00:05:22] Speaker 1: Spravte to 10 krát, dvakrát denne."
)


def _unnamed(**over) -> dict:
    raw = {
        "name_as_spoken": None,
        "exercise_name_proposed": "bridge on ball",
        "position": "na chrbát",
        "instructions": ["Teraz zdvihnite panvu a vydržte, potom pomaly dole."],
        "reps": 10,
        "evidence": "Spravte to 10 krát, dvakrát denne.",
        "offset": "00:05:22",
    }
    raw.update(over)
    return raw


def test_an_unnamed_demonstrated_exercise_is_kept_with_its_proposal():
    verdict = vx.verify_item(_cand(**_unnamed()), index=_index(UNNAMED))
    assert verdict.item is not None, verdict.dropped
    assert verdict.item["name_as_spoken"] is None and verdict.item["name_unspoken"] is True
    assert verdict.item["exercise_name_proposed"] == "bridge on ball"
    assert verdict.item["reps"] == 10


def test_an_unnamed_item_without_a_proposal_is_dropped():
    assert lx.normalize_item({**lx._item(), **_unnamed(exercise_name_proposed=None)}) == (
        None,
        "missing_required",
    )


def test_unnamed_chatter_never_becomes_an_exercise():
    raw = {"name_as_spoken": None, "exercise_name_proposed": "squat", "sets": 3,
           "evidence": "3 dni sme hrabali lístie", "offset": "00:00:07"}  # fmt: skip
    verdict = vx.verify_item(_cand(**raw), index=_index(CHATTER))
    assert verdict.item is None
    assert verdict.dropped == {"unnamed_without_demonstration": 1}


def test_a_named_exercise_still_needs_its_name_spoken():
    raw = dict(_first(SIDE_STEP), name_as_spoken="výpady vpred")
    assert vx.verify_item(_cand(**raw), index=_index(SIDE_STEP)).dropped == {"name_not_spoken": 1}


def test_the_store_keeps_an_unnamed_item_only_as_name_not_spoken():
    from oncofiles import exercises
    from oncofiles.tools.exercise_extract import _prescription

    verdict = vx.verify_item(_cand(**_unnamed()), index=_index(UNNAMED))
    row = _prescription(verdict.item, document_id=1, day="2027-03-04", extracted_by="x")
    assert row["unverified_reasons"] == [exercises.NAME_NOT_SPOKEN]
    assert row["metadata"]["exercise_name_proposed"] == "bridge on ball"
    checked = exercises.check_prescription(row, source_category="transcript")
    assert checked["verification"] == "unverified"
    bare = {**row, "unverified_reasons": []}
    with pytest.raises(exercises.ExerciseError):
        exercises.check_prescription(bare, source_category="transcript")
    shown = exercises.display_name({"name_as_spoken": None, "metadata": row["metadata"]})
    assert shown == {"sk": "bridge on ball", "en": "bridge on ball"}


def test_the_prompt_asks_for_unnamed_exercises():
    assert "name_as_spoken null, exercise_name_proposed" in lx.SYSTEM_PROMPT
    assert len(lx.SYSTEM_PROMPT) <= lx.MAX_SYSTEM_PROMPT_CHARS
