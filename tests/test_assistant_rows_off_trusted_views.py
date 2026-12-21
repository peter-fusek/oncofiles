"""Assistant-entered rows never reach the trusted views (#1554). Synthetic data only.

A row an AI assistant entered through a user tool (#1387: ``extracted_by =
assistant:<client kind>``) has no printed source. Even confirmed by a person
(``verified``) and dated after a printed value, it is never the latest value
(``latest_fact_v``, ``patient_overview.latest_key_values``), never a
``timeline_v`` row and never on a public read-only page. The ``timeline`` tool
shows it apart, labelled, in ``entered_by_assistant``; ``fact_series`` still
lists it with its label.
"""

from __future__ import annotations

import json
from datetime import date

from oncofiles import public_links
from oncofiles.database import Database
from oncofiles.tools import clinical_facts as cf
from tests.helpers import PRIMARY_TEST_UUID, make_doc

PID = PRIMARY_TEST_UUID
PRINTED_DAY = "2027-03-01"
TYPED_DAY = "2027-04-01"  # later than the printed value on purpose
PRINTED_VALUE = 4.2
TYPED_VALUE = 77.7
META_ONLY_VALUE = 66.6
ASSISTANT_META = json.dumps({"authored_by": "assistant", "client_kind": "claude"})


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


async def _insert(db: Database, **kw) -> int:
    row = {
        "patient_id": PID, "record_type": "lab", "code": "CEA", "param": "CEA",
        "unit": "ng/mL", "flag": "H", "source": "manual",
    }  # fmt: skip
    row.update(kw)
    cols = ", ".join(row)
    async with db.db.execute(
        f"INSERT INTO clinical_records ({cols}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
        tuple(row.values()),
    ) as cur:
        rid = cur.lastrowid
    await db.db.commit()
    return rid


async def _seed(db: Database) -> dict:
    doc = await db.insert_document(
        make_doc(
            file_id="assistant-views-1",
            filename="20270301_Test_SynthClinic_Labs_PrintedValue.pdf",
            document_date=date(2027, 3, 1),
        ),
        patient_id=PID,
    )
    printed = await _insert(
        db, source_document_id=doc.id, occurred_at=PRINTED_DAY, value_num=PRINTED_VALUE,
        verification="machine", extracted_by="rule:test", page_number=1,
    )  # fmt: skip
    typed = await _insert(
        db, occurred_at=TYPED_DAY, value_num=TYPED_VALUE, verification="verified",
        extracted_by="assistant:claude", metadata_json=ASSISTANT_META,
    )  # fmt: skip
    return {"doc": doc.id, "printed": printed, "typed": typed}


async def _ids(db: Database, view: str, where: str = "1=1") -> set[int]:
    id_col = "entity_id" if view == "timeline_v" else "id"
    async with db.db.execute(
        f"SELECT {id_col} FROM {view} WHERE patient_id = ? AND {where}",  # noqa: S608
        (PID,),
    ) as cur:
        return {r[0] for r in await cur.fetchall()}


async def test_latest_fact_view_keeps_the_printed_value(db: Database):
    ids = await _seed(db)
    assert await _ids(db, "latest_fact_v") == {ids["printed"]}
    rows = await db.latest_fact_rows(patient_id=PID)
    assert [r["value_num"] for r in rows] == [PRINTED_VALUE]


async def test_timeline_view_leaves_assistant_rows_out(db: Database):
    ids = await _seed(db)
    facts = await _ids(db, "timeline_v", "entity = 'fact'")
    assert facts == {ids["printed"]}


async def test_null_extracted_by_rows_stay_in_both_views(db: Database):
    """COALESCE: a legacy / manual row without extracted_by is not dropped."""
    legacy = await _insert(db, occurred_at="2027-05-01", value_num=1.5, verification="machine")
    assert legacy in await _ids(db, "latest_fact_v")
    assert legacy in await _ids(db, "timeline_v", "entity = 'fact'")


async def test_overview_latest_key_values_is_the_printed_value(db: Database):
    await _seed(db)
    overview = json.loads(await cf.patient_overview(_Ctx(db)))
    cea = [r for r in overview["latest_key_values"] if r["code"] == "CEA"]
    assert len(cea) == 1
    assert cea[0]["value"] == PRINTED_VALUE
    assert cea[0]["method"] != "assistant"


async def test_fact_series_still_lists_the_assistant_value_labelled(db: Database):
    await _seed(db)
    series = json.loads(await cf.fact_series(_Ctx(db), codes=["CEA"]))
    blob = json.dumps(series)
    assert str(TYPED_VALUE) in blob
    labelled = [d for d in _walk(series) if d.get("method") == "assistant"]
    assert labelled


async def test_timeline_tool_shows_assistant_rows_only_in_their_section(db: Database):
    ids = await _seed(db)
    tl = json.loads(await cf.timeline(_Ctx(db)))
    assert {r["entity_id"] for r in tl["rows"] if r.get("entity") == "fact"} == {ids["printed"]}
    section = tl["entered_by_assistant"]
    assert [r["entity_id"] for r in section["rows"]] == [ids["typed"]]
    row = section["rows"][0]
    assert row["method"] == "assistant"
    assert row["at"] == TYPED_DAY
    assert row["source_ref"]["fact_id"]
    assert section["omitted"] == 0
    assert section["note"]


async def test_timeline_section_is_bounded_and_counts_the_rest(db: Database):
    extra = cf.ASSISTANT_SECTION_MAX + 3
    for i in range(extra):
        await _insert(
            db, occurred_at=f"2027-06-{1 + i % 28:02d}", value_num=float(i),
            verification="unverified", extracted_by="assistant:chatgpt",
        )  # fmt: skip
    section = json.loads(await cf.timeline(_Ctx(db)))["entered_by_assistant"]
    assert len(section["rows"]) == cf.ASSISTANT_SECTION_MAX
    assert section["omitted"] == extra - cf.ASSISTANT_SECTION_MAX


async def test_timeline_section_is_patient_scoped(db: Database):
    other = "00000000-0000-4000-8000-0000000015a4"
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (other, "assistant-views-other", "Otto Invented"),
    )
    await db.db.commit()
    await _insert(db, patient_id=other, occurred_at=TYPED_DAY, value_num=TYPED_VALUE,
                  verification="verified", extracted_by="assistant:claude")  # fmt: skip
    rows, total = await db.assistant_timeline_rows(patient_id=PID)
    assert rows == [] and total == 0


async def test_public_page_never_shows_assistant_rows(db: Database):
    await _seed(db)
    # metadata-only mark: no assistant extracted_by, so latest_fact_v keeps it
    # (newest verified CEA); the page's own filter must drop it
    await _insert(
        db, occurred_at="2027-07-01", value_num=META_ONLY_VALUE, verification="verified",
        extracted_by=None, metadata_json=ASSISTANT_META,
    )  # fmt: skip
    page = await public_links.render_page(db, {"patient_id": PID}, "en")
    assert str(TYPED_VALUE) not in page
    assert str(META_ONLY_VALUE) not in page


async def test_public_page_shows_the_printed_value_when_nothing_newer(db: Database):
    await _seed(db)
    page = await public_links.render_page(db, {"patient_id": PID}, "en")
    assert str(PRINTED_VALUE) in page
    assert str(TYPED_VALUE) not in page


async def test_public_page_drops_assistant_treatment_events(db: Database):
    """``add_treatment_event`` marks only the event metadata (#1387)."""
    for title, meta in (("Typed cycle", ASSISTANT_META), ("Legacy cycle", "{}")):
        await db.db.execute(
            "INSERT INTO treatment_events (event_date, event_type, title, patient_id, metadata) "
            "VALUES (?, 'chemo', ?, ?, ?)",
            ("2027-05-03", title, PID, meta),
        )
    await db.db.commit()
    page = await public_links.render_page(db, {"patient_id": PID}, "en")
    assert "Typed cycle" not in page
    assert "Legacy cycle" in page


def test_assistant_row_helper_marks():
    assert public_links._assistant_row({"extracted_by": "assistant:claude"})
    assert public_links._assistant_row({"metadata_json": ASSISTANT_META})
    assert public_links._assistant_row({"metadata": {"authored_by": "assistant"}})
    assert not public_links._assistant_row({"extracted_by": "device:apple_health"})
    assert not public_links._assistant_row({"extracted_by": "calendar"})
    assert not public_links._assistant_row({"extracted_by": None, "metadata_json": "{bad"})


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)
