"""An uncited JSON-loop answer gets one page-text search (#1071 q06).

Production scorecards: the blood-group question took the JSON loop, and when
the model's second tool was ``fact_catalog`` (no such fact; the page prints
it) the answer had no citation and became ``uncited`` not-found; when it was
``search_documents`` with text, it was answered and cited. Now a JSON answer
without a citation, in a turn that never searched page text, gets ONE
``search_documents`` for the question's own words (never model-chosen) and
ONE more answer call on that result. Synthetic data only (the #1061 test
patient and report).
"""

from __future__ import annotations

from oncofiles.chat import core
from tests import test_1061_page_text_citations as _p
from tests.test_1020_chat_core import _fake, _seq, act, ask

seeded = _p.seeded  # fixture
_chat_state = _p._chat_state  # autouse fixture of the chat core tests

CATALOG = act("tool", name="fact_catalog", args={})
ONE = 1


def test_terms_come_from_the_question_words():
    assert core.text_search_terms("Akú mám krvnú skupinu?") == "krvn skupi"
    assert core.text_search_terms("What is my blood group, please?") == "bloo grou"
    assert core.text_search_terms("Aký je môj tlak?") is None  # no word of five letters
    assert core.text_search_terms("Ktorý dokument?") is None  # only asking words
    many = core.text_search_terms("hemoglobin trombocyty leukocyty kreatinin")
    assert many is not None and len(many.split()) == core.TEXT_SEARCH_MAX_TERMS


async def test_uncited_answer_is_asked_again_on_the_page_search(seeded, db, monkeypatch):
    did = await _p._blood_report(db)
    fake = _fake(
        monkeypatch,
        _seq(
            CATALOG,
            act("answer", text="Krvnú skupinu máte A Rh+."),
            act("answer", text="Podľa správy máte krvnú skupinu A Rh+."),
        ),
    )
    out = await ask(db, "Akú mám krvnú skupinu?")
    done = out["done"]
    assert done["result"] == "answered" and not done["uncited_replaced"]
    assert done["text_search_retry"] is True
    trace = [t["tool"] for t in done["tool_trace"]]
    assert trace == ["fact_catalog", "search_documents"]
    assert done["tool_trace"][-1]["arg_keys"] == ["limit", "text"]
    cite = next(c for c in out["citations"] if c["document_id"] == did)
    assert cite["page"] == _p.PAGE_TWO
    assert len(fake.calls) == 3  # two loop steps + one answer on the search


async def test_no_retry_when_the_turn_already_searched_text(seeded, db, monkeypatch):
    await _p._blood_report(db)
    fake = _fake(monkeypatch, _seq(_p.SEARCH, act("answer", text="Krvný tlak bol v norme.")))
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert out["done"]["result"] == "not_found" and out["done"]["uncited_replaced"]
    assert out["done"]["text_search_retry"] is False
    assert [t["tool"] for t in out["done"]["tool_trace"]] == ["search_documents"]
    assert len(fake.calls) == 2


async def test_no_page_hit_keeps_the_not_found(seeded, db, monkeypatch):
    fake = _fake(monkeypatch, _seq(CATALOG, act("answer", text="Krvnú skupinu máte A Rh+.")))
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert out["done"]["result"] == "not_found"
    assert out["done"]["text_search_retry"] is False
    assert len(fake.calls) == 2  # the search found nothing: no extra model call


async def test_retry_answer_still_needs_grounding_and_a_citation(seeded, db, monkeypatch):
    await _p._blood_report(db)
    _fake(
        monkeypatch,
        _seq(
            CATALOG,
            act("answer", text="Krvnú skupinu máte A Rh+."),
            act("answer", text="Krvný tlak bol 135/85."),  # a value printed nowhere
        ),
    )
    out = await ask(db, "Akú mám krvnú skupinu?")
    assert out["done"]["result"] != "answered"
    assert out["done"]["grounding"]["ungrounded"] >= ONE


async def test_router_routes_never_retry(seeded, db, monkeypatch):
    fake = _fake(monkeypatch, _seq("Posledná hodnota CEA je 7,9 ug/L z 4. 5. 2027 [doc 2]."))
    out = await ask(db, "Aká je posledná hodnota CEA?")
    assert out["done"]["route"].startswith("router:")
    assert out["done"]["text_search_retry"] is False
    assert len(fake.calls) == ONE


def test_card_and_totals_count_the_retry():
    from oncofiles.chat import scorecard as chs
    from tests.test_1025_chat_scorecard import _card

    retried = {**_card(), "text_search_retry": True}
    assert chs.totals([retried, _card()])["model"]["text_search_retries"] == ONE
