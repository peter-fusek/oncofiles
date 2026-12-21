"""Synthetic vocabulary and context for the chat tidy tests (#1559).

Invented values only; dates in 2027 or later.
"""

from __future__ import annotations

from datetime import date

from oncofiles.chat_tidy import TidyContext

TODAY = date(2027, 6, 15)  # a Tuesday
BIRTH = date(2027, 1, 12)  # an infant record: synthetic years only

VOCAB_ROWS: list[dict] = [
    {"code": "GLU", "category": "lab", "name_sk": "Glukóza", "name_en": "Glucose",
     "unit_canonical": "mmol/L", "aliases": ["GLU", "Glukóza", "Glucose", "S-Glukóza", "Glykémia",
     "Glykemie"], "unit_conversions": {"mg/dl": 0.0555}, "plausible_low": 0, "plausible_high": 60},
    {"code": "CHOL", "category": "lab", "name_sk": "Cholesterol celkový",
     "name_en": "Total cholesterol", "unit_canonical": "mmol/L",
     "aliases": ["Cholesterol", "Celkový cholesterol", "Total cholesterol"],
     "unit_conversions": {"mg/dl": 0.02586}, "plausible_low": 0, "plausible_high": 50},
    {"code": "HGB", "category": "lab", "name_sk": "Hemoglobín", "name_en": "Haemoglobin",
     "unit_canonical": "g/L", "aliases": ["HGB", "Hemoglobín", "Hemoglobin"],
     "unit_conversions": {"g/dl": 10}, "plausible_low": 20, "plausible_high": 250},
    {"code": "CRP", "category": "lab", "name_sk": "C-reaktívny proteín", "name_en": "CRP",
     "unit_canonical": "mg/L", "aliases": ["CRP", "C-reaktívny proteín"],
     "unit_conversions": {}, "plausible_low": 0, "plausible_high": 1000},
    {"code": "CREA", "category": "lab", "name_sk": "Kreatinín", "name_en": "Creatinine",
     "unit_canonical": "µmol/L", "aliases": ["CREA", "Kreatinín", "Kreatinin", "Creatinine"],
     "unit_conversions": {"mg/dl": 88.4}, "plausible_low": 5, "plausible_high": 2000},
    {"code": "HBA1C", "category": "lab", "name_sk": "Glykovaný hemoglobín", "name_en": "HbA1c",
     "unit_canonical": "%", "aliases": ["HbA1c", "Glykovaný hemoglobín"],
     "unit_conversions": {}, "plausible_low": 2, "plausible_high": 20},
    {"code": "CA19_9", "category": "lab", "name_sk": "CA 19-9", "name_en": "CA 19-9",
     "unit_canonical": "U/mL", "aliases": ["CA 19-9", "CA19-9"], "unit_conversions": {},
     "plausible_low": 0, "plausible_high": 100000},
    {"code": "VITD", "category": "lab", "name_sk": "Vitamín D", "name_en": "Vitamin D",
     "unit_canonical": "nmol/L", "aliases": ["Vitamín D", "25-OH vitamín D", "VITD"],
     "unit_conversions": {"ng/ml": 2.496}, "plausible_low": 0, "plausible_high": 1000},
    {"code": "NEUTROPHILS", "category": "lab", "name_sk": "Neutrofily", "name_en": "Neutrophils",
     "unit_canonical": "10^9/L", "aliases": ["Neutrofily", "Neutrophils"],
     "unit_conversions": {}, "plausible_low": 0, "plausible_high": 100},
    {"code": "WEIGHT", "category": "vital", "name_sk": "Hmotnosť", "name_en": "Body weight",
     "unit_canonical": "kg", "aliases": ["Hmotnosť", "Váha", "Weight", "Hmotnost"],
     "unit_conversions": {}, "plausible_low": 1, "plausible_high": 400},
    {"code": "BP_SYS", "category": "vital", "name_sk": "Krvný tlak systolický",
     "name_en": "Systolic blood pressure", "unit_canonical": "mmHg",
     "aliases": ["TK sys", "Systolický tlak", "Systolic", "Tlak"], "unit_conversions": {},
     "plausible_low": 40, "plausible_high": 300},
    {"code": "TEMP", "category": "vital", "name_sk": "Telesná teplota",
     "name_en": "Body temperature", "unit_canonical": "°C",
     "aliases": ["TT", "Teplota", "Temperature", "Horúčka"], "unit_conversions": {},
     "plausible_low": 25, "plausible_high": 45},
    {"code": "ECOG", "category": "vital", "name_sk": "ECOG", "name_en": "ECOG",
     "unit_canonical": None, "aliases": ["ECOG"], "unit_conversions": {},
     "plausible_low": 0, "plausible_high": 5},
    {"code": "KI67", "category": "biomarker", "name_sk": "Ki-67", "name_en": "Ki-67",
     "unit_canonical": None, "aliases": ["Ki-67", "Ki67"], "unit_conversions": {}},
    {"code": "PDL1", "category": "biomarker", "unit_canonical": None,
     "name_sk": "Ligand (test)", "name_en": "Ligand (test)",
     "aliases": ["PDL1", "PD-L1"], "unit_conversions": {}},
    {"code": "HR_REST", "category": "device_metric", "name_sk": "Pokojový tep",
     "name_en": "Resting heart rate", "unit_canonical": "/min", "aliases": [],
     "unit_conversions": {"bpm": 1}},
]  # fmt: skip


def context(birth: date | None = BIRTH, today: date = TODAY) -> TidyContext:
    return TidyContext.from_rows(VOCAB_ROWS, birth_date=birth, today=today)


_SEQ = iter(range(1, 10_000_000))


def item(**fields) -> dict:
    """A chat item with a fresh external_id; ``None`` values are dropped."""
    out = {"external_id": f"t-{next(_SEQ)}", "kind": "lab_result"}
    out.update(fields)
    return {k: v for k, v in out.items() if v is not None}
