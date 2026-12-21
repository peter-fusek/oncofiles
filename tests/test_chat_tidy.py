"""Deterministic chat tidy (#1559 Tier 0): synthetic SK / CZ / EN items.

Every value and date is invented (dates in 2027 or later; "today" is
2027-06-15). No DB, no model: the module is pure.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pytest

from oncofiles import chat_tidy, llm_usage, mcp_errors
from oncofiles.chat_tidy import (
    NEEDS_INFO_CODES,
    REFUSAL_CODES,
    VERIFICATION_LABEL,
    TidyContext,
    tidy_item,
    tidy_items,
)
from tests.chat_tidy_fixtures import BIRTH, TODAY, VOCAB_ROWS, context, item

ROOT = Path(__file__).resolve().parents[1]
CTX = context()

# (kind, name_as_said, said_span, value_as_said, unit_as_said, when_as_said, when_iso,
#  expected: outcome or needs_info code, then optional checks)
T = "tidied"
CASES: list[tuple] = [
    # ── SK labs, decimal comma, canonical unit ──
    ("lab_result", "glukóza", "glukóza 6,2 mmol/l", "6,2", "mmol/l", None, None,
     T, {"code": "GLU", "value_num": 6.2, "unit_canonical": "mmol/L", "date_source": "unknown"}),
    ("lab_result", "glukóza", "včera som mala glukózu 5,8 mmol/l", "5,8", "mmol/l", "včera", None,
     T, {"value_num": 5.8, "effective_date": "2027-06-14", "date_precision": "day",
         "date_source": "said"}),
    ("lab_result", "glykémia", "glykémia ráno 7,1 mmol/l", "7,1", "mmol/l", None, None,
     T, {"code": "GLU"}),
    ("lab_result", "glukóza", "glukóza 108 mg/dl", "108", "mg/dl", None, None,
     T, {"value_num": 5.994, "unit_canonical": "mmol/L", "flags": ["unit_converted"]}),
    ("lab_result", "glukóza", "glukóza 108 mg/dL", "108", "mg/dL", None, None,
     T, {"value_num": 5.994}),
    ("lab_result", "glukóza", "glukóza 6.2 mmol/l", "6.2", "mmol/l", None, None,
     T, {"value_num": 6.2}),
    ("lab_result", "glukóza", "glukóza 6,2mmol/l", "6,2", "mmol/l", None, None,
     T, {"value_num": 6.2}),
    ("lab_result", "glukóza", "glukóza 6,2 mmol / l", "6,2", "mmol/l", None, None,
     T, {"value_num": 6.2}),
    ("lab_result", "glukóza", "glukóza bola 6,2 mmol/l", "6,2 mmol/l", None, None, None,
     T, {"value_num": 6.2}),
    ("lab_result", "cholesterol", "cholesterol 5,4 mmol/l", "5,4", "mmol/l", None, None,
     T, {"code": "CHOL", "value_num": 5.4}),
    ("lab_result", "cholesterol", "cholesterol 200 mg/dl", "200", "mg/dl", None, None,
     T, {"code": "CHOL", "value_num": 5.172}),
    ("lab_result", "celkový cholesterol", "celkový cholesterol 4,9 mmol/l", "4,9", "mmol/l",
     None, None, T, {"code": "CHOL"}),
    ("lab_result", "hemoglobín", "hemoglobín 128 g/l", "128", "g/l", None, None,
     T, {"code": "HGB", "value_num": 128.0}),
    ("lab_result", "hemoglobín", "hemoglobín 12,8 g/dl", "12,8", "g/dl", None, None,
     T, {"code": "HGB", "value_num": 128.0}),
    ("lab_result", "CRP", "CRP mi vyšlo 12 mg/l", "12", "mg/l", None, None,
     T, {"code": "CRP", "value_num": 12.0}),
    ("lab_result", "CRP", "CRP pod 5 mg/l", "pod 5", "mg/l", None, None,
     T, {"value_num": 5.0, "value_comparator": "<"}),
    ("lab_result", "CRP", "CRP <5 mg/l", "<5", "mg/l", None, None,
     T, {"value_comparator": "<"}),
    ("lab_result", "CRP", "CRP < 0,6 mg/l", "< 0,6", "mg/l", None, None,
     T, {"value_num": 0.6, "value_comparator": "<"}),
    ("lab_result", "CRP", "CRP ≤ 3 mg/l", "≤ 3", "mg/l", None, None,
     T, {"value_comparator": "<="}),
    ("lab_result", "kreatinín", "kreatinín 82 µmol/l", "82", "µmol/l", None, None,
     T, {"code": "CREA", "value_num": 82.0}),
    ("lab_result", "kreatinín", "kreatinín 82 umol/l", "82", "umol/l", None, None,
     T, {"code": "CREA"}),
    ("lab_result", "kreatinín", "kreatinín 0,9 mg/dl", "0,9", "mg/dl", None, None,
     T, {"value_num": 79.56}),
    ("lab_result", "HbA1c", "HbA1c 5,9 %", "5,9", "%", None, None,
     T, {"code": "HBA1C", "value_num": 5.9}),
    ("lab_result", "HbA1c", "HbA1c mám 6,1 %", "6,1", "%", None, None,
     T, {"code": "HBA1C"}),
    ("lab_result", "CA 19-9", "CA 19-9 bolo 35 U/ml", "35", "U/ml", None, None,
     T, {"code": "CA19_9", "value_num": 35.0}),
    ("lab_result", "vitamín D", "vitamín D 62 nmol/l", "62", "nmol/l", None, None,
     T, {"code": "VITD", "value_num": 62.0}),
    ("lab_result", "vitamín D", "vitamín D 25 ng/ml", "25", "ng/ml", None, None,
     T, {"code": "VITD", "value_num": 62.4}),
    ("lab_result", "neutrofily", "neutrofily 2,1 10^9/l", "2,1", "10^9/l", None, None,
     T, {"code": "NEUTROPHILS"}),
    ("lab_result", "neutrofily", "neutrofily 2,1 x10^9/l", "2,1", "x10^9/l", None, None,
     T, {"code": "NEUTROPHILS"}),
    # ── CZ ──
    ("lab_result", "glykemie", "glykemie 5,6 mmol/l", "5,6", "mmol/l", None, None,
     T, {"code": "GLU"}),
    ("lab_result", "glukóza", "včera jsem měla glukózu 6,4 mmol/l", "6,4", "mmol/l", "včera",
     None, T, {"effective_date": "2027-06-14"}),
    ("lab_result", "cholesterol", "cholesterol v březnu 5,1 mmol/l", "5,1", "mmol/l",
     "v březnu", None, T, {"effective_date": "2027-03", "date_precision": "month"}),
    ("lab_result", "kreatinin", "kreatinin 90 µmol/l", "90", "µmol/l", None, None,
     T, {"code": "CREA"}),
    ("lab_result", "hemoglobin", "hemoglobin 135 g/l loni v září", "135", "g/l",
     "loni v září", None, T, {"effective_date": "2026-09", "date_precision": "month"}),
    ("lab_result", "CRP", "CRP méně než 1 mg/l", "méně než 1", "mg/l", None, None,
     T, {"value_comparator": "<"}),
    # ── EN ──
    ("lab_result", "glucose", "my glucose was 5.4 mmol/l yesterday", "5.4", "mmol/l",
     "yesterday", None, T, {"code": "GLU", "effective_date": "2027-06-14"}),
    ("lab_result", "glucose", "glucose 99 mg/dl today", "99", "mg/dl", "today", None,
     T, {"value_num": 5.4945, "effective_date": "2027-06-15"}),
    ("lab_result", "haemoglobin", "haemoglobin 13.2 g/dl", "13.2", "g/dl", None, None,
     T, {"code": "HGB", "value_num": 132.0}),
    ("lab_result", "creatinine", "creatinine was 1.1 mg/dl in March", "1.1", "mg/dl",
     "in March", None, T, {"effective_date": "2027-03", "date_precision": "month"}),
    ("lab_result", "CRP", "CRP less than 3 mg/l", "less than 3", "mg/l", None, None,
     T, {"value_comparator": "<"}),
    ("lab_result", "CRP", "CRP above 10 mg/l", "above 10", "mg/l", None, None,
     T, {"value_comparator": ">"}),
    ("lab_result", "total cholesterol", "total cholesterol 4.8 mmol/l", "4.8", "mmol/l",
     None, None, T, {"code": "CHOL"}),
    ("lab_result", "vitamin D", "vitamin D 30 ng/ml last year in October", "30", "ng/ml",
     "last year in October", None, T, {"effective_date": "2026-10"}),
    # ── vitals ──
    ("vital_sign", "váha", "váha 72 kg", "72", "kg", None, None, T, {"code": "WEIGHT"}),
    ("vital_sign", "hmotnosť", "hmotnosť dnes 68,5 kg", "68,5", "kg", "dnes", None,
     T, {"value_num": 68.5, "effective_date": "2027-06-15"}),
    ("vital_sign", "weight", "weight 80 kg", "80", "kg", None, None, T, {"code": "WEIGHT"}),
    ("vital_sign", "teplota", "teplota 37,8 °C", "37,8", "°C", None, None,
     T, {"code": "TEMP", "value_num": 37.8}),
    ("vital_sign", "teplota", "teplota 38,2 °c včera večer", "38,2", "°c", "včera", None,
     T, {"effective_date": "2027-06-14"}),
    ("vital_sign", "tlak", "tlak 135/85", "135", "mmHg", None, None, "unit_missing", {}),
    ("vital_sign", "tlak", "tlak 135/85 mmHg", "135", "mmHg", None, None,
     T, {"code": "BP_SYS", "value_num": 135.0}),
    ("vital_sign", "systolický tlak", "systolický tlak 128 mmHg", "128", "mmHg", None, None,
     T, {"code": "BP_SYS"}),
    ("vital_sign", "ECOG", "ECOG 1", "1", None, None, None, T, {"code": "ECOG", "value_num": 1.0}),
    ("vital_sign", "ECOG", "ECOG 1 bod", "1", "bod", None, None, "unit_missing", {}),
    # ── dates ──
    ("lab_result", "glukóza", "glukóza 15.3.2027 5,9 mmol/l", "5,9", "mmol/l", "15.3.2027",
     None, T, {"effective_date": "2027-03-15", "date_precision": "day"}),
    ("lab_result", "glukóza", "glukóza 15. marca 5,9 mmol/l", "5,9", "mmol/l", "15. marca",
     None, T, {"effective_date": "2027-03-15"}),
    ("lab_result", "glukóza", "glukóza v marci 5,9 mmol/l", "5,9", "mmol/l", "v marci", None,
     T, {"effective_date": "2027-03", "date_precision": "month", "date_source": "said"}),
    ("lab_result", "glukóza", "glukóza v júli 5,9 mmol/l", "5,9", "mmol/l", "v júli", None,
     T, {"effective_date": "2026-07"}),
    ("lab_result", "glukóza", "glukóza v marci 2028 5,9 mmol/l", "5,9", "mmol/l",
     "v marci 2028", None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 03/2027 5,9 mmol/l", "5,9", "mmol/l", "03/2027", None,
     T, {"effective_date": "2027-03", "date_precision": "month"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l minulý štvrtok", "5,9", "mmol/l",
     "minulý štvrtok", None, T, {"effective_date": "2027-06-10"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l loni", "5,9", "mmol/l", "loni", None,
     "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l loni", "5,9", "mmol/l", "loni", "2026-11",
     T, {"effective_date": "2026-11", "date_precision": "month",
         "date_source": "assistant_resolved"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l pred týždňom", "5,9", "mmol/l",
     "pred týždňom", "2027-06-08", T, {"effective_date": "2027-06-08",
                                        "date_source": "assistant_resolved"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l pred týždňom", "5,9", "mmol/l",
     "pred týždňom", None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "2027-06-01",
     T, {"effective_date": "2027-06-01", "date_source": "assistant_resolved"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l včera", "5,9", "mmol/l", "včera",
     "2027-06-14", T, {"effective_date": "2027-06-14", "date_source": "said"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l včera", "5,9", "mmol/l", "včera",
     "2027-06-10", "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza v marci 5,9 mmol/l", "5,9", "mmol/l", "v marci",
     "2027-03-20", T, {"effective_date": "2027-03", "date_source": "said"}),
    ("lab_result", "glukóza", "glukóza v marci 5,9 mmol/l", "5,9", "mmol/l", "v marci",
     "2027-04-02", "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "2027-06-16",
     T, {"effective_date": "2027-06-16"}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "2027-06-17",
     "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "1899-12-31",
     "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "2027-02-30",
     "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "budúci týždeň",
     "too_long", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l", "5,9", "mmol/l", None, "2027/06/01",
     "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l 12.1.2027", "5,9", "mmol/l", "12.1.2027",
     None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l od 1.3.", "5,9", "mmol/l", "od 1.3.", None,
     "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l 1.-3. marca", "5,9", "mmol/l",
     "1.-3. marca", None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l 14.3. a 15.3.", "5,9", "mmol/l",
     "14.3. a 15.3.", None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l 20.6.2027", "5,9", "mmol/l", "20.6.2027",
     None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza 5,9 mmol/l v marci alebo apríli", "5,9", "mmol/l",
     "v marci alebo apríli", None, "date_ambiguous", {}),
    ("lab_result", "glukóza", "glukóza tento rok v januári 5,2 mmol/l", "5,2", "mmol/l",
     "tento rok v januári", None, T, {"effective_date": "2027-01"}),
    ("lab_result", "glukóza", "glukóza 5,2 mmol/l v júni", "5,2", "mmol/l", "v júni", None,
     T, {"effective_date": "2027-06"}),
    # ── names ──
    ("lab_result", "cukor", "cukor 6 a pol", "6 a pol", None, None, None,
     "name_unrecognised", {}),
    ("lab_result", "glukóza", "glukóza 6 a pol", "6 a pol", None, None, None,
     "value_not_in_quote", {}),
    ("lab_result", "glukóza", "glukóza šesť celých dva", "šesť celých dva", "mmol/l", None, None,
     "value_not_in_quote", {}),
    ("lab_result", "neurofily", "neurofily 2,1 10^9/l", "2,1", "10^9/l", None, None,
     T, {"code": "NEUTROPHILS", "code_status": "proposed", "flags": ["label_fuzzy"]}),
    ("lab_result", "glukoza", "glukoza 6,0 mmol/l", "6,0", "mmol/l", None, None,
     T, {"code": "GLU", "code_status": "matched"}),
    ("lab_result", "tajomná hodnota", "tajomná hodnota 3 mmol/l", "3", "mmol/l", None, None,
     "name_unrecognised", {}),
    ("lab_result", "pokojový tep", "pokojový tep 58 bpm", "58", "bpm", None, None,
     "name_unrecognised", {}),
    ("lab_result", "glukóza", "cholesterol 5,4 mmol/l", "5,4", "mmol/l", None, None,
     "name_unrecognised", {}),
    ("lab_result", "S-Glukóza", "S-Glukóza 5,5 mmol/l", "5,5", "mmol/l", None, None,
     T, {"code": "GLU"}),
    ("lab_result", "GLU", "GLU 5,5 mmol/l", "5,5", "mmol/l", None, None, T, {"code": "GLU"}),
    # ── values ──
    ("lab_result", "glukóza", "glukóza 6,2 alebo 6,4 mmol/l", "6,2 alebo 6,4", "mmol/l", None,
     None, "several_values", {}),
    ("lab_result", "glukóza", "glukóza ráno 5,1 a večer 6,8 mmol/l", "5,1", "mmol/l", None,
     None, "several_values", {}),
    ("lab_result", "glukóza", "glukóza 6,2 mmol/l", "6,3", "mmol/l", None, None,
     "value_not_in_quote", {}),
    ("lab_result", "glukóza", "glukóza je v poriadku", "5,0", "mmol/l", None, None,
     "value_not_in_quote", {}),
    ("lab_result", "glukóza", "glukóza 6,2 mmol/l", None, "mmol/l", None, None,
     "value_not_in_quote", {}),
    ("lab_result", "glukóza", "glukóza 62", "62", None, None, None, "unit_missing", {}),
    ("lab_result", "glukóza", "glukóza 6,2", "6,2", None, None, None, "unit_missing", {}),
    ("lab_result", "glukóza", "glukóza 6,2 mmol", "6,2", "mmol", None, None, "unit_missing", {}),
    ("lab_result", "glukóza", "glukóza 6,2 mmol/l", "6,2", "mg/dl", None, None,
     "unit_missing", {}),
    ("lab_result", "glukóza", "glukóza 6,2", "6,2", "mmol/l", None, None, "unit_missing", {}),
    ("lab_result", "glukóza", "glukóza 620 mmol/l", "620", "mmol/l", None, None,
     "implausible_value", {}),
    ("lab_result", "glukóza", "glukóza 1200 mg/dl", "1200", "mg/dl", None, None,
     "implausible_value", {}),
    ("vital_sign", "teplota", "teplota 73 °C", "73", "°C", None, None, "implausible_value", {}),
    ("vital_sign", "váha", "váha 720 kg", "720", "kg", None, None, "implausible_value", {}),
    ("lab_result", "hemoglobín", "hemoglobín 12,8 g/l", "12,8", "g/l", None, None,
     "implausible_value", {}),
    ("lab_result", "glukóza", "glukóza 6,2 mmol/l", "6,2 mmol/l", "mg/dl", None, None,
     "unit_missing", {}),
    # ── biomarkers ──
    ("biomarker", "Ki-67", "Ki-67 bolo 20 %", "20 %", None, None, None, T, {"code": "KI67"}),
    ("biomarker", "PD-L1", "PD-L1 pozitívny", "pozitívny", None, None, None,
     T, {"code": "PDL1", "value_text": "pozitívny"}),
    ("biomarker", "PD-L1", "PD-L1 negatívny", "pozitívny", None, None, None,
     "value_not_in_quote", {}),
    ("biomarker", "XYZ9", "XYZ9 pozitívny", "pozitívny", None, None, None,
     "name_unrecognised", {}),
    # ── uncoded kinds ──
    ("medication", "metformín", "beriem metformín 500 mg dvakrát denne", None, None, None, None,
     T, {"code": None}),
    ("medication", "metformín", "beriem aspirín", None, None, None, None,
     "name_unrecognised", {}),
    ("diagnosis", "cukrovka 2. typu", "mám cukrovku 2. typu od roku 2027", None, None, None,
     None, T, {"code": None}),
    ("allergy", "penicilín", "som alergická na penicilín", None, None, None, None, T, {}),
    ("allergy", "penicillin", "I am allergic to penicillin", None, None, None, None, T, {}),
    ("symptom", "bolesť hlavy", "včera ma bolela hlava, bolesť hlavy celý deň", None, None,
     "včera", None, T, {"effective_date": "2027-06-14"}),
    ("visit", "kardiológ", "u kardiológa som bola v máji", None, None, "v máji", None,
     T, {"effective_date": "2027-05", "date_precision": "month"}),
    ("vaccination", "chrípka", "očkovanie proti chrípke v októbri", None, None, "v októbri",
     None, T, {"effective_date": "2026-10"}),
    ("procedure", "kolonoskopia", "kolonoskopiu som mala 3. 3. 2027", None, None, "3. 3. 2027",
     None, T, {"effective_date": "2027-03-03"}),
    ("procedure", "kolonoskopie", "kolonoskopie byla v lednu", None, None, "v lednu", None,
     T, {"effective_date": "2027-01"}),
    ("vaccination", "tetanus", "tetanus booster last year in May", None, None,
     "last year in May", None, T, {"effective_date": "2026-05"}),
    # ── not personal ──
    ("lab_result", "glukóza", "norma je glukóza 5,6 mmol/l", "5,6", "mmol/l", None, None,
     "not_personal", {}),
    ("lab_result", "glucose", "the normal range of glucose is 5.6 mmol/l", "5.6", "mmol/l",
     None, None, "not_personal", {}),
    ("lab_result", "glukóza", "glukóza by mala byť pod 5,6 mmol/l", "5,6", "mmol/l", None,
     None, "not_personal", {}),
    # ── refusals ──
    ("lab_result", "glukóza", "glukóza 5,6 mmol/l, rodné číslo 815412/1234", "5,6", "mmol/l",
     None, None, "birth_number", {}),
    ("lab_result", "glukóza", "glukóza 5,6 mmol/l 8154121234", "5,6", "mmol/l", None, None,
     "birth_number", {}),
    ("diagnosis", "astma", "astma, narodená 12.1.2027", None, None, None, None,
     "birth_date_text", {}),
    ("diagnosis", "astma", "astma, číslo poistenca 1234567890", None, None, None, None,
     "insurance_number", {}),
    ("diagnosis", "astma", "astma, poistenec č. 9988 77 66", None, None, None, None,
     "insurance_number", {}),
    ("diagnosis", "astma", "astma, insurance number 445566778", None, None, None, None,
     "insurance_number", {}),
    ("diagnosis", "astma", "astma, karta 12345678901234567890", None, None, None, None,
     "insurance_number", {}),
    ("biomarker", "rs429358", "rs429358 CT", "CT", None, None, None,
     "raw_genotype_excluded", {}),
    ("diagnosis", "astma", "astma, token Bearer abcdefgh12345678", None, None, None, None,
     "credential_in_text", {}),
    ("diagnosis", "astma", "astma password=hunter22x", None, None, None, None,
     "credential_in_text", {}),
    ("diagnosis", "astma", "astma ofk_live_abcdefgh1234", None, None, None, None,
     "credential_in_text", {}),
    # ── more SK / CZ / EN items ──
    ("lab_result", "glukóza", "glukóza nalačno 4,9 mmol/l", "4,9", "mmol/l", None, None,
     T, {"value_num": 4.9}),
    ("lab_result", "glukóza", "glukóza 4,90 mmol/l", "4,90", "mmol/l", None, None,
     T, {"value_num": 4.9}),
    ("lab_result", "neutrofily", "neutrofily 2,1 10^9/l", "2,1 10^9/l", "10^9/l", None, None,
     T, {"code": "NEUTROPHILS", "value_num": 2.1}),
    ("lab_result", "kreatinín", "kreatinín najviac 80 µmol/l", "najviac 80", "µmol/l", None,
     None, T, {"value_comparator": "<="}),
    ("lab_result", "CRP", "CRP aspoň 20 mg/l", "aspoň 20", "mg/l", None, None,
     T, {"value_comparator": ">="}),
    ("lab_result", "CRP", "CRP >= 20 mg/l", ">= 20", "mg/l", None, None,
     T, {"value_comparator": ">="}),
    ("lab_result", "CRP", "CRP vyšlo 14,5 mg/l a predtým 9 mg/l", "14,5", "mg/l", None, None,
     "several_values", {}),
    ("lab_result", "cholesterol", "cholesterol 5,4 mmol/l 2027-05-02", "5,4", "mmol/l",
     "2027-05-02", None, T, {"effective_date": "2027-05-02"}),
    ("lab_result", "cholesterol", "cholesterol 5,4 mmol/l 2.5.2027", "5,4", "mmol/l",
     "2.5.2027", None, T, {"effective_date": "2027-05-02"}),
    ("lab_result", "cholesterol", "cholesterol 5,4 mmol/l in May 2027", "5,4", "mmol/l",
     "in May 2027", None, T, {"effective_date": "2027-05", "date_precision": "month"}),
    ("lab_result", "glucose", "glucose 6.1 mmol/l on 2 May 2027", "6.1", "mmol/l",
     "2 May 2027", None, T, {"effective_date": "2027-05-02"}),
    ("lab_result", "glukóza", "glukóza 6,1 mmol/l předevčírem", "6,1", "mmol/l", "předevčírem",
     None, T, {"effective_date": "2027-06-13"}),
    ("lab_result", "glukóza", "glukóza 6,1 mmol/l predvčerom", "6,1", "mmol/l", "predvčerom",
     None, T, {"effective_date": "2027-06-13"}),
    ("vital_sign", "teplota", "teplota 37 °C", "37", None, None, None, "unit_missing", {}),
    ("vital_sign", "hmotnost", "hmotnost 70 kg", "70", "kg", None, None, T, {"code": "WEIGHT"}),
    ("biomarker", "PD-L1", "PD-L1 skóre TPS 35", "TPS 35", None, None, None,
     T, {"code": "PDL1", "value_text": "TPS 35"}),
    ("medication", "metformin", "I take metformin twice a day", None, None, None, None, T, {}),
    ("diagnosis", "hypertenzia", "liečim sa na hypertenziu od marca", None, None, "od marca",
     None, T, {"effective_date": "2027-03", "date_precision": "month"}),
]  # fmt: skip


def _run(case: tuple):
    kind, name, span, value, unit, when, when_iso, expect, checks = case
    return tidy_item(
        item(
            kind=kind,
            name_as_said=name,
            said_span=span,
            value_as_said=value,
            unit_as_said=unit,
            when_as_said=when,
            when_iso=when_iso,
        ),
        CTX,
    )


@pytest.mark.parametrize("case", CASES, ids=[f"{i:03d}-{c[2][:40]}" for i, c in enumerate(CASES)])
def test_case(case):
    out = _run(case)
    expect, checks = case[7], case[8]
    if expect == T:
        assert out.outcome == "tidied", (out.reason, out.field)
        assert out.reason is None
    else:
        assert out.reason == expect, (out.outcome, out.reason, out.field)
        assert out.outcome != "tidied"
    for key, want in checks.items():
        got = getattr(out, key)
        if isinstance(want, float):
            assert got == pytest.approx(want), key
        else:
            assert got == want, key


def test_case_count_is_about_one_hundred_fifty():
    assert len(CASES) >= 150


def test_every_needs_info_code_is_exercised():
    seen = {c[7] for c in CASES}
    assert set(NEEDS_INFO_CODES) <= seen
    assert set(REFUSAL_CODES) <= seen


def test_codes_are_registered_reasons():
    for code in (*NEEDS_INFO_CODES, *REFUSAL_CODES, *chat_tidy.INVALID_CODES):
        assert code in mcp_errors.REASONS, code


def test_needs_info_and_refusal_keep_no_text():
    refused = _run(next(c for c in CASES if c[7] == "credential_in_text"))
    assert refused.outcome == "refused" and refused.text == {}
    needs = tidy_item(item(name_as_said="glukóza", said_span="glukóza 62", value_as_said="62"), CTX)
    assert needs.outcome == "needs_info" and needs.needs_info == "unit_missing"
    assert needs.text == {} and needs.kind == "lab_result"


def test_tidied_item_keeps_sanitised_text_for_sealed_storage():
    out = tidy_item(
        item(
            name_as_said="glu\u200bkóza",
            said_span="včera  glukóza\t5,8 mmol/l",
            value_as_said="5,8",
            unit_as_said="mmol/l",
            when_as_said="včera",
            status="current",
        ),
        CTX,
    )
    assert out.outcome == "tidied"
    assert out.text == {
        "name_as_said": "glukóza",
        "said_span": "včera glukóza 5,8 mmol/l",
        "value_as_said": "5,8",
        "unit_as_said": "mmol/l",
        "when_as_said": "včera",
    }
    assert out.status == "current"
    d = out.to_dict()
    assert d["outcome"] == "tidied" and d["code"] == "GLU" and d["date_source"] == "said"


@pytest.mark.parametrize(
    ("raw", "reason", "field"),
    [
        ("not a dict", "invalid_value", None),
        ({"kind": "lab_result", "name_as_said": "x", "said_span": "x"}, "missing_field",
         "external_id"),
        ({"external_id": "a", "kind": "lab_result", "said_span": "x"}, "missing_field",
         "name_as_said"),
        ({"external_id": "a", "kind": "note", "name_as_said": "x", "said_span": "x"},
         "invalid_value", "kind"),
        ({"external_id": "a b", "kind": "symptom", "name_as_said": "x", "said_span": "x"},
         "invalid_value", "external_id"),
        ({"external_id": "a", "kind": "symptom", "name_as_said": "x", "said_span": "x" * 121},
         "too_long", "said_span"),
        ({"external_id": "a", "kind": "symptom", "name_as_said": "x" * 81, "said_span": "x"},
         "too_long", "name_as_said"),
        ({"external_id": "a", "kind": "lab_result", "name_as_said": "glukóza",
          "said_span": "glukóza 6", "value_as_said": 6}, "invalid_value", "value_as_said"),
        ({"external_id": "a", "kind": "symptom", "name_as_said": "x", "said_span": "x",
          "note": "y"}, "unknown_field", "note"),
        ({"external_id": "a", "kind": "symptom", "name_as_said": "x", "said_span": "x",
          "status": "Not Valid!"}, "invalid_value", "status"),
        ({"external_id": "a", "kind": "symptom", "name_as_said": "\u200b", "said_span": "x"},
         "missing_field", "name_as_said"),
    ],
)  # fmt: skip
def test_structure_errors(raw, reason, field):
    out = tidy_item(raw, CTX)
    assert out.outcome == "invalid"
    assert out.reason == reason
    assert out.field == field


def test_symptom_name_limit_is_eighty_but_other_names_longer():
    long_name = "bolesť " * 12
    ok = tidy_item(
        item(kind="diagnosis", name_as_said=long_name.strip(), said_span=long_name.strip()), CTX
    )
    assert ok.outcome == "tidied"


def test_birth_date_unknown_accepts_that_day():
    ctx = context(birth=None)
    out = tidy_item(
        item(
            name_as_said="glukóza",
            said_span="glukóza 5,9 mmol/l 12.1.2027",
            value_as_said="5,9",
            unit_as_said="mmol/l",
            when_as_said="12.1.2027",
        ),
        ctx,
    )
    assert out.outcome == "tidied" and out.effective_date == "2027-01-12"


def test_birth_date_refused_also_as_assistant_resolved():
    out = tidy_item(
        item(
            kind="symptom",
            name_as_said="kašeľ",
            said_span="kašeľ",
            when_iso=BIRTH.isoformat(),
        ),
        CTX,
    )
    assert out.needs_info == "date_ambiguous" and out.field == "when_iso"


def test_context_today_defaults_to_patient_zone(monkeypatch):
    from oncofiles.chat import clock

    monkeypatch.setattr(clock, "today", lambda now=None: "2027-08-01")
    ctx = TidyContext.from_rows(VOCAB_ROWS, birth_date="2027-01-12")
    assert ctx.today == date(2027, 8, 1)
    assert ctx.birth_date == BIRTH


def test_device_metric_codes_are_not_matched():
    assert CTX.vocab.match("HR_REST") is None


def test_verification_labels():
    assert VERIFICATION_LABEL == {
        "en": "said in a conversation, not verified",
        "sk": "povedané v rozhovore, neoverené",
        "cs": "řečeno v rozhovoru, neověřeno",
    }
    assert VERIFICATION_LABEL["cs"] == chat_tidy.VERIFICATION_LABEL_CS


def test_tidy_items_keeps_order():
    items = [
        item(name_as_said="glukóza", said_span="glukóza 5,5 mmol/l", value_as_said="5,5",
             unit_as_said="mmol/l"),
        item(name_as_said="cukor", said_span="cukor 6 a pol", value_as_said="6 a pol"),
    ]  # fmt: skip
    out = tidy_items(items, CTX)
    assert [o.external_id for o in out] == [i["external_id"] for i in items]
    assert [o.outcome for o in out] == ["tidied", "needs_info"]


# ── real vocabulary (migrated schema) ───────────────────────────────────────


async def test_real_vocabulary_from_migrations(db):
    rows = await db.fact_code_vocabulary()
    ctx = TidyContext.from_rows(rows, birth_date=BIRTH, today=TODAY)
    out = tidy_item(
        item(
            name_as_said="glukóza",
            said_span="glukóza 108 mg/dl včera",
            value_as_said="108",
            unit_as_said="mg/dl",
            when_as_said="včera",
        ),
        ctx,
    )
    assert out.outcome == "tidied"
    assert out.code == "GLU" and out.unit_canonical == "mmol/L"
    assert out.value_num == pytest.approx(5.994)
    implausible = tidy_item(
        item(name_as_said="glukóza", said_span="glukóza 99 mmol/l", value_as_said="99",
             unit_as_said="mmol/l"),
        ctx,
    )  # fmt: skip
    assert implausible.needs_info == "implausible_value"


# ── no model, no I/O ────────────────────────────────────────────────────────

FORBIDDEN_IMPORTS = (
    "oncofiles.curated.llm",
    "oncofiles.llm_usage",
    "oncofiles.curated.llm_extract",
    "oncofiles.curated.llm_extract_call",
    "oncofiles.curated.llm_lanes",
    "oncofiles.database",
    "oncofiles.server",
    "oncofiles.enhance",
    "httpx",
    "anthropic",
)


def test_module_imports_no_model_or_db_code():
    tree = ast.parse((ROOT / "src/oncofiles/chat_tidy.py").read_text())
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
            names += [f"{node.module}.{a.name}" for a in node.names]
    for name in names:
        assert not any(name == f or name.startswith(f + ".") for f in FORBIDDEN_IMPORTS), name
        if "llm" in name:  # the rsID shape only: llm_input reaches no model client
            assert name in ("oncofiles.curated.llm_input", "oncofiles.curated.llm_input.has_rsid")


def test_import_closure_loads_no_model_client():
    code = (
        "import sys, oncofiles.chat_tidy\n"
        f"bad = [m for m in {list(FORBIDDEN_IMPORTS)!r} if m in sys.modules]\n"
        "print(bad)\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT
    )
    assert res.stdout.strip() == "[]", res.stdout


def test_zero_llm_usage(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("llm_usage.record called")

    calls: list = []
    monkeypatch.setattr(llm_usage, "record", lambda *a, **k: calls.append(a))
    from oncofiles.curated import llm

    monkeypatch.setattr(llm, "chat", boom)
    for case in CASES:
        _run(case)
    assert calls == []  # no local-model call was recorded


def test_p95_under_300_ms_per_twenty_items():
    batch = [c for c in CASES if c[7] == T][:20]
    assert len(batch) == 20
    timings = []
    for _ in range(40):
        items = [
            item(kind=k, name_as_said=n, said_span=s, value_as_said=v, unit_as_said=u,
                 when_as_said=w, when_iso=wi)
            for (k, n, s, v, u, w, wi, _e, _c) in batch
        ]  # fmt: skip
        start = time.perf_counter()
        tidy_items(items, CTX)
        timings.append(time.perf_counter() - start)
    timings.sort()
    p95 = timings[int(len(timings) * 0.95) - 1]
    assert p95 < 0.3, p95


# ── store contract (chat_store.TidyItem of #1558) ──────────────────────────

STORE_FIELDS = (
    "kind", "code", "value_num", "value_text", "value_comparator", "unit_canonical",
    "effective_date", "date_precision", "date_source", "name_as_said", "said_span",
    "unit_as_said", "dose", "symptom", "external_id", "split_of", "unit_source",
    "composite_key", "composite_components",
)  # fmt: skip
STORE_KINDS = {
    "lab_result", "vital_sign", "biomarker", "diagnosis", "medication", "allergy",
    "symptom", "procedure", "vaccination", "visit",
}  # fmt: skip


def test_store_item_fields_and_kinds_are_pinned():
    assert chat_tidy.STORE_ITEM_FIELDS == STORE_FIELDS
    assert set(chat_tidy.KINDS) == STORE_KINDS
    assert "note" not in chat_tidy.KINDS
    out = tidy_item(
        item(name_as_said="glukóza", said_span="glukóza 108 mg/dl včera",
             value_as_said="108", unit_as_said="mg/dl", when_as_said="včera"),
        CTX,
    )  # fmt: skip
    store = out.to_store_item()
    assert tuple(store) == STORE_FIELDS
    assert store["code"] == "GLU" and store["unit_canonical"] == "mmol/L"
    assert store["unit_as_said"] == "mg/dl" and store["date_source"] == "said"
    assert store["dose"] is None and store["symptom"] is None


def test_store_item_symptom_and_dose():
    sym = tidy_item(item(kind="symptom", name_as_said="kašeľ", said_span="mám kašeľ"), CTX)
    assert sym.to_store_item()["symptom"] == "kašeľ"
    med = tidy_item(
        item(kind="medication", name_as_said="metformín", dose_as_said="500 mg",
             said_span="metformín 500 mg"),
        CTX,
    )  # fmt: skip
    assert med.to_store_item()["dose"] == "500 mg"


def test_store_item_is_none_unless_tidied():
    needs = tidy_item(item(name_as_said="cukor", said_span="cukor 6 a pol"), CTX)
    assert needs.to_store_item() is None
