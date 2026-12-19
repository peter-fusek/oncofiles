"""#1495 part two: a visit transcript's lab pass reads turn lines and matches
the evidence on the spoken words; the dry preview counts the spoken values a
printed value would hide. Synthetic dialogue, values and dates only (2028).
"""

from __future__ import annotations

import json

from oncofiles.cloud_guard import local_only
from oncofiles.curated import llm_extract
from oncofiles.curated.facts_rules import Vocabulary
from oncofiles.tools import curated as tc

VOCAB = Vocabulary.from_rows(
    [{"code": "CEA", "category": "tumor_marker", "unit_canonical": "ug/L",
      "aliases": ["CEA"], "unit_conversions": {}}]
)  # fmt: skip
VISIT = "2028-03-14"
RAW = "\n".join([
    "Speaker 1 0:00:05",
    "Dobrý deň, tak sa pozrieme na výsledky.",
    "Speaker 1 0:00:21",
    "CEA vám vyšlo 4,2, to je v poriadku.",
    "Speaker 2 0:00:40",
    "A ten druhý marker bol v poriadku?",
])  # fmt: skip


def _item(evidence, value="4,2"):
    return {"label_as_printed": "CEA", "value": value, "comparator": None,
            "unit_as_printed": None, "ref_range_as_printed": None, "flag_as_printed": None,
            "date_as_printed": None, "date_role": None, "date_evidence": None,
            "evidence": evidence}  # fmt: skip


def _run(items):
    seen: list[str] = []

    def chat(system, user, info=None, **kw):
        seen.append(user)
        if info is not None:
            info["finish_reason"] = "stop"
        return json.dumps({"facts": items}, ensure_ascii=False)

    with local_only("test"):
        out = llm_extract.extract_document(
            [(1, RAW)], vocab=VOCAB, report_date=VISIT, source_reason="spoken_transcript",
            chat=chat, document_category="transcript",
        )  # fmt: skip
    return out, seen


def test_the_model_reads_turn_lines_and_the_quote_is_matched_on_spoken_words():
    out, seen = _run([_item("[00:00:21] Speaker 1: CEA vám vyšlo 4,2")])
    assert "Speaker 1: CEA vám vyšlo 4,2, to je v poriadku." in seen[0]
    (fact,) = out["facts"]
    assert fact["evidence"] == "CEA vám vyšlo 4,2"  # time and speaker label removed
    assert fact["verification"] == "unverified"
    assert "spoken_transcript" in fact["metadata"]["unverified_reasons"]
    assert "evidence_not_found" not in fact["metadata"]["unverified_reasons"]


def test_a_quote_not_said_that_way_is_dropped_never_stored():
    out, _ = _run([_item("CEA bolo 4,2 v norme")])
    assert out["facts"] == []
    assert out["dropped"] == {"spoken:evidence_not_on_page": 1}


def test_a_printed_page_is_unchanged():
    page = "CEA 4,2 ug/L (0 - 5)"
    seen: list[str] = []

    def chat(system, user, info=None, **kw):
        seen.append(user)
        if info is not None:
            info["finish_reason"] = "stop"
        return json.dumps({"facts": []})

    with local_only("test"):
        llm_extract.extract_document([(1, page)], vocab=VOCAB, report_date=VISIT, chat=chat,
                                     document_category="labs")  # fmt: skip
    assert page in seen[0] and "Speaker" not in seen[0]


def test_printed_duplicates_counts_spoken_values_a_printed_value_hides():
    spoken = [
        {"code": "CEA", "occurred_at": VISIT, "metadata": {}},
        {"code": "CEA", "occurred_at": "2028-04-01", "metadata": {}},  # no print that day
        {"code": None, "occurred_at": VISIT, "metadata": {}},  # uncoded: never counted
    ]
    stored = [
        {"source_document_id": 7, "code": "CEA", "occurred_at": VISIT, "metadata_json": "{}"},
        # a print dated under a range covers the spoken day too
        {"source_document_id": 8, "code": "CEA", "occurred_at": "2028-04-05",
         "metadata_json": json.dumps({"date_range_start": "2028-03-30",
                                      "date_range_end": "2028-04-05"})},
        # another transcript's value never hides it
        {"source_document_id": 9, "code": "CEA", "occurred_at": "2028-04-01",
         "metadata_json": json.dumps({"unverified_reasons": ["spoken_transcript"]})},
    ]  # fmt: skip
    this_doc, first_print = 5, stored[0]["source_document_id"]
    both_prints = [r for r in stored if "spoken_transcript" not in r["metadata_json"]]
    assert tc.printed_duplicates(spoken, stored, document_id=this_doc) == len(both_prints)
    assert not tc.printed_duplicates(spoken, stored[len(both_prints) :], document_id=this_doc)
    # the transcript's own stored rows never count
    assert not tc.printed_duplicates(spoken, stored[:1], document_id=first_print)


# ── v15: the transcript request ─────────────────────────────────────────


def test_a_transcript_gets_its_own_request_and_a_printed_page_does_not():
    systems: dict[str, str] = {}

    def chat(system, user, info=None, **kw):
        systems["x"] = system
        if info is not None:
            info["finish_reason"] = "stop"
        return json.dumps({"facts": []})

    with local_only("test"):
        llm_extract.extract_document([(1, RAW)], vocab=VOCAB, report_date=VISIT, chat=chat,
                                     document_category="transcript")  # fmt: skip
        assert systems["x"] == llm_extract.TRANSCRIPT_SYSTEM_PROMPT
        llm_extract.extract_document([(1, "CEA 4,2 ug/L")], vocab=VOCAB, report_date=VISIT,
                                     chat=chat, document_category="labs")  # fmt: skip
        assert systems["x"] == llm_extract.SYSTEM_PROMPT
    assert "Speaker" not in llm_extract.SYSTEM_PROMPT


def test_every_transcript_example_is_said_and_stays_unverified():
    """The worked examples teach what the spoken path accepts: each evidence is
    said verbatim, and each fact is unverified (spoken) with no other check
    failing except the missing sample day; a value in words keeps the model's
    digits with the words it heard (v16)."""
    from oncofiles.curated import verifier
    from oncofiles.curated import verifier_exercise as vx

    vocab = Vocabulary.from_rows([
        {"code": "CEA", "category": "tumor_marker", "unit_canonical": "ug/L",
         "aliases": ["CEA"], "unit_conversions": {}},
        {"code": "CA19_9", "category": "tumor_marker", "unit_canonical": "kU/L",
         "aliases": ["CA 19-9"], "unit_conversions": {}},
    ])  # fmt: skip
    for _title, page, facts in llm_extract.TRANSCRIPT_EXAMPLES:
        index = vx.PageIndex(page)
        for raw in facts:
            cand, why = llm_extract.normalize_item(raw)
            assert why is None
            spoken, why = llm_extract.spoken_candidate(cand, index)
            assert why is None, raw["evidence"]
            fact = verifier.verify({**spoken, "page_number": 1}, page_text=index.speech,
                                   vocab=vocab, report_date=VISIT,
                                   source_reason="spoken_transcript",
                                   document_category="transcript")  # fmt: skip
            reasons = set(fact["metadata"]["unverified_reasons"])
            assert fact["verification"] == "unverified"
            assert reasons <= {"spoken_transcript", "date_unknown"}, reasons
            if raw.get("value_as_said"):  # said in words: the model's digits (v16)
                assert fact["value_num"] is not None
                assert fact["metadata"]["value_as_spoken"] == raw["value_as_said"]
