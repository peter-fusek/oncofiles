"""Ungrounded tokens counted by shape (#1071 q09).

A ``grounding_replaced`` turn of the chat scorecard said only how many tokens
were ungrounded, not what kind (a date, a year, a decimal value…), and
scorecard turns keep no trace. ``done.grounding`` and every scorecard card now
carry ``ungrounded_<shape>`` counts, the totals ``ungrounded_shapes``: codes and
counts only, never a token. Synthetic data only (the chat core test patient).
"""

from __future__ import annotations

import json

from oncofiles.chat import core, grounding
from oncofiles.chat import scorecard as chs
from tests import test_1020_chat_core as _base
from tests.test_1020_chat_core import _chat_state, _fake, _seq, ask  # noqa: F401 (fixtures)

seeded = _base.seeded  # fixture

ONE = 1
TWO = ONE + ONE


def test_shape_codes():
    assert grounding.shape("2031-04-02") == "date"
    assert grounding.shape("2031-04") == "month"
    assert grounding.shape("2031") == "year"
    assert grounding.shape("118") == "integer"
    assert grounding.shape("7.9") == "decimal"
    assert grounding.shape("x") == "other"
    assert set(grounding.SHAPES) >= {"date", "month", "year", "integer", "decimal"}


def test_every_shape_key_starts_at_zero():
    g = core.Stats().grounding
    for k in grounding.SHAPES:
        assert g[f"ungrounded_{k}"] == 0, k


async def test_replaced_turn_counts_the_shapes_of_both_checks(seeded, db, monkeypatch):
    _fake(monkeypatch, _seq("CEA je 8,8 ug/L.", "CEA bol 8,8 ug/L dňa 3. 3. 2031."))
    out = await ask(db, "Aká je posledná hodnota CEA?")
    g = out["done"]["grounding"]
    assert out["done"]["result"] == "grounding_replaced"
    assert g["ungrounded_decimal"] == TWO  # once per failed check
    assert g["ungrounded_date"] == ONE
    assert g["ungrounded"] == g["ungrounded_decimal"] + g["ungrounded_date"]
    assert "8.8" not in json.dumps(g) and "2031" not in json.dumps(g)


def test_card_and_totals_carry_the_shapes():
    from tests.test_1025_chat_scorecard import _card

    base = {"checked": TWO, "ungrounded": TWO, "computed_allowed": 0, "pruned": 0,
            "regenerated": ONE, "replaced": ONE}  # fmt: skip
    bad = _card(grounding={**base, "ungrounded_decimal": ONE, "ungrounded_date": ONE})
    shapes = chs.totals([bad, _card()])["grounding"]["ungrounded_shapes"]
    assert shapes["decimal"] == ONE and shapes["date"] == ONE  # an older card counts 0
    assert set(shapes) == set(grounding.SHAPES)
