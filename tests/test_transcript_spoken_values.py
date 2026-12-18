"""Visit transcripts (feedback 2026-12-15): the subject of a filed name never
carries a year (with or without its month word), and values a doctor SAID are
extracted by the LLM lab stage as unverified facts that never hide a printed one.
Synthetic values and dates only (2027+)."""

import pytest

from oncofiles import auto_extract_loop
from oncofiles.curated import naming
from oncofiles.tools import clinical_facts as cf


@pytest.mark.parametrize(
    ("subject", "token"),
    [
        ("chemo control Nov 2027", "ChemoControl"),
        ("ChemoControlNov2027", "ChemoControl"),
        ("Kontrola novembra 2028", "Kontrola"),
        ("Sept 2029 review", "Review"),
        ("CT 2027 a 2028", "CTA"),
        ("2027", None),
        ("Nov2027", None),
        # not a year: kept
        ("Vitamin D3 1000 IU", "VitaminD31000IU"),
        ("Covid19 booster", "Covid19Booster"),
        ("Maj kontrola", "MajKontrola"),
    ],
)
def test_subject_never_carries_a_year(subject, token):
    assert naming.subject_token(subject) == token


def test_a_transcript_name_with_a_heard_month_and_year_is_standard_without_it():
    fields = naming.NameFields(
        date="20270312", patient="JanaTestova", institution="Unknown", doc_type="Transcript",
        doctor="Unknown", hospital="Unknown", subject="chemo control November 2026",
    )  # fmt: skip
    name = naming.build_filename(fields, "txt")
    assert "2026" not in name and "November" not in name
    assert name.endswith("ChemoControl.txt")
    assert naming.is_standard(name)


def test_transcripts_get_the_automatic_lab_stage_videos_do_not():
    assert "transcript" in auto_extract_loop.LAB_CATEGORIES
    assert "transcript" not in auto_extract_loop.CLINICAL_SKIP_CATEGORIES
    assert "video" not in auto_extract_loop.LAB_CATEGORIES


def test_a_spoken_value_never_hides_the_printed_one():
    """The same code, day and value printed on a lab sheet and said in a
    transcript: the printed (machine) one is kept, the spoken one is listed as
    its duplicate, never the other way round."""
    base = {"code": "CEA", "value_text": None, "page_number": 1, "effective_at": "2027-03-03",
            "value_canonical": 17.2}  # fmt: skip
    spoken = '{"unverified_reasons": ["spoken_transcript"]}'
    rows = [
        {**base, "id": 2, "verification": "unverified", "source_document_id": 21,
         "metadata_json": spoken, "extracted_by": "llm-lab-v12/test-model"},
        {**base, "id": 1, "verification": "machine", "source_document_id": 20,
         "metadata_json": "{}", "extracted_by": None},
    ]  # fmt: skip
    kept, dropped = cf._dedupe(rows)
    assert [r["id"] for r in kept] == [1]
    assert [(d["removed"]["fact_id"], d["kept"]["fact_id"]) for d in dropped] == [(2, 1)]
