"""Default scorecard questions q02 / q04 / q06 on a second model (#1071, #1025).

* q02 ``labs_trend`` ("Ako sa vyvíjal <code> od <mid day>?") was routed as
  ``documents_on_dates`` on both models: a code written in capitals was found
  only with two to ten letters (``K``, ``P`` and codes longer than ten
  characters missed), and ``dates.parse`` took the open "od <day>" start as
  an asked day. It only answered when a document happened to sit within one
  day of the mid day. Now a code of any length is matched literally, and a
  lone "since" day is an open window start (``dates.since``) the
  ``documents_on_dates`` intent never asks for.
* q04 ``institution_documents``: a stored institution acronym shorter than
  four letters had no match term, so the question went to the JSON loop.
  Now it matches as a whole word; and the JSON loop's model-chosen
  ``institution`` argument is mapped to the one stored value it names.
* q06 ``blood_group``: a JSON loop that came back EMPTY skipped the #1071
  page-text search that an uncited answer gets.

Synthetic data only: invented patient, invented institutions, dates 2031+.
"""

from __future__ import annotations

from datetime import date

import pytest

from oncofiles.chat import core, dates, router
from oncofiles.chat import scorecard as chs
from oncofiles.chat import tools as chat_tools
from oncofiles.models import DocumentCategory
from tests import test_1061_page_text_citations as _p
from tests.test_1020_chat_core import A, _doc, _fact, _fake, _seq, act, ask

seeded = _p.seeded  # fixture
_chat_state = _p._chat_state  # autouse fixture of the chat core tests

TODAY = "2031-12-01"
MID = "2031-06-15"
SHORT_INST = "OLV"  # an invented three-letter institution acronym


@pytest.fixture
def today_2031(monkeypatch):
    monkeypatch.setattr(core, "_today", lambda: TODAY)


async def _labs_2031(db) -> tuple[int, int]:
    """Two lab sheets of a one-letter code, far from the mid day."""
    labs = DocumentCategory.LABS
    first = await _doc(db, A, 31, date(2031, 3, 1), labs, SHORT_INST,
                       f"20310301_AlmaVzorova_{SHORT_INST}_Labs_Ionty.pdf")  # fmt: skip
    last = await _doc(db, A, 32, date(2031, 9, 30), labs, SHORT_INST,
                      f"20310930_AlmaVzorova_{SHORT_INST}_Labs_Ionty.pdf")  # fmt: skip
    await db.replace_document_facts(
        patient_id=A,
        document_id=first,
        extracted_by="rule:test",
        facts=[_fact("K", "2031-03-01", 4.1, "mmol/L", "K 4,1")],
    )
    await db.replace_document_facts(
        patient_id=A,
        document_id=last,
        extracted_by="rule:test",
        facts=[_fact("K", "2031-09-30", 4.6, "mmol/L", "K 4,6")],
    )
    await db.db.commit()
    return first, last


# ── dates: an open "since" day is not an asked day ──


@pytest.mark.parametrize(
    "text, start",
    [
        ("Ako sa vyvíjal K od 2031-06-15?", "2031-06-15"),
        ("Ako sa vyvíjal hemoglobín od 15. 6. 2031?", "2031-06-15"),
        ("How did WBC change since 2031-06-15?", "2031-06-15"),
        ("Wie hat sich HGB seit dem 15. Juni 2031 entwickelt?", "2031-06-15"),
    ],
)
def test_since_day_is_an_open_start(text, start):
    assert dates.parse(text, TODAY) == []
    assert dates.since(text, TODAY) == date.fromisoformat(start)


def test_dated_and_ranged_questions_keep_their_days():
    assert [w.iso() for w in dates.parse("Aké dokumenty sú z 15.6.2031?", TODAY)] == [
        ("2031-06-15", "2031-06-15")
    ]
    assert [w.iso() for w in dates.parse("od 10. do 20. 6. 2031", TODAY)] == [
        ("2031-06-10", "2031-06-20")
    ]
    assert dates.since("od 10. do 20. 6. 2031", TODAY) is None
    assert dates.since("Aké dokumenty sú z 15.6.2031?", TODAY) is None


# ── router ──


def _vocab(**codes) -> router.Vocab:
    far = [("2031-03-01", 1), ("2031-09-30", 2)]  # no document near the mid day
    return router.Vocab(
        codes={c: set(t) for c, t in codes.items()},
        institutions={
            SHORT_INST: router.institution_terms(SHORT_INST),
            "NemocnicaLucnica": router.institution_terms("NemocnicaLucnica"),
        },
        doc_days=far,
    )


@pytest.mark.parametrize("code", ["K", "P", "BILI_DIRECT", "IMAGING_FINDING", "PT-INR", "HGB"])
def test_trend_since_routes_to_labs_for_every_code_shape(code):
    plan = router.route(f"Ako sa vyvíjal {code} od {MID}?", _vocab(**{code: ()}), TODAY, "sk")
    assert plan is not None and plan.intent == "labs"
    assert plan.calls == [("fact_series", {"codes": [code], "date_from": MID})]


def test_one_letter_code_never_from_the_first_word():
    vocab = _vocab(K=(), A=())
    assert router.find_codes("K čomu bola posledná správa?", vocab.codes) == []
    assert router.find_codes("A aká bola hodnota pred tým?", vocab.codes) == []


def test_unknown_code_since_a_day_is_not_a_documents_on_dates_question():
    plan = router.route(f"Ako sa vyvíjal XYZQ od {MID}?", _vocab(), TODAY, "sk")
    assert plan is None or plan.intent != "documents_on_dates"


def test_short_institution_acronym_routes_deterministically():
    for q in (f"Aké dokumenty mám z {SHORT_INST}?", "Aké dokumenty mám z olv?"):
        plan = router.route(q, _vocab(), TODAY, "sk")
        assert plan is not None and plan.intent == "institution"
        assert plan.calls[0][1]["institution"] == SHORT_INST
    # a short acronym inside another word never matches
    assert router.route("Aké dokumenty mám z OLVA?", _vocab(), TODAY, "sk") is None


def test_default_question_texts_route_deterministically():
    catalog = [{"code": "K", "count": 2, "first_at": "2031-03-01", "last_at": "2031-09-30"}]
    qs = chs.build_default(catalog, {SHORT_INST: 5, "NemocnicaLucnica": 2}, set())
    by_cat = {q.category: q for q in qs.questions}
    trend = router.route(by_cat["labs_trend"].text, _vocab(K=()), TODAY, "sk")
    assert trend.intent == "labs" and trend.calls[0][1] == {"codes": ["K"], "date_from": MID}
    inst = router.route(by_cat["institution_documents"].text, _vocab(), TODAY, "sk")
    assert inst.intent == "institution" and inst.calls[0][1]["institution"] == SHORT_INST


# ── JSON loop: the model's institution argument ──


STORED = ["NemocnicaLucnica", "UstavLipova", "UstavLipovaDetska", SHORT_INST, "Unknown"]


@pytest.mark.parametrize(
    "asked, mapped",
    [
        ("Nemocnica Lúčnica", "NemocnicaLucnica"),
        ("nemocnicalucnica", "NemocnicaLucnica"),
        ("Lúčnica", "NemocnicaLucnica"),  # a unique substring
        ("olv", SHORT_INST),
        ("UstavLipova", None),  # already a stored value
        ("Ústav", None),  # two candidates: never a guess
        ("Lipova", None),  # a substring of two stored values
        ("Breza", None),  # nothing
        ("Unk", None),  # never the Unknown placeholder
    ],
)
def test_institution_argument_maps_to_one_stored_value(asked, mapped):
    assert chat_tools.map_institution(asked, STORED) == mapped


def test_normalize_args_counts_the_institution_mapping():
    args, count = chat_tools.normalize_args(
        "search_documents", {"institution": "Nemocnica Lúčnica", "limit": 5}, TODAY,
        institutions=STORED,
    )  # fmt: skip
    assert args == {"institution": "NemocnicaLucnica", "limit": 5} and count == 1
    same, none = chat_tools.normalize_args(
        "search_documents", {"institution": "Ústav"}, TODAY, institutions=STORED
    )
    assert same == {"institution": "Ústav"} and none == 0


# ── the core, end to end ──


async def test_core_trend_since_a_day_with_no_document_near_it(seeded, db, monkeypatch,
                                                               today_2031):  # fmt: skip
    first, last = await _labs_2031(db)
    fake = _fake(monkeypatch, _seq("Od polovice júna je draslík 4,6 mmol/L (30. 9. 2031)."))
    out = await ask(db, f"Ako sa vyvíjal K od {MID}?")
    done = out["done"]
    assert done["route"] == "router:labs" and not done["date_intent"]
    assert [t["tool"] for t in done["tool_trace"]] == ["fact_series"]
    assert done["tool_trace"][0]["arg_keys"] == ["codes", "date_from"]
    assert f'"date_from": "{MID}"' in fake.calls[0]["user"]
    assert done["result"] == "answered"
    assert last in {c["document_id"] for c in out["citations"]}


async def test_core_short_institution_routes(seeded, db, monkeypatch, today_2031):
    await _labs_2031(db)
    fake = _fake(monkeypatch, _seq("Z OLV máte dva laboratórne výsledky."))
    out = await ask(db, f"Aké dokumenty mám z {SHORT_INST}?")
    assert out["done"]["route"] == "router:institution"
    assert f'"institution": "{SHORT_INST}"' in fake.calls[0]["user"]


async def test_core_json_loop_institution_argument_is_mapped(seeded, db, monkeypatch):
    lab = seeded["lab_new"]
    fake = _fake(monkeypatch, _seq(
        act("tool", name="search_documents", args={"institution": "Nemocnica Lúčnica"}),
        act("answer", text=f"Máte laboratórne výsledky z 2027-05-04 [doc {lab}]."),
    ))  # fmt: skip
    out = await ask(db, "Ktorý lekár mi robil krvný obraz?")
    done = out["done"]
    assert done["route"] == "json"
    assert '"institution": "NemocnicaLucnica"' in fake.calls[1]["user"]
    assert done["date_args_normalized"] == 1
    assert done["result"] == "answered"


async def test_core_empty_json_answer_gets_the_page_search(seeded, db, monkeypatch):
    did = await _p._blood_report(db)
    fake = _fake(
        monkeypatch,
        _seq(
            act("tool", name="fact_catalog", args={}),
            act("tool", name="search_documents", args={"text": "blood type"}),
            act("answer", text=""),
            act("answer", text="Podľa správy máte krvnú skupinu A Rh+."),
        ),
    )
    out = await ask(db, "Akú mám krvnú skupinu?")
    done = out["done"]
    assert done["text_search_retry"] is True and done["result"] == "answered"
    assert done["not_found_reason"] is None
    assert [t["tool"] for t in done["tool_trace"]] == [
        "fact_catalog", "search_documents", "search_documents",
    ]  # fmt: skip
    assert any(c["document_id"] == did for c in out["citations"])
    assert len(fake.calls) == 4


async def test_core_empty_json_answer_without_a_page_stays_not_found(seeded, db, monkeypatch):
    fake = _fake(monkeypatch, _seq(act("tool", name="fact_catalog", args={}),
                                   act("answer", text="")))  # fmt: skip
    out = await ask(db, "Akú veľkosť topánok nosím?")
    assert out["done"]["result"] == "not_found" and out["done"]["text_search_retry"] is False
    assert len(fake.calls) == 2  # the search found nothing: no extra model call
