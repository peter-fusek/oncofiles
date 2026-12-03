"""Lesion identity across imaging examinations (#1102): link, never merge.

* a machine link only where the identity is printed: same organ, same segment
  label (whitespace / case folded), the later report's previous size equals
  the earlier size, and its compared examination is the earlier one;
* otherwise at most a candidate (``identity_not_printed``) for the same organ,
  an equal / overlapping / adjacent segment and a size near the printed prior;
  conservative: no prior, a differing side, too many candidates → none;
* a person confirms or rejects (``confirm_lesion_link``); the decision is
  stored by a link id built from the printed identity, so it survives a
  re-extraction; ``lesion_track_id`` only for machine or confirmed links;
* read side: optional keys on ``dashboard_feed`` and ``imaging_overview``.

Synthetic data only: invented examinations dated 2031, named constants.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock

import pytest

from oncofiles import imaging_exams, lesion_links
from oncofiles.lesion_links import (
    ADJACENT_SEGMENT,
    CANDIDATE,
    MACHINE,
    OVERLAPPING_SEGMENT,
    SAME_SEGMENT_LABEL,
)
from oncofiles.tools import clinical_facts as cf
from oncofiles.tools import fact_review as fr
from tests.helpers import PRIMARY_TEST_UUID, TEST_PATIENT_UUID

EARLY_DAY, LATE_DAY, THIRD_DAY = "2031-05-06", "2031-08-12", "2031-11-03"
EARLY_MONTH = "2031-05"
REGION = "hrudnika brucha"
KEY_EARLY, KEY_LATE = f"CT|{EARLY_DAY}|{REGION}", f"CT|{LATE_DAY}|{REGION}"
KEY_THIRD = f"CT|{THIRD_DAY}|{REGION}"
LIVER, LUNG, SIDE_R, SIDE_L = "Hepar", "Pľúca", "vpravo", "vľavo"
SEG, SEG_SPACED = "S6", "s 6"
SEG_NEAR, SEG_FAR = "S5", "S2"
PAIR_LABEL = "S5/6"
PAIR = frozenset(range(5, 7))
ROW_EARLY, ROW_LATE = 1, 2
ROW_THIRD = 9
EARLY_SIZE, LATE_SIZE, THIRD_SIZE = 20.0, 16.0, 12.0
NEAR_PRIOR, FAR_PRIOR = 21.0, 30.0
DOC_EARLY, DOC_LATE, DOC_THIRD = 21021, 21022, 21023


def _row(rid, doc, key, label, size, verification="machine", category="imaging", **meta):
    context = "this_examination" if category == "imaging" else "quoted_examination"
    meta = {"examination_key": key, "context": context, **meta}
    return {
        "id": rid, "code": "LESION_SIZE", "label_original": label, "value_canonical": size,
        "value_num": size, "value_text": None, "verification": verification,
        "source_document_id": doc, "document_category": category,
        "document_date": key.split("|")[1], "metadata_json": json.dumps(meta, ensure_ascii=False),
    }  # fmt: skip


def _early(rid=1, segment=SEG, size=EARLY_SIZE, organ=LIVER, doc=DOC_EARLY, **meta):
    return _row(rid, doc, KEY_EARLY, f"{organ} {segment}", size, organ=organ, segment=segment,
                **meta)  # fmt: skip


def _late(rid=2, segment=SEG, prior=EARLY_SIZE, compared=EARLY_DAY, organ=LIVER, **meta):
    extra = {"previous_size_mm": prior, "compared_to_date": compared,
             "compared_to": f"CT {compared}"} if prior is not None else {}  # fmt: skip
    return _row(rid, DOC_LATE, KEY_LATE, f"{organ} {segment}", LATE_SIZE, organ=organ,
                segment=segment, **extra, **meta)  # fmt: skip


def _links(rows, reviews=None):
    """``reviews``: {link_id: decision} (matched by id) or a list of stored rows."""
    ranking = imaging_exams.rank(PRIMARY_TEST_UUID, rows)
    ids = {r["id"]: f"fact-{r['id']}" for r in rows}
    lesions, found = lesion_links.propose(PRIMARY_TEST_UUID, ranking, ids)
    if isinstance(reviews, dict):
        reviews = [{"id": n, "link_uuid": k, "decision": v}
                   for n, (k, v) in enumerate(reviews.items(), start=1)]  # fmt: skip
    return lesion_links.resolve(PRIMARY_TEST_UUID, lesions, found, reviews or [])


# ── the rule ────────────────────────────────────────────────────────────


def test_a_machine_link_needs_every_printed_condition():
    res = _links([_early(), _late(segment=SEG_SPACED.upper())])  # "S 7" folds to... not "s7"
    assert all(lk.rule != MACHINE for lk in res.links)  # a space inside the label differs
    res = _links([_early(segment=f" {SEG} "), _late(segment=SEG.lower())])
    (link,) = res.links
    assert (link.rule, link.match_reason, link.verification) == (
        MACHINE,
        "printed_prior_equals_size",
        "machine",
    )
    assert res.track_of[1] == res.track_of[2]
    assert res.row_keys(2)["lesion_track_id"] == res.track_of[1]
    assert "candidate_same_as" not in res.row_keys(2)


def test_the_issue_negative_case_neighbouring_segment_unequal_prior_is_no_machine_link():
    res = _links([_early(), _late(segment=SEG_NEAR, prior=NEAR_PRIOR)])
    (link,) = res.links
    assert (link.rule, link.match_reason, link.match_confidence) == (
        CANDIDATE,
        ADJACENT_SEGMENT,
        "low",
    )
    assert link.verification == "unverified" and link.reasons == ["identity_not_printed"]
    assert res.track_of == {}  # a candidate is never a track
    keys = res.row_keys(2)
    assert keys["candidate_same_as"] == ["fact-1"]
    assert (keys["match_reason"], keys["match_confidence"]) == (ADJACENT_SEGMENT, "low")
    assert keys["lesion_links"][0]["direction"] == "earlier"


@pytest.mark.parametrize(
    ("rows", "why"),
    [
        ([_early(), _late(segment=SEG_FAR, prior=EARLY_SIZE)], "segments not neighbours"),
        ([_early(), _late(prior=FAR_PRIOR)], "size far from the printed prior"),
        ([_early(), _late(prior=None)], "no printed previous size"),
        ([_early(side=SIDE_R), _late(side=SIDE_L)], "printed sides differ"),
        ([_early(organ=LUNG), _late()], "another organ"),
        ([_early(verification="unverified"), _late()], "an unverified row never takes part"),
        ([_early(), _late(compared="2031-06-01")], "compared examination not in the record"),
    ],
)
def test_no_link_when_in_doubt(rows, why):
    assert _links(rows).links == [], why


def test_same_segment_unequal_prior_is_a_candidate_not_a_machine_link():
    (link,) = _links([_early(), _late(prior=NEAR_PRIOR)]).links
    assert (link.rule, link.match_reason, link.match_confidence) == (
        CANDIDATE,
        SAME_SEGMENT_LABEL,
        "medium",
    )


def test_a_printed_month_matches_the_examination_day():
    (link,) = _links([_early(), _late(compared=EARLY_MONTH)]).links
    assert link.rule == MACHINE


def test_without_a_printed_comparison_only_a_candidate_towards_the_previous_exam():
    later = _late(compared="")
    later_meta = json.loads(later["metadata_json"])
    later_meta.pop("compared_to_date")
    later["metadata_json"] = json.dumps(later_meta)
    (link,) = _links([_early(), later]).links
    assert (link.rule, link.match_confidence) == (CANDIDATE, "high")


def test_two_equal_earlier_lesions_are_ambiguous_three_are_too_many():
    # two printed lesions of one organ, segment and size (different labels)
    second = _row(3, DOC_EARLY, KEY_EARLY, f"{LIVER} {SEG} (2)", EARLY_SIZE, organ=LIVER,
                  segment=SEG)  # fmt: skip
    third = _row(4, DOC_EARLY, KEY_EARLY, f"{LIVER} {SEG} (3)", EARLY_SIZE, organ=LIVER,
                 segment=SEG)  # fmt: skip
    two = _links([_early(1), second, _late()])
    assert len(two.links) == 2 and all(lk.rule == CANDIDATE for lk in two.links)
    assert two.track_of == {}
    assert _links([_early(1), second, third, _late()]).links == []


def test_two_lesions_with_one_printed_identity_in_one_document_are_left_out():
    rows = [_early(1), _early(3), _late()]
    assert _links(rows).links == []


def test_segment_labels_parse_generically():
    liver = lesion_links.LIVER_SEGMENTS
    assert lesion_links.segments_of(PAIR_LABEL, liver) == PAIR
    assert lesion_links.segments_of("S IVa", liver) == {4}
    assert lesion_links.segments_of("v S7", liver) == {7}  # "v" (in) is no roman five
    assert lesion_links.segments_of("segment V", liver) == {5}
    assert lesion_links.segments_of("S9", liver) is None
    rel = lesion_links.segment_relation
    assert rel(LIVER, "", PAIR_LABEL, SEG_NEAR) == OVERLAPPING_SEGMENT
    assert rel(LIVER, "", "S7", "S8") == ADJACENT_SEGMENT
    assert rel(LIVER, "", "S6", "S8") is None
    assert rel(LUNG, SIDE_R, "S6", "S8") == ADJACENT_SEGMENT  # one lobe
    assert rel(LUNG, SIDE_R, "S3", "S4") is None
    assert rel(LUNG, "", "S4", "S5") == ADJACENT_SEGMENT  # one lobe on both sides
    assert rel(LUNG, "", "S3", "S4") is None
    assert rel("Lien", "", "S1", "S2") is None  # no table: only an equal label
    assert rel("Lien", "", "S1", " s1") == SAME_SEGMENT_LABEL


def test_decisions_win_over_the_rule_and_tracks_chain():
    third = _row(ROW_THIRD, DOC_THIRD, KEY_THIRD, f"{LIVER} {SEG}", THIRD_SIZE, organ=LIVER,
                 segment=SEG, previous_size_mm=LATE_SIZE, compared_to_date=LATE_DAY,
                 compared_to=f"CT {LATE_DAY}")  # fmt: skip
    res = _links([_early(), _late(), third])
    assert {lk.rule for lk in res.links} == {MACHINE}
    assert len({res.track_of[r] for r in (ROW_EARLY, ROW_LATE, ROW_THIRD)}) == 1
    first_key = res.by_row[1][0].earlier.key
    assert res.track_of[1] == str(uuid.uuid5(lesion_links.TRACK_NAMESPACE,
                                             f"{PRIMARY_TEST_UUID}|{first_key}"))  # fmt: skip
    first = next(lk for lk in res.links if lk.earlier.row_id == 1)
    rejected = _links([_early(), _late(), third], {first.link_id: "rejected"})
    assert ROW_EARLY not in rejected.track_of
    assert rejected.track_of[ROW_LATE] == rejected.track_of[ROW_THIRD]
    assert rejected.row_keys(1) == {}  # a rejected link is no link
    cand = _links([_early(), _late(segment=SEG_NEAR, prior=NEAR_PRIOR)])
    (lk,) = cand.links
    confirmed = _links([_early(), _late(segment=SEG_NEAR, prior=NEAR_PRIOR)],
                       {lk.link_id: "confirmed"})  # fmt: skip
    assert confirmed.track_of[1] == confirmed.track_of[2]
    assert "candidate_same_as" not in confirmed.row_keys(2)
    assert confirmed.row_keys(2)["lesion_links"][0]["verification"] == "verified"


def test_the_link_id_is_the_printed_identity_not_the_fact_id():
    a = _links([_early(), _late()])
    rows = [_early(11), _late(12)]  # a re-extraction: new row ids, new fact ids
    b = _links(rows)
    assert a.links[0].link_id == b.links[0].link_id
    assert a.track_of[1] == b.track_of[11]


# ── DB, tools, read side ────────────────────────────────────────────────


def _ctx(db):
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db}
    return ctx


async def _doc(db, doc_id, day, patient=PRIMARY_TEST_UUID):
    await db.db.execute(
        "INSERT INTO documents (id, file_id, filename, original_filename, category, mime_type, "
        "size_bytes, patient_id, document_date) VALUES (?, ?, ?, ?, 'imaging', "
        "'application/pdf', 1, ?, ?)",
        (doc_id, f"gdrive:g{doc_id}", f"d{doc_id}.pdf", f"d{doc_id}.pdf", patient, day),
    )
    await db.db.commit()


async def _lesion(db, doc_id, row: dict) -> int:
    meta = json.loads(row["metadata_json"])
    meta["extractor"] = "llm-clinical-v13"
    record = {
        "record_type": "imaging", "code": "LESION_SIZE", "param": row["label_original"],
        "value_num": row["value_num"], "unit": "mm", "value_canonical": row["value_canonical"],
        "unit_canonical": "mm", "occurred_at": row["document_date"], "page_number": 1,
        "evidence": row["label_original"], "verification": row["verification"],
        "metadata": meta,
    }  # fmt: skip
    return await db.insert_extracted_record(
        patient_id=PRIMARY_TEST_UUID, document_id=doc_id, record=record,
        extracted_by="llm-clinical-v13/mock",
    )  # fmt: skip


async def _two_exams(db, later_row):
    await _doc(db, DOC_EARLY, EARLY_DAY)
    await _doc(db, DOC_LATE, LATE_DAY)
    early_id = await _lesion(db, DOC_EARLY, _early())
    late_id = await _lesion(db, DOC_LATE, later_row)
    return early_id, late_id


def _lesions(overview):
    return {e["date"]: e["lesions"] for e in overview["examinations"]}


async def test_candidate_shows_on_feed_and_overview_and_a_person_confirms(db):
    await _two_exams(db, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late,) = _lesions(overview)[LATE_DAY]
    (early,) = _lesions(overview)[EARLY_DAY]
    assert late["candidate_same_as"] == [early["fact_id"]]
    assert (late["match_reason"], late["match_confidence"]) == (ADJACENT_SEGMENT, "low")
    assert "lesion_track_id" not in late and "lesion_track_id" not in early
    (link,) = late["lesion_links"]
    assert link["status"] == "candidate" and link["reasons"] == ["identity_not_printed"]
    feed = json.loads(await cf.dashboard_feed(_ctx(db), kinds=["imaging"]))
    fl = next(f for f in feed["facts"] if f["id"] == late["fact_id"])
    assert fl["candidate_same_as"] == [early["fact_id"]]

    out = json.loads(await fr.confirm_lesion_link(_ctx(db), link["link_id"], True))
    assert out["status"] == "confirmed" and out["stored"] == "db_only"
    track = out["lesion_track_id"]
    again = json.loads(await fr.confirm_lesion_link(_ctx(db), link["link_id"], True))
    assert again["status"] == "already_confirmed"
    feed = json.loads(await cf.dashboard_feed(_ctx(db), kinds=["imaging"]))
    tracked = {f["id"]: f.get("lesion_track_id") for f in feed["facts"]}
    assert tracked == {early["fact_id"]: track, late["fact_id"]: track}
    assert all("candidate_same_as" not in f for f in feed["facts"])

    out = json.loads(await fr.confirm_lesion_link(_ctx(db), link["link_id"], False))
    assert out["status"] == "rejected" and "lesion_track_id" not in out
    async with db.db.execute(
        "SELECT decision, deleted_at IS NOT NULL AS gone FROM lesion_link_reviews ORDER BY id"
    ) as cur:
        assert [tuple(r) for r in await cur.fetchall()] == [("confirmed", 1), ("rejected", 0)]
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late,) = _lesions(overview)[LATE_DAY]
    assert not ({"lesion_links", "candidate_same_as", "lesion_track_id"} & set(late))


async def test_a_machine_link_gives_a_track_without_a_person(db):
    await _two_exams(db, _late())
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late,), (early,) = _lesions(overview)[LATE_DAY], _lesions(overview)[EARLY_DAY]
    assert late["lesion_track_id"] == early["lesion_track_id"]
    assert late["lesion_links"][0]["status"] == "machine"
    assert "candidate_same_as" not in late


async def test_the_decision_survives_a_re_extraction(db):
    _early_id, late_id = await _two_exams(db, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late,) = _lesions(overview)[LATE_DAY]
    out = json.loads(await fr.confirm_lesion_link(_ctx(db), late["lesion_links"][0]["link_id"],
                                                  True))  # fmt: skip
    await db.soft_delete_extracted_record(patient_id=PRIMARY_TEST_UUID, record_id=late_id,
                                          reason="test re-extraction")  # fmt: skip
    await _lesion(db, DOC_LATE, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late2,) = _lesions(overview)[LATE_DAY]
    assert late2["fact_id"] != late["fact_id"]
    assert late2["lesion_track_id"] == out["lesion_track_id"]


async def test_unknown_link_and_conflict_are_refused(db):
    await _doc(db, DOC_EARLY, EARLY_DAY)
    await _doc(db, DOC_EARLY + 9, EARLY_DAY)
    await _doc(db, DOC_LATE, LATE_DAY)
    await _lesion(db, DOC_EARLY, _early(segment=SEG))
    await _lesion(db, DOC_EARLY + 9, _early(segment=SEG_NEAR, doc=DOC_EARLY + 9))
    await _lesion(db, DOC_LATE, _late(segment=SEG, prior=NEAR_PRIOR))
    missing = json.loads(await fr.confirm_lesion_link(_ctx(db), str(uuid.uuid4()), True))
    assert missing == {"error": "not_found", "link_id": missing["link_id"]}
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late,) = _lesions(overview)[LATE_DAY]
    first, second = late["lesion_links"]
    assert json.loads(await fr.confirm_lesion_link(_ctx(db), first["link_id"], True))[
        "status"] == "confirmed"  # fmt: skip
    conflict = json.loads(await fr.confirm_lesion_link(_ctx(db), second["link_id"], True))
    assert conflict["error"] == "conflict"


async def test_a_decision_needs_both_documents_of_the_patient(db):
    await _doc(db, DOC_EARLY, EARLY_DAY)
    await _doc(db, DOC_LATE, LATE_DAY, patient=TEST_PATIENT_UUID)
    with pytest.raises(ValueError, match="same patient"):
        await db.record_lesion_link_review(
            patient_id=PRIMARY_TEST_UUID, link_uuid=str(uuid.uuid4()), earlier_key=KEY_EARLY,
            later_key=KEY_LATE, earlier_fact_uuid=None, later_fact_uuid=None,
            earlier_document_id=DOC_EARLY, later_document_id=DOC_LATE, decision="confirmed",
            proposed_as="candidate", match_reason=None, decided_by="local",
        )  # fmt: skip
    assert await db.lesion_link_reviews(patient_id=PRIMARY_TEST_UUID) == []


def test_confirm_lesion_link_is_a_user_write_tool():
    from oncofiles.tool_surface import USER_TOOLS

    assert "confirm_lesion_link" in USER_TOOLS
    mcp = MagicMock()
    fr.register(mcp)
    assert mcp.tool.call_count == 4
    assert fr.confirm_lesion_link in [c.args[0] for c in mcp.tool.return_value.call_args_list]


# ── review of PR #1109 ──────────────────────────────────────────────────

KEY_EARLY_NO_REGION = f"CT|{EARLY_DAY}|"
KEY_EARLY_OTHER_REGION = f"CT|{EARLY_DAY}|panvy"
DOC_QUOTE, DOC_REPORT_LATE_ARRIVAL = 21031, 21032
OTHER_SIZE = 33.0
ROW_REPORT = 3


def _review(rid, link, decision="confirmed"):
    return {"id": rid, "link_uuid": link.link_id, "earlier_key": link.earlier.key,
            "later_key": link.later.key, "decision": decision, "proposed_as": link.rule,
            "match_reason": link.match_reason}  # fmt: skip


def _quote(rid=1, key=KEY_EARLY_NO_REGION):
    return _row(rid, DOC_QUOTE, key, f"{LIVER} {SEG}", EARLY_SIZE, category="report",
                organ=LIVER, segment=SEG)  # fmt: skip


def test_the_key_has_no_document_a_report_arriving_later_keeps_the_link_id():
    late = _late(segment=SEG_NEAR, prior=NEAR_PRIOR)
    before = _links([_quote(key=KEY_EARLY), late])
    (lk,) = before.links
    assert str(DOC_QUOTE) not in lk.earlier.key
    report = _row(ROW_REPORT, DOC_REPORT_LATE_ARRIVAL, KEY_EARLY, f"{LIVER} {SEG}", EARLY_SIZE,
                  organ=LIVER, segment=SEG)  # fmt: skip
    after = _links([_quote(key=KEY_EARLY), report, late], {lk.link_id: "confirmed"})
    (shown,) = after.links
    assert shown.earlier.row_id == ROW_REPORT  # the report is shown now
    assert shown.link_id == lk.link_id
    assert shown.status == "confirmed" and after.orphaned_reviews == 0


def test_a_decision_under_a_quotes_key_follows_the_report_by_alias():
    late = _late(segment=SEG_NEAR, prior=NEAR_PRIOR)
    (lk,) = _links([_quote(), late]).links  # region-less quote
    report = _row(ROW_REPORT, DOC_REPORT_LATE_ARRIVAL, KEY_EARLY, f"{LIVER} {SEG}", EARLY_SIZE,
                  organ=LIVER, segment=SEG)  # fmt: skip
    after = _links([_quote(), report, late], [_review(ROW_EARLY, lk)])
    (shown,) = after.links
    assert shown.link_id != lk.link_id
    assert shown.earlier.row_id == ROW_REPORT and shown.status == "confirmed"
    assert after.track_of[ROW_REPORT] == after.track_of[ROW_LATE]
    assert after.by_id[lk.link_id] is shown  # the old id still finds it


def test_collisions_count_every_row_also_unverified_ones():
    twin = _row(3, DOC_EARLY, KEY_EARLY, f"{LIVER} {SEG}", OTHER_SIZE, verification="unverified",
                organ=LIVER, segment=SEG)  # fmt: skip
    assert _links([_early(), twin, _late()]).links == []


def test_a_confirmed_link_is_rebuilt_when_the_rule_stops_proposing_it():
    late = _late(segment=SEG_NEAR, prior=NEAR_PRIOR)
    (lk,) = _links([_early(), late]).links
    crowd = [_row(rid, DOC_EARLY, KEY_EARLY, f"{LIVER} {SEG_NEAR} ({rid})", NEAR_PRIOR,
                  organ=LIVER, segment=SEG_NEAR) for rid in (5, 6)]  # fmt: skip
    assert _links([_early(), *crowd, late]).links == []  # too many candidates now
    res = _links([_early(), *crowd, late], [_review(1, lk)])
    (rebuilt,) = res.links
    assert (rebuilt.link_id, rebuilt.status) == (lk.link_id, "confirmed")
    assert res.track_of[ROW_EARLY] == res.track_of[ROW_LATE]
    assert res.orphaned_reviews == 0


def test_a_review_whose_lesions_are_gone_is_orphaned():
    late = _late(segment=SEG_NEAR, prior=NEAR_PRIOR)
    (lk,) = _links([_early(), late]).links
    res = _links([late], [_review(1, lk)])
    assert res.links == [] and res.orphaned_reviews == 1


def test_a_machine_link_needs_the_same_printed_side_a_candidate_does_not():
    (lk,) = _links([_early(side=SIDE_R), _late()]).links
    assert lk.rule == CANDIDATE
    (lk,) = _links([_early(side=SIDE_R), _late(side=f" {SIDE_R.upper()} ")]).links
    assert lk.rule == MACHINE


def test_machine_uniqueness_counts_unverified_examinations_too():
    other = _row(7, DOC_EARLY + 7, KEY_EARLY_OTHER_REGION, f"{LIVER} {SEG_FAR}", OTHER_SIZE,
                 verification="unverified", organ=LIVER, segment=SEG_FAR)  # fmt: skip
    assert all(lk.rule != MACHINE for lk in _links([_early(), other, _late()]).links)


def test_the_key_uses_the_examination_identity():
    meta = {"examination": {"key": KEY_EARLY}, "organ": LIVER, "segment": SEG}
    assert lesion_links.lesion_key(meta, LIVER).startswith(KEY_EARLY + "|")
    assert lesion_links.lesion_key({"examination_key": "broken"}, LIVER) is None


def test_the_track_id_changes_when_an_earlier_lesion_joins():
    third = _row(ROW_THIRD, DOC_THIRD, KEY_THIRD, f"{LIVER} {SEG}", THIRD_SIZE, organ=LIVER,
                 segment=SEG, previous_size_mm=LATE_SIZE, compared_to_date=LATE_DAY,
                 compared_to=f"CT {LATE_DAY}")  # fmt: skip
    short = _links([_late(), third])
    longer = _links([_early(), _late(), third])
    assert short.track_of[ROW_LATE] == short.track_of[ROW_THIRD]
    assert longer.track_of[ROW_LATE] != short.track_of[ROW_LATE]  # documented, not stable


async def test_a_refused_store_answers_invalid_input(db, monkeypatch):
    await _two_exams(db, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    (late,) = _lesions(overview)[LATE_DAY]

    async def refuse(**_kw):
        raise ValueError("synthetic refusal")

    monkeypatch.setattr(db, "record_lesion_link_review", refuse)
    out = json.loads(await fr.confirm_lesion_link(_ctx(db), late["lesion_links"][0]["link_id"],
                                                  True))  # fmt: skip
    assert out["error"] == "invalid_input" and "synthetic" not in json.dumps(out)


async def test_imaging_overview_counts_orphaned_reviews(db):
    early_id, _late_id = await _two_exams(db, _late(segment=SEG_NEAR, prior=NEAR_PRIOR))
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    assert overview["orphaned_reviews"] == 0
    (late,) = _lesions(overview)[LATE_DAY]
    await fr.confirm_lesion_link(_ctx(db), late["lesion_links"][0]["link_id"], True)
    await db.soft_delete_extracted_record(patient_id=PRIMARY_TEST_UUID, record_id=early_id,
                                          reason="test")  # fmt: skip
    overview = json.loads(await cf.imaging_overview(_ctx(db)))
    assert overview["orphaned_reviews"] == 1
