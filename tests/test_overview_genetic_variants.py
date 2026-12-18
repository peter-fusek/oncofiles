"""patient_overview shows every distinct genetic variant of a gene.

q1b audit 2026-12-16: the overview kept only the newest row per gene, so one of
two printed ATM variants disappeared, and a later bone-marrow result ("no
deletion") hid the tumour's TP53 variant. Synthetic values only.
"""

from __future__ import annotations

import json

from oncofiles.tools import clinical_facts as cf
from tests.helpers import PRIMARY_TEST_UUID
from tests.test_clinical_extract import _ctx

PID = PRIMARY_TEST_UUID


async def _row(db, category, code, value, day):
    await db.db.execute(
        "INSERT INTO clinical_records (patient_id, record_type, code, param, value_text, "
        "occurred_at, verification, source) VALUES (?, ?, ?, ?, ?, ?, 'machine', 'test')",
        (PID, category, code, code, value, day),
    )
    await db.db.commit()


async def test_distinct_variants_of_one_gene_all_show_biomarkers_stay_newest(db):
    await _row(db, "genetic_variant", "ATM", "c.11A>G", "2027-03-01")
    await _row(db, "genetic_variant", "ATM", "c.22dup p.(Leu8Profs*3)", "2027-03-01")
    await _row(db, "genetic_variant", "TP53", "c.33+1G>T", "2027-03-01")
    await _row(db, "genetic_variant", "TP53", "bez delécie génu", "2027-07-01")
    await _row(db, "biomarker", "MSI", "MSI-H", "2027-01-01")
    await _row(db, "biomarker", "MSI", "MSS", "2027-03-01")

    dm = json.loads(await cf.patient_overview(_ctx(db)))["diagnoses_and_markers"]
    by_code: dict[str, set] = {}
    for d in dm:
        if d["kind"] != "condition":
            by_code.setdefault(d["code"], set()).add(d["value"])
    assert by_code["ATM"] == {"c.11A>G", "c.22dup p.(Leu8Profs*3)"}
    assert by_code["TP53"] == {"c.33+1G>T", "bez delécie génu"}
    assert by_code["MSI"] == {"MSS"}  # a biomarker: still the newest per code
