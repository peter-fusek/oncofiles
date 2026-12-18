"""#1495: lab values said aloud in a recorded visit.

* the lab verifier never turns a value said in words or as a range into a
  number: on a transcript (``spoken_transcript``) a value whose digits are not
  in the spoken evidence stays ``value_text``; a value said as digits is kept
  as a number, always ``unverified``;
* without a day of its own the spoken value is ``date_unknown`` at the visit
  day (the report-quote rule), never a sample date;
* read time, ``printed_preferred``: a spoken value is hidden whenever another
  document holds a value of the same code that nobody said, on a day of its
  span, even when the numbers differ; a device value never hides it.

Synthetic data only: invented dialogue, values and dates (2027+).
"""

from __future__ import annotations

import json

from oncofiles.curated import verifier
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import clinical_facts as cf

VOCAB = Vocabulary.from_rows(
    [{"code": "CEA", "category": "tumor_marker", "unit_canonical": "ug/L",
      "aliases": ["CEA"], "unit_conversions": {}}]
)  # fmt: skip
VISIT = "2028-03-14"
TURNS = "\n".join([
    "[00:00:05] Speaker 1: Dobrý deň, tak sa pozrieme na výsledky.",
    "[00:00:21] Speaker 1: CEA vám vyšlo 4,2, to je v poriadku.",
    "[00:00:40] Speaker 2: A ten druhý marker?",
    "[00:00:52] Speaker 1: CEA bolo minule okolo päť, teraz štyri celé dva.",
])  # fmt: skip


def cand(**kw):
    base = {"label_as_printed": "CEA", "value": "4,2", "comparator": None,
            "unit_as_printed": None, "ref_range_as_printed": None, "flag_as_printed": None,
            "date_as_printed": None, "date_role": None, "date_evidence": None,
            "evidence": "CEA vám vyšlo 4,2", "page_number": 1}  # fmt: skip
    return {**base, **kw}


def spoken(c):
    return verifier.verify(
        c, page_text=TURNS, vocab=VOCAB, report_date=VISIT,
        source_reason="spoken_transcript", document_category="transcript",
    )  # fmt: skip


def test_a_value_said_as_digits_stays_a_number_but_is_never_machine():
    f = spoken(cand())
    assert f["value_num"] == 4.2 and f["value_text"] is None
    assert f["verification"] == "unverified"
    assert "spoken_transcript" in f["metadata"]["unverified_reasons"]


def test_a_value_said_in_words_is_never_turned_into_a_number():
    f = spoken(cand(value="4,2", evidence="teraz štyri celé dva"))
    assert f["value_num"] is None and f["value_canonical"] is None
    assert f["value_text"] == "4,2" and f["flag"] is None
    assert {"value_not_in_evidence", "spoken_transcript"} <= set(
        f["metadata"]["unverified_reasons"]
    )


def test_the_model_s_digits_for_words_said_count_when_the_words_are_in_the_evidence():
    """v12 (maintainer decision 2026-12-18, nothing hard-coded): the local model
    writes the digits and copies the words it heard; the verifier only checks
    that those words are in the evidence. The fact stays unverified."""
    f = spoken(cand(value="4,2", value_as_said="štyri celé dva",
                    evidence="CEA bolo minule okolo päť, teraz štyri celé dva"))  # fmt: skip
    assert f["value_num"] == 4.2 and f["value_text"] is None
    assert f["verification"] == "unverified"
    reasons = f["metadata"]["unverified_reasons"]
    assert "spoken_transcript" in reasons and "value_not_in_evidence" not in reasons
    assert f["metadata"]["value_as_spoken"] == "štyri celé dva"
    assert f["metadata"]["value_source"] == "spoken_words"


def test_words_not_in_the_evidence_keep_the_value_text():
    f = spoken(cand(value="4,2", value_as_said="štyri celé dva", evidence="CEA vám vyšlo"))
    assert f["value_num"] is None and f["value_text"] == "4,2"
    assert "value_as_spoken" not in f["metadata"]
    # a part of a word is no word
    f = spoken(cand(value="4", value_as_said="štyri", evidence="CEA je štyridsať"))
    assert f["value_num"] is None


def test_value_as_said_never_changes_a_printed_page():
    f = verifier.verify(
        cand(value="9", value_as_said="štyri celé dva", evidence="CEA štyri celé dva"),
        page_text="CEA štyri celé dva", vocab=VOCAB, report_date=VISIT,
    )  # fmt: skip
    assert "value_as_spoken" not in f["metadata"]
    assert "value_not_in_evidence" in f["metadata"]["unverified_reasons"]


def test_the_transcript_request_asks_for_digits_and_the_words():
    from oncofiles.curated import llm_extract

    prompt = llm_extract.TRANSCRIPT_SYSTEM_PROMPT
    assert '"value_as_said"' in prompt and "never turn it into digits" not in prompt
    example = next(
        f for _, _, facts in llm_extract.TRANSCRIPT_EXAMPLES for f in facts if f["value_as_said"]
    )
    assert example["value"].isdigit()
    assert example["value_as_said"] in example["evidence"]


def test_a_value_said_as_a_range_is_never_one_number():
    f = spoken(cand(value="5", evidence="CEA bolo minule okolo päť"))
    assert f["value_num"] is None and f["value_text"] == "5"


def test_a_printed_page_keeps_today_s_number_handling():
    """Outside a transcript the verifier is unchanged: an unverified value
    whose digits are missing keeps its number (only flagged unverified)."""
    f = verifier.verify(
        cand(value="4,2", evidence="CEA štyri celé dva"),
        page_text="CEA štyri celé dva", vocab=VOCAB, report_date=VISIT,
    )  # fmt: skip
    assert f["value_num"] == 4.2


def test_a_spoken_value_without_its_own_day_is_date_unknown_at_the_visit_day():
    f = spoken(cand())
    assert f["occurred_at"] == VISIT
    assert f["metadata"]["date_source"] == "document"
    assert "date_unknown" in f["metadata"]["unverified_reasons"]


# ── read time: printed_preferred ────────────────────────────────────────


def row(rid, doc, day, value, *, by="rule:x", verification="machine", meta=None):
    return {"id": rid, "code": "CEA", "effective_at": day, "value_canonical": value,
            "value_text": None, "verification": verification, "source_document_id": doc,
            "extracted_by": by, "metadata_json": json.dumps(meta or {})}  # fmt: skip


SPOKEN = {"unverified_reasons": ["date_unknown", "spoken_transcript"],
          "date_source": "document"}  # fmt: skip


def said(rid, day, value, doc=9):
    return row(rid, doc, day, value, by="llm-lab-v12/m", verification="unverified",
               meta=SPOKEN)  # fmt: skip


def test_a_printed_value_of_the_same_day_hides_the_spoken_one_even_when_numbers_differ():
    kept, removed = cf._dedupe([said(1, VISIT, 4.0), row(2, 3, VISIT, 4.2)])
    assert [r["id"] for r in kept] == [2]
    assert [(d["reason"], d["removed"]["fact_id"], d["kept"]["fact_id"]) for d in removed] == [
        ("printed_preferred", 1, 2)
    ]


def test_a_printed_range_covering_the_visit_day_hides_the_spoken_value():
    ranged = {"date_precision": "range", "date_range_start": "2028-03-10",
              "date_range_end": "2028-03-16"}  # fmt: skip
    kept, removed = cf._dedupe([said(1, VISIT, 4.0), row(2, 3, "2028-03-16", 9.9, meta=ranged)])
    assert [r["id"] for r in kept] == [2] and removed[0]["reason"] == "printed_preferred"


def test_a_spoken_value_on_another_day_stays():
    kept, removed = cf._dedupe([said(1, VISIT, 4.0), row(2, 3, "2028-02-01", 4.2)])
    assert sorted(r["id"] for r in kept) == [1, 2] and removed == []


def test_a_device_value_or_another_spoken_value_never_hides_a_spoken_one():
    device = row(2, 4, VISIT, 4.2, by="device:health_app")
    kept, _ = cf._dedupe([said(1, VISIT, 4.0), device])
    assert 1 in {r["id"] for r in kept}
    kept, removed = cf._dedupe([said(1, VISIT, 4.0), said(2, VISIT, 3.0, doc=8)])
    assert sorted(r["id"] for r in kept) == [1, 2]
    assert all(d["reason"] != "printed_preferred" for d in removed)


def test_a_printed_value_is_never_hidden_by_a_spoken_one():
    """The verified spoken row sorts first; the printed one still stays."""
    first = said(1, VISIT, 4.2)
    first["verification"] = "verified"
    kept, removed = cf._dedupe([first, row(2, 3, VISIT, 4.2)])
    assert [r["id"] for r in kept] == [2]
    assert removed[0]["reason"] == "printed_preferred"


def test_printed_preferred_pairs_are_no_range_donors():
    assert "printed_preferred" in cf._NOT_TWO_PRINTS
    assert cf.SPOKEN_REASON == verifier.SPOKEN_REASON
    from oncofiles.curated import transcript

    assert cf.SPOKEN_REASON == transcript.SOURCE_REASON
