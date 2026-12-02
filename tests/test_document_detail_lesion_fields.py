"""``document_detail`` facts carry optional printed sizes (2026-12-02).

A dashboard client saw only ``label``, ``value`` and ``unit`` of a CT lesion:
the stored printed form ("23 x 18", a range "9-10") and the dimensions were
not returned. ``_detail_extras`` adds ``value_text``, ``category`` and, for a
lesion size, ``size`` (stored metadata keys only). No existing key changes.
Synthetic values only.
"""

from __future__ import annotations

import json

from oncofiles.tools import clinical_facts as cf

WIDE, NARROW = 23.0, 18.0


def _lesion(**kw):
    meta = {
        "dims_mm": [WIDE, NARROW],
        "size_basis": "longest_printed_dimension",
        "date_source": "printed",
        "imaging_procedure_id": 7,
        "evidence_extra": "x",
    }
    return {"code": "LESION_SIZE", "category": "imaging", "value_num": WIDE,
            "value_text": "23 x 18", "metadata_json": json.dumps(meta), **kw}  # fmt: skip


def test_lesion_gets_printed_form_and_size():
    out = cf._detail_extras(_lesion())
    assert out["value_text"] == "23 x 18" and out["category"] == "imaging"
    assert out["size"] == {"dims_mm": [WIDE, NARROW], "size_basis": "longest_printed_dimension",
                           "date_source": "printed", "imaging_procedure_id": 7}  # fmt: skip
    assert "evidence_extra" not in out["size"]  # only the listed metadata keys


def test_plain_lab_value_gets_nothing_new():
    assert cf._detail_extras({"code": "HGB", "value_num": 120.0, "value_text": None}) == {}


def test_text_only_fact_keeps_value_as_before():
    out = cf._detail_extras({"code": "X", "value_num": None, "value_text": "pozitivny"})
    assert "value_text" not in out  # "value" already is the text


def test_unreadable_metadata_is_ignored():
    out = cf._detail_extras(_lesion(metadata_json="{not json"))
    assert "size" not in out and out["value_text"] == "23 x 18"
