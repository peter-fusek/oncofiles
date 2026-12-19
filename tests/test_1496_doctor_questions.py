"""Care workspace, area two: questions for the doctor (#1496).

Locks: clinical values allowed in the text (the caregiver's own notes), the
references are this patient's documents and stable fact ids and the read
output shows each fact's verification label, the same upsert / import /
archive mechanics as area one, caregiver only (no viewer tool), and
``visit_brief.my_questions`` lists the open questions for the caregiver and
nothing for a person the record is shared with. Everything is invented (2028).
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from oncofiles.database import Database
from oncofiles.persistent_oauth import _verified_viewer_grants
from oncofiles.sharing import VIEWER_TOOLS
from oncofiles.tool_surface import USER_TOOL_TITLES, USER_TOOLS
from oncofiles.tools import care_workspace as tools
from oncofiles.tools import visit_brief
from tests.conftest import PRIMARY_TEST_UUID
from tests.helpers import make_doc

FACT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "invented-fact-cea"))
OTHER_FACT = str(uuid.uuid5(uuid.NAMESPACE_URL, "invented-fact-other"))


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
async def env(db: Database):
    doc = await db.insert_document(make_doc(file_id="file_q1"), patient_id=PRIMARY_TEST_UUID)
    await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, source, code, value_num, "
        "source_document_id, fhir_id, verification, extracted_by) "
        "VALUES (?, 'lab', 'curated', 'CEA', 4.2, ?, ?, 'unverified', 'llm-lab-v14/m')",
        (PRIMARY_TEST_UUID, doc.id, FACT_ID),
    )
    await db.db.commit()
    return SimpleNamespace(db=db, ctx=_Ctx(db), doc_id=doc.id)


def _j(raw: str) -> dict:
    return json.loads(raw)


def _q(env, **kw):
    base = {
        "external_id": "q.cea-01",
        "topic": "Markery",
        "question": "CEA 4,2 ug/l: je to v poriadku, alebo treba kontrolu skôr?",
        "asked_date": "2028-03-14",
        "order": 1,
        "record_refs": {"document_ids": [env.doc_id], "fact_ids": [FACT_ID]},
    }
    return {**base, **kw}


async def test_clinical_values_allowed_and_refs_carry_their_label(env):
    made = _j(await tools.doctor_questions_upsert(env.ctx, item=_q(env)))
    question = made["question"]
    assert made["created"] and question["status"] == "open"
    assert "4,2" in question["question"]  # a clinical value is fine here
    (fact,) = question["record_refs"]["facts"]
    assert fact["fact_id"] == FACT_ID and fact["verification"] == "unverified"
    assert fact["verification_label"]  # the reader sees it is not verified
    summary = _j(await tools.doctor_questions_summary(env.ctx))
    assert summary["count"] == 1 and summary["by_status"] == {"open": 1}


async def test_refs_must_be_this_patients(env):
    foreign_fact = _j(await tools.doctor_questions_upsert(
        env.ctx, item=_q(env, record_refs={"fact_ids": [OTHER_FACT]})
    ))  # fmt: skip
    assert foreign_fact == {"error": "not_found", "field": "record_refs.fact_ids"}
    unknown_doc = _j(await tools.doctor_questions_upsert(
        env.ctx, item=_q(env, record_refs={"document_ids": [env.doc_id + 99]})
    ))  # fmt: skip
    assert unknown_doc["error"] == "unknown_document"
    assert _j(await tools.doctor_questions_summary(env.ctx))["count"] == 0


async def test_answer_archive_and_import(env):
    _j(await tools.doctor_questions_upsert(env.ctx, item=_q(env)))
    answered = _j(await tools.doctor_questions_upsert(
        env.ctx, expected_version=1,
        item={"external_id": "q.cea-01", "answer": "Kontrola o mesiac.", "status": "answered",
              "answered_date": "2028-03-20"},
    ))  # fmt: skip
    assert answered["question"]["status"] == "answered" and answered["question"]["version"] == 2
    assert _j(await tools.doctor_questions_summary(env.ctx))["count"] == 0  # open only
    assert _j(await tools.doctor_questions_summary(env.ctx, include_closed=True))["count"] == 1
    archive = _j(await tools.doctor_questions_upsert(
        env.ctx, expected_version=2, item={"external_id": "q.cea-01", "status": "archived"}
    ))  # fmt: skip
    assert archive == {"error": "missing_field", "field": "archive_reason"}
    items = [_q(env, external_id="q.a"), _q(env, external_id="q.b", record_refs=None)]
    assert _j(await tools.doctor_questions_import(env.ctx, items=items))["would_create"] == 2
    _j(await tools.doctor_questions_import(env.ctx, items=items, dry_run=False))
    again = _j(await tools.doctor_questions_import(env.ctx, items=items, dry_run=False))
    assert again["skipped_existing"] == len(items)
    birth = _j(await tools.doctor_questions_upsert(
        env.ctx, item=_q(env, external_id="q.c", question="Rodné číslo 650315/1234?")
    ))  # fmt: skip
    assert birth["error"] == "birth_number"


async def test_visit_brief_lists_open_questions_for_the_caregiver_only(env):
    _j(await tools.doctor_questions_upsert(env.ctx, item=_q(env)))
    db = env.db
    brief = _j(await visit_brief.visit_brief(env.ctx))
    (mine,) = brief["my_questions"]
    assert mine["external_id"] == "q.cea-01" and mine["status"] == "open"
    assert mine["record_refs"]["facts"][0]["verification"] == "unverified"
    token = _verified_viewer_grants.set(((PRIMARY_TEST_UUID, 1),))
    try:
        assert not visit_brief._caregiver_view(PRIMARY_TEST_UUID)
        shared = await visit_brief.build_brief(
            db, PRIMARY_TEST_UUID, include_questions=visit_brief._caregiver_view(PRIMARY_TEST_UUID)
        )
        assert shared["my_questions"] == []
    finally:
        _verified_viewer_grants.reset(token)


def test_surfaces():
    for name in ("doctor_questions_summary", "doctor_questions_upsert",
                 "doctor_questions_import"):  # fmt: skip
        assert name in USER_TOOLS and USER_TOOL_TITLES[name]
        assert name not in VIEWER_TOOLS  # the caregiver's own notes
