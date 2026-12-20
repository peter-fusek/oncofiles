"""#1421 measurement: the lab parse counts (and logs a code for) every answer
where it took a value sitting inside an unterminated one. Verdicts unchanged;
the switch to ``whole_only`` waits for this number. Synthetic answers only."""

from __future__ import annotations

import logging

from oncofiles.curated import llm_extract as lab

CUT = '{"facts": [{"label_as_printed": "X", "tags": ["a"]'
WHOLE = '{"facts": [{"label_as_printed": "X"}]}'


def test_an_inner_value_is_counted_and_logged_without_text(caplog):
    before = lab.INNER_VALUE_TAKEN["count"]
    with caplog.at_level(logging.INFO, logger=lab.__name__):
        assert lab.parse_answer(CUT) == ["a"]  # the verdict is unchanged
    assert lab.INNER_VALUE_TAKEN["count"] == before + 1
    assert "inner_value_taken key=facts" in caplog.text
    assert "label_as_printed" not in caplog.text and '"a"' not in caplog.text


def test_a_whole_answer_counts_nothing():
    before = lab.INNER_VALUE_TAKEN["count"]
    assert lab.parse_answer(WHOLE) == [{"label_as_printed": "X"}]
    assert lab.INNER_VALUE_TAKEN["count"] == before
