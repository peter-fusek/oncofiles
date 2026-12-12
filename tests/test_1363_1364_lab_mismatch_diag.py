"""Lab shadow / scorecard diagnostics of the paired mismatch buckets.

* #1363: ``date_mismatch`` split by the LLM fact's own date
  (``date_mismatch_<kind>``), the split adds up to ``date_mismatch`` and the
  buckets keep their meaning;
* #1364: value-shift suspects of ``value_mismatch`` pairs: the code of a
  rule fact on the same page whose canonical value is the LLM value (codes
  and counts only, in-memory reports only).

Synthetic data only: invented values and dates (2027+).
"""

from __future__ import annotations

import json

from oncofiles.curated import dry_report, llm_extract
from oncofiles.curated import scorecard as sc
from oncofiles.tools import curated as tool

DAY = "2027-09-14"
OTHER_DAY = "2027-09-15"
DOC = 7351


def _rule(code, value, page=1, day=DAY, fid=None):
    return {"id": fid, "source_document_id": DOC, "code": code, "occurred_at": day,
            "value_canonical": value, "page_number": page, "verification": "machine"}  # fmt: skip


def _llm(code, value, page=1, day=DAY, **meta):
    return {"code": code, "occurred_at": day, "value_canonical": value, "page_number": page,
            "verification": "unverified" if meta.get("unverified_reasons") else "machine",
            "metadata": {"date_source": "printed", **meta}}  # fmt: skip


# ── #1363: date_mismatch split ──────────────────────────────────────────


def test_every_kind_is_decided_by_the_llm_facts_own_date():
    kind = llm_extract.date_mismatch_kind
    assert kind(_llm("ALT", 1.0, day=None, date_source="document",
                     unverified_reasons=["date_missing"])) == "no_date"  # fmt: skip
    assert kind(_llm("ALT", 1.0, date_source="document",
                     unverified_reasons=["date_unknown"])) == "document_date"  # fmt: skip
    assert kind(_llm("ALT", 1.0, date_role="report",
                     unverified_reasons=["date_unknown"])) == "report_role"  # fmt: skip
    assert kind(_llm("ALT", 1.0, unverified_reasons=["date_unparsed"])) == "unparsed"
    assert kind(_llm("ALT", 1.0, unverified_reasons=["date_not_printed"])) == "unverified_date"
    assert kind(_llm("ALT", 1.0, unverified_reasons=["date_evidence_mismatch"])) == (
        "unverified_date"
    )
    assert kind(_llm("ALT", 1.0)) == "printed"
    assert (
        tuple(f"date_mismatch_{k}" for k in llm_extract.DATE_MISMATCH_KINDS)
        == llm_extract.DATE_MISMATCH_KEYS
    )


def test_the_split_adds_up_to_date_mismatch_and_buckets_are_unchanged():
    stored = [_rule("ALT", 0.5), _rule("AST", 0.6), _rule("GGT", 0.7), _rule("CRP", 3.0),
              _rule("GLU", 5.0)]  # fmt: skip
    llm_facts = [
        # same value, another own printed day: a real dating disagreement
        _llm("ALT", 0.5, day=OTHER_DAY),
        # no own date: the document date (another day) was kept
        _llm("AST", 0.6, day=OTHER_DAY, date_source="document",
             unverified_reasons=["date_unknown"]),
        # no date at all
        _llm("GGT", 0.7, day=None, date_source="document", unverified_reasons=["date_missing"]),
        # a report date on a report
        _llm("CRP", 3.0, day=OTHER_DAY, date_role="report", unverified_reasons=["date_unknown"]),
        # same code and day, another value: a value_mismatch, not split here
        _llm("GLU", 6.0),
    ]  # fmt: skip
    out = llm_extract.shadow_compare(stored, llm_facts)
    assert out["date_mismatch"] == 4 and out["value_mismatch"] == 1
    assert {k: out[k] for k in llm_extract.DATE_MISMATCH_KEYS} == {
        "date_mismatch_no_date": 1, "date_mismatch_document_date": 1,
        "date_mismatch_report_role": 1, "date_mismatch_unparsed": 0,
        "date_mismatch_unverified_date": 0, "date_mismatch_printed": 1,
    }  # fmt: skip
    assert sum(out[k] for k in llm_extract.DATE_MISMATCH_KEYS) == out["date_mismatch"]
    # the bucket invariant still holds
    assert out["rule_facts"] == sum(out[b] for b in llm_extract.RULE_BUCKETS)
    assert out["llm_facts"] == sum(out[b] for b in llm_extract.LLM_BUCKETS)


def test_the_split_keys_are_the_same_everywhere_and_summed():
    keys = set(llm_extract.DATE_MISMATCH_KEYS)
    assert set(tool._DATE_MISMATCH_KEYS) == keys
    assert set(sc._LAB_DATE_SPLIT) == keys
    assert keys <= set(tool._LAB_SUM_KEYS)
    assert keys <= dry_report.DOC_KEYS
    assert set(tool._VALUE_SHIFT_KEYS) == set(llm_extract.VALUE_SHIFT_KEYS)
    assert set(sc._LAB_VALUE_SHIFT) == set(llm_extract.VALUE_SHIFT_KEYS)
    # added diagnostics: the scorecard definition is unchanged
    assert sc.SCORECARD_VERSION == "scorecard-v2"
    printed, document_date = 7, 4
    entry = dict.fromkeys(("agree", "rule_facts", "llm_facts"), 0)
    entry["date_mismatch"] = printed + document_date
    entry["date_mismatch_printed"] = printed
    entry["date_mismatch_document_date"] = document_date
    totals = tool._lab_totals([entry, dict(entry)])
    assert totals["date_mismatch_printed"] == 2 * printed
    assert totals["date_mismatch_document_date"] == 2 * document_date


# ── #1364: value shift ──────────────────────────────────────────────────

# a CBC block whose LLM reading shifted two values one row up
CBC_RULE = [_rule("HGB", 141.37), _rule("MCV", 91.37), _rule("MCH", 31.73), _rule("MCHC", 347.91),
            _rule("RDW", 14.47), _rule("PLT", 263.17)]  # fmt: skip
CBC_LLM = [
    _llm("HGB", 141.37),
    _llm("MCV", 31.73),  # took MCH's value
    _llm("MCH", 347.91),  # took MCHC's value
    _llm("MCHC", 347.91),
    _llm("RDW", 12.61),  # a misread: no rule fact on the page holds it
    _llm("PLT", 263.17),
]


def test_a_shifted_cbc_block_names_the_neighbouring_codes():
    out = llm_extract.value_shift(CBC_RULE, CBC_LLM)
    assert out["value_shift_pairs"] == {"MCH->MCHC": 1, "MCV->MCH": 1}
    assert out["value_shift_suspects"] == len(out["value_shift_pairs"])
    assert out["value_shift_none"] == 1
    assert out["value_shift_ambiguous"] == 0
    compared = llm_extract.shadow_compare(CBC_RULE, CBC_LLM)
    assert compared["value_mismatch"] == (
        out["value_shift_suspects"] + out["value_shift_none"] + out["value_shift_ambiguous"]
    )
    # codes and counts only: no value of the page in the result
    dumped = json.dumps(out)
    for token in ("31.73", "347.91", "12.61", "91.37"):
        assert token not in dumped


def test_only_the_same_page_counts_and_several_codes_are_ambiguous():
    stored = [_rule("MCV", 91.37), _rule("MCH", 31.73, page=2)]
    out = llm_extract.value_shift(stored, [_llm("MCV", 31.73)])
    assert out["value_shift_none"] == 1 and out["value_shift_pairs"] == {}
    stored = [_rule("MCV", 91.37), _rule("MCH", 31.73), _rule("LYMPH_ABS", 31.73)]
    out = llm_extract.value_shift(stored, [_llm("MCV", 31.73)])
    assert out["value_shift_ambiguous"] == 1 and out["value_shift_suspects"] == 0


def test_pages_not_assessed_are_left_out():
    out = llm_extract.value_shift(CBC_RULE, CBC_LLM, not_assessed_pages=(1,))
    assert out["value_shift_suspects"] == 0 and out["value_shift_none"] == 0


def test_the_scorecard_card_and_totals_carry_counts_and_pairs_in_memory_only():
    entry = {"result": "compared", **llm_extract.shadow_compare(CBC_RULE, CBC_LLM),
             **llm_extract.value_shift(CBC_RULE, CBC_LLM)}  # fmt: skip
    entry["value_shift_pairs"] = {**entry["value_shift_pairs"], "bad key 9": 1, "A->B": "x"}
    card = sc.lab_card(entry)
    assert card["lab"]["value_shift_suspects"] == 2 and card["lab"]["value_shift_none"] == 1
    assert card["value_shift_pairs"] == {"MCH->MCHC": 1, "MCV->MCH": 1}
    assert card["lab"]["date_mismatch_printed"] == 0
    totals = sc.totals([card, sc.lab_card(entry)], requested=2, missing=0)
    assert totals["lab"]["value_shift_suspects"] == 4
    assert sc.value_shift_pairs([card, card]) == {"MCH->MCHC": 2, "MCV->MCH": 2}
    report = {"scorecard": sc.SCORECARD_VERSION, "totals": totals,
              "value_shift_pairs": {"MCV->MCH": 2}, "documents": [card]}  # fmt: skip
    persisted = json.dumps(sc.persisted(report))
    assert "->" not in persisted and "value_shift_pairs" not in persisted
    # a card without the diagnostics (lab write path) counts zero
    bare = sc.lab_card({"result": "compared", "agree": 1})
    assert bare["lab"]["value_shift_suspects"] == 0 and "value_shift_pairs" not in bare


def test_the_value_shift_rides_only_on_the_in_memory_diag():
    for key in (*llm_extract.VALUE_SHIFT_KEYS, "value_shift_pairs"):
        assert key not in tool._SHADOW_DOC_KEYS
        assert key not in dry_report.DOC_KEYS
    # a dry report keeps no code pair (``->`` is no code)
    kept = dry_report.persisted("llm_shadow", {"state": "done", "report": {
        "totals": {"value_shift_suspects": 2}, "value_shift_pairs": {"MCV->MCH": 2},
        "documents": [{"document_id": DOC, "value_shift_pairs": {"MCV->MCH": 2}}],
    }})  # fmt: skip
    assert "->" not in json.dumps(kept)
    assert kept["totals"] == {"value_shift_suspects": 2}


def test_add_evidence_diag_attaches_the_value_shift():
    w = tool._DocWork(d={"id": DOC, "category": "labs", "structured_metadata": {}},
                      entry={}, pages=[(1, "")])  # fmt: skip
    w.out = {"facts": CBC_LLM, "evidence_shapes": [], "pages_not_assessed": []}
    entry = {"result": "compared"}
    tool._add_evidence_diag(entry, w, CBC_RULE, {}, None)
    assert entry["value_shift_suspects"] == 2
    assert entry["value_shift_pairs"] == {"MCH->MCHC": 1, "MCV->MCH": 1}
