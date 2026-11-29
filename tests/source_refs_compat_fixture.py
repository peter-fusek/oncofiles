"""A fixture of the read tools #1051 extended, for the backward-compatibility lock.

``outputs()`` seeds a fresh database and returns the JSON outputs of
``fact_series``, ``document_detail``, ``timeline``, ``search_documents`` and
``dashboard_feed``. It imports only modules that exist before #1051, so the
same function produced ``tests/fixtures/source_refs_compat_snapshot.json``
from origin/main's code (``python -m tests.source_refs_compat_fixture``):
every key of that snapshot must keep its value (``test_1052_source_refs``).

Synthetic data only: invented titles, ids and values, dates in 2027.
"""

from __future__ import annotations

import asyncio
import json
import sys

PATIENT = "00000000-0000-4000-8000-000000000001"
DRIVE_A = "1SynthCompatDriveA_000-aa"
DRIVE_B = "1SynthCompatDriveB_000-bb"
# id, file_id, filename, title, category, date, gdrive_id, source_url
DOCS = [
    (61001, "t:compat-a", "Compat_A.pdf", "Krvny obraz", "labs", "2027-02-03", DRIVE_A, None),
    (61002, "holding:compat-b", "Compat_B.pdf", None, "labs", "2027-02-10", DRIVE_B, None),
    (61003, f"gdrive:{DRIVE_B}", "Compat_C.pdf", "Sprava", "report", "2027-02-17", None,
     "https://example.org/compat-c"),
]  # fmt: skip
# document, day, code, value, flag, page, fhir_id
FACTS = [
    (61001, "2027-02-02", "HGB", 118.0, "L", 1, "cafecafe-0000-5000-8000-00000000000a"),
    (61002, "2027-02-09", "HGB", 121.0, "L", 2, "cafecafe-0000-5000-8000-00000000000b"),
    (61003, "2027-02-16", "PLT", 140.0, "L", None, "cafecafe-0000-5000-8000-00000000000c"),
]


class _Ctx:
    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


async def seed(db) -> None:
    for did, fid, fn, title, cat, day, gid, url in DOCS:
        await db.db.execute(
            "INSERT INTO documents (id, file_id, filename, original_filename, title, category, "
            "document_date, gdrive_id, source_url, mime_type, size_bytes, patient_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'application/pdf', 1, ?)",
            (did, fid, fn, fn, title, cat, day, gid, url, PATIENT),
        )
    for did, day, code, value, flag, page, fhir in FACTS:
        await db.db.execute(
            "INSERT INTO clinical_records (patient_id, record_type, source_document_id, param, "
            "code, occurred_at, value_canonical, verification, flag, page_number, evidence, "
            "fhir_id, metadata_json, source) "
            "VALUES (?, 'lab', ?, ?, ?, ?, ?, 'machine', ?, ?, ?, ?, '{}', 't')",
            (PATIENT, did, code, code, day, value, flag, page, f"{code} {value}", fhir),
        )
    await db.db.commit()


async def outputs(db) -> dict:
    """The five outputs for the seeded fixture (``generated_at`` dropped)."""
    from oncofiles.tools import clinical_facts as cf
    from oncofiles.tools import documents

    ctx = _Ctx(db)
    feed = json.loads(await cf.dashboard_feed(ctx))
    feed.pop("generated_at", None)
    return {
        "fact_series": json.loads(await cf.fact_series(ctx, codes=["HGB", "PLT"])),
        "document_detail": {
            str(d[0]): json.loads(await cf.document_detail(ctx, document_id=d[0])) for d in DOCS
        },
        "timeline": json.loads(await cf.timeline(ctx)),
        "search_documents": json.loads(await documents.search_documents(ctx)),
        "dashboard_feed": feed,
    }


async def _main() -> dict:
    from oncofiles.database import Database
    from oncofiles.patient_middleware import _current_patient_id

    db = Database(":memory:")
    await db.connect()
    await db.migrate()
    token = _current_patient_id.set(PATIENT)
    try:
        await seed(db)
        return await outputs(db)
    finally:
        _current_patient_id.reset(token)
        await db.close()


if __name__ == "__main__":
    json.dump(asyncio.run(_main()), sys.stdout, ensure_ascii=False, indent=1, sort_keys=True)
