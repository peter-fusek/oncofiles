"""Document search: the free text is bounded before any SQL is built.

Synthetic only: invented terms and documents, no network.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from oncofiles.database._documents import _search_sql
from oncofiles.models import SEARCH_MAX_TERMS, SEARCH_TEXT_MAX_CHARS, SearchQuery
from oncofiles.tools import documents
from tests.helpers import PRIMARY_TEST_UUID, make_doc
from tests.source_refs_compat_fixture import _Ctx


def _terms(n: int) -> str:
    return " ".join(f"t{i}" for i in range(n))


def test_up_to_the_cap_is_accepted():
    assert SearchQuery(text=_terms(SEARCH_MAX_TERMS)).text


def test_more_distinct_terms_are_refused():
    with pytest.raises(ValidationError):
        SearchQuery(text=_terms(SEARCH_MAX_TERMS + 1))


def test_overlong_text_is_refused():
    with pytest.raises(ValidationError):
        SearchQuery(text="x" * (SEARCH_TEXT_MAX_CHARS + 1))


def test_repeated_terms_count_once_and_build_one_condition():
    text = " ".join(["synthword"] * 15)  # 15 copies (over the term cap), one distinct term
    query = SearchQuery(text=text)
    _, params, _, score_params = _search_sql(query, PRIMARY_TEST_UUID)
    assert params.count("%synthword%") == score_params.count("%synthword%")
    single = SearchQuery(text="synthword")
    _, single_params, _, single_score = _search_sql(single, PRIMARY_TEST_UUID)
    assert len(params) == len(single_params) and len(score_params) == len(single_score)


def test_like_placeholders_never_exceed_the_cap():
    query = SearchQuery(text=_terms(SEARCH_MAX_TERMS))
    where, params, score_parts, score_params = _search_sql(query, PRIMARY_TEST_UUID)
    assert where.count("LIKE ?") <= SEARCH_MAX_TERMS * 9
    assert sum(p.count("LIKE ?") for p in score_parts) <= SEARCH_MAX_TERMS * 10


async def test_tool_refuses_before_any_sql(db, monkeypatch):
    await db.insert_document(
        make_doc(file_id="sb1", filename="20270101_Synth_labs_X.pdf"),
        patient_id=PRIMARY_TEST_UUID,
    )
    calls = []

    async def _no_search(*a, **kw):
        calls.append(a)
        raise AssertionError("SQL must not run")

    monkeypatch.setattr(db, "search_documents", _no_search)
    monkeypatch.setattr(db, "count_search_documents", _no_search)
    for text in (_terms(500), "y" * 5000):
        out = json.loads(await documents.search_documents(_Ctx(db), text=text))
        assert out == {"error": "invalid_input"}
    assert calls == []


async def test_ordinary_search_still_works(db):
    await db.insert_document(
        make_doc(file_id="sb2", filename="20270102_Synth_labs_Bloodpanel.pdf"),
        patient_id=PRIMARY_TEST_UUID,
    )
    out = json.loads(await documents.search_documents(_Ctx(db), text="Bloodpanel Bloodpanel"))
    assert [d["file_id"] for d in out["documents"]] == ["sb2"]
