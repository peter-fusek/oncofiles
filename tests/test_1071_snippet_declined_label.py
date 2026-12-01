"""A declined label still cites the page-text hit (#1071).

The blood-group answer sometimes repeated the printed label in another case
("krvnú skupinu" for a page that prints "Krvná skupina"). Folded, the two
five-letter words differ in their last letter, so only one word was shared,
the snippet did not support the answer and the core replaced it with the
not-found text (``uncited``). ``core._stem`` never counts the last letter of a
five-letter word; two shared words are still required. Synthetic data only
(the #1061 test patient and report).
"""

from __future__ import annotations

from oncofiles.chat import core
from tests import test_1061_page_text_citations as _p
from tests.test_1020_chat_core import _fake, _seq, act, ask

seeded = _p.seeded  # fixture
_chat_state = _p._chat_state  # autouse fixture of the chat core tests


def test_stem_drops_a_case_ending_of_a_short_word():
    assert core._stem("krvna") == core._stem("krvnu") == "krvn"
    assert core._stem("skupina") == core._stem("skupinu") == "skupi"
    assert core._stem("hemoglobin") == "hemog"


def test_declined_label_words_hit_the_snippet():
    snippet = "… Krvná skupina: A Rh+ …"
    assert core._snippet_hit(snippet, {"krvnu", "skupinu"})
    assert core._snippet_hit(snippet, {"krvnej", "skupiny"})
    # still two words, and unrelated words never count
    assert not core._snippet_hit(snippet, {"krvnu"})
    assert not core._snippet_hit(snippet, {"hemoglobin", "norme"})


async def test_declined_answer_cites_the_matched_page(seeded, db, monkeypatch):
    did = await _p._blood_report(db)
    _fake(monkeypatch, _seq(_p.SEARCH, act("answer", text="Krvnú skupinu máte A Rh+.")))
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert out["done"]["result"] == "answered" and not out["done"]["uncited_replaced"]
    cite = next(c for c in out["citations"] if c["document_id"] == did)
    assert cite["page"] == _p.PAGE_TWO


async def test_unrelated_answer_is_still_replaced(seeded, db, monkeypatch):
    did = await _p._blood_report(db)
    _fake(monkeypatch, _seq(_p.SEARCH, act("answer", text="Krvný tlak bol v norme.")))
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert did not in {c["document_id"] for c in out["citations"]}
    assert out["done"]["result"] == "not_found" and out["done"]["uncited_replaced"]
