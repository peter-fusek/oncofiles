"""Exercise extraction reads real transcript shapes (#1353).

A recording app exports the marker ALONE on its line and the words on the
next line(s); a speaker the person renamed in the app appears as a time plus
a name (``00:00:14 Jana``). The reader joins each marker with its words into
one turn line, keeps every word, never invents a time, and the verifier
checks quotes against the same turns. A long visit is cut between whole
turns, each later part carrying the previous turns as Context.

Everything is invented: Slovak dialogue, speaker names, no dates.
"""

from __future__ import annotations

import json
import re

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract_call as xcall
from oncofiles.curated import llm_extract_exercise as lx
from oncofiles.curated import transcript
from oncofiles.curated import verifier_exercise as vx

BRIDGE_PAGE, BRIDGE_ANSWER = lx.EXAMPLES[4]  # the glute bridge (example 5)
_VIEW_LINE = re.compile(r"^\[(?P<time>[^\]]+)\] (?P<who>[^:]+): (?P<text>.*)$")


def exported(view: str, *, rename: dict[str, str] | None = None) -> str:
    """A model-view page in the real export shape: ``hh:mm:ss <speaker>``
    alone on its line, the words on the next line(s) (split at a comma)."""
    out = []
    for line in view.split("\n"):
        m = _VIEW_LINE.match(line)
        who = (rename or {}).get(m["who"], m["who"])
        head, sep, tail = m["text"].partition(", ")
        out += [f"{m['time']} {who}", head + sep.rstrip()] + ([tail] if tail else [])
    return "\n".join(out)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text)


# ── markers ──────────────────────────────────────────────────────────────


def test_a_renamed_speaker_line_is_a_marker_only_when_asked():
    m = transcript.parse_marker("00:00:14 Jana Mrkvová", named=True)
    assert (m.seconds, m.speaker, m.label, m.rest) == (14, None, "Jana Mrkvová", "")
    assert transcript.parse_marker("00:00:14 Jana Mrkvová") is None  # default unchanged
    assert transcript.parse_marker("00:00:14 Speaker 2", named=True).speaker == 2
    for spoken in ("10:30 Prídem", "00:00:14 ne, lebo", "00:00:14 A B C D E", "00:00:14 ok"):
        assert transcript.parse_marker(spoken, named=True) is None, spoken


def test_transcript_detection_is_not_widened_by_renamed_speakers():
    text = "\n".join(["00:00:01 Jana", "Dobrý deň.", "00:00:05 Fero", "Ahoj."] * 3)
    assert transcript.markers(text) == []
    assert not transcript.is_transcript("visit.txt", text)


# ── turns ────────────────────────────────────────────────────────────────


def test_marker_on_its_own_line_becomes_one_turn_line_with_every_word():
    stored = exported(BRIDGE_PAGE)
    assert stored.startswith("00:14:02 Speaker 1\nNo a teraz to druhé,\n")  # the real shape
    view = vx.model_text(vx.parse_turns(stored))
    assert view == BRIDGE_PAGE
    assert _words(view) == [w for w in _words(stored)]  # nothing lost or added


def test_renamed_speakers_get_their_own_turn_and_label():
    stored = exported(BRIDGE_PAGE, rename={"Speaker 1": "Jana Mrkvová"})
    turns = vx.parse_turns(stored)
    assert len(turns) == len(BRIDGE_PAGE.split("\n"))
    assert {t.label for t in turns} == {"Jana Mrkvová", None}
    view = vx.model_text(turns)
    assert view == BRIDGE_PAGE.replace("Speaker 1:", "Jana Mrkvová:")
    # every time comes from the export; none invented
    times = re.findall(r"\[(\d\d:\d\d:\d\d)\]", view)
    assert times == re.findall(r"^(\d\d:\d\d:\d\d) ", stored, re.M)


def test_inline_marker_shape_still_reads_the_same():
    inline = "\n".join(
        f"[{m['time']}] {m['text']}" for m in map(_VIEW_LINE.match, BRIDGE_PAGE.split("\n"))
    )
    turns = vx.parse_turns(inline)
    assert [t.text for t in turns] == [
        _VIEW_LINE.match(line)["text"] for line in BRIDGE_PAGE.split("\n")
    ]


def test_a_renamed_line_going_back_in_time_is_spoken_words():
    stored = "00:00:20 Speaker 1\nDobre.\n00:00:05 Fero\nďalej"
    (turn,) = vx.parse_turns(stored)
    assert turn.seconds == 20 and turn.text == "Dobre. 00:00:05 Fero ďalej"


# ── verification against the same turns ─────────────────────────────────


def _cand(**raw) -> dict:
    cand, why = lx.normalize_item({**lx._item(), **raw})
    assert cand is not None, why
    return cand


def test_the_scattered_example_verifies_on_the_real_export_shape():
    (raw,) = BRIDGE_ANSWER["exercises"]
    for rename in (None, {"Speaker 1": "Jana Mrkvová", "Speaker 2": "Fero"}):
        index = vx.PageIndex(exported(BRIDGE_PAGE, rename=rename))
        verdict = vx.verify_item(_cand(**raw), index=index)
        assert verdict.item is not None and not verdict.dropped, verdict.dropped
        assert verdict.item["reps"] == 12 and verdict.item["hold_s"] == 3
        assert verdict.item["sets"] is None  # "dve série" said as a word: dose phrase only
        assert verdict.item["dose_as_spoken"] == "12 krát, dve série"


def test_a_quote_copying_a_renamed_label_still_verifies():
    (raw,) = BRIDGE_ANSWER["exercises"]
    index = vx.PageIndex(exported(BRIDGE_PAGE, rename={"Speaker 1": "Jana Mrkvová"}))
    copied = (
        "[00:14:16] Jana Mrkvová: A teraz s výdychom panvu hore, hore, a tam vydržať tak "
        "3 sekundy a dole. [00:14:24] Speaker 2: A koľko krát to mám?"
    )
    verdict = vx.verify_item(_cand(**dict(raw, evidence=copied, reps=None)), index=index)
    assert verdict.item is not None, verdict.dropped
    assert verdict.item["evidence"].startswith("A teraz s výdychom")
    assert "Jana" not in verdict.item["evidence"]


# ── split by whole turns, previous turns as Context ─────────────────────


def _long_visit(turns: int = 130) -> str:
    lines = []
    for k in range(turns):
        speaker = ("Jana Mrkvová", "Speaker 7")[k % 2]
        lines += [f"{vx.hms(5 * k)} {speaker}", f"Vymyslená replika {k}", "o počasí."]
    return "\n".join(lines)


def test_split_never_cuts_a_turn_and_carries_the_previous_turns():
    view = vx.model_text(vx.parse_turns(_long_visit()))
    chunks = xcall.split_by_density(
        view, lx.EXERCISE_DENSITY.per_chunk, lx.EXERCISE_DENSITY.max_chunks,
        by_lines=True, tail_context=lx.EXERCISE_DENSITY.tail_context,
    )  # fmt: skip
    assert chunks is not None and len(chunks) >= 3
    seen: list[str] = []
    for i, chunk in enumerate(chunks):
        lines = chunk.text.split("\n")
        assert all(re.match(r"^\[\d\d:\d\d:\d\d\] [^:]+: Vymyslená replika", ln) for ln in lines)
        if i == 0:
            assert chunk.context == ()
        else:
            assert chunk.context == tuple(seen[-lx.EXERCISE_DENSITY.tail_context :])
        seen += lines
    assert seen == view.split("\n")  # every turn exactly once, in order


def test_tail_context_off_keeps_the_old_split():
    view = vx.model_text(vx.parse_turns(_long_visit()))
    old = xcall.split_by_density(view, 40, 8, by_lines=True)
    assert old == xcall.split_by_density(view, 40, 8, by_lines=True, tail_context=0)
    assert all(c.context == () for c in old)  # turn lines are no headings


def test_end_to_end_a_long_real_shaped_visit_yields_the_spoken_exercise():
    """The model sees one turn per line; the part holding the bridge answers
    it, and the item verifies against the stored export."""
    filler = _long_visit(90)
    bridge = exported(BRIDGE_PAGE, rename={"Speaker 1": "Jana Mrkvová"})
    page = filler + "\n" + bridge.replace("00:14:", "00:24:")
    seen: list[str] = []

    def chat(system, user, info=None, **kw):
        assert system == lx.SYSTEM_PROMPT
        seen.append(user)
        if info is not None:
            info["finish_reason"] = "stop"
        if "[00:24:16] Jana Mrkvová: Hej. A teraz s výdychom" in user.partition("Text:\n")[2]:
            (raw,) = BRIDGE_ANSWER["exercises"]
            return json.dumps({"exercises": [dict(raw, offset="00:24:16")]}, ensure_ascii=False)
        return json.dumps({"exercises": []})

    with local_only("test"):
        report = lx.extract_document([(1, page)], chat=chat)
    assert len(seen) >= 3  # a long visit goes in parts
    assert all("Context:\n" in u for u in seen[1:])
    assert report["pages_not_assessed"] == []
    (item,) = report["items"]
    assert item["name_as_spoken"] == "mostík" and item["reps"] == 12
    assert item["source_offset_s"] == 24 * 60 + 16
