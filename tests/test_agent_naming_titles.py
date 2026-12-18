"""Doctor-title stripping and subject tokens in curated naming (#1125; rules of #900, #919).

Invented names and values only.
"""

from __future__ import annotations

import pytest

from oncofiles.curated import naming

# ── 1. titles before and after the name, dot- and case-insensitive ──


def test_title_before_name_is_dropped():
    assert naming.doctor_surname("MUDr. Jana Nováková") == "Nováková"
    assert naming.surname_token("MUDr. Jana Nováková") == "Novakova"


def test_titles_before_and_after_name_are_dropped():
    assert naming.doctor_surname("doc. MUDr. Peter Malý, PhD.") == "Malý"
    assert naming.surname_token("doc. MUDr. Peter Malý, PhD.") == "Maly"


def test_titles_after_name_without_comma_are_dropped():
    assert naming.doctor_surname("prof. Ing. Eva Horná CSc.") == "Horná"
    assert naming.surname_token("prof. Ing. Eva Horná CSc.") == "Horna"


def test_titles_are_case_and_dot_insensitive():
    assert naming.doctor_surname("mudr jana nováková") == "nováková"
    assert naming.doctor_surname("MUDR. Jana Nováková") == "Nováková"
    assert naming.doctor_surname("Mudr Jana Nováková") == "Nováková"


# ── 2. glued titles in mixed case ──


def test_glued_titles_with_dots():
    assert naming.doctor_surname("MUDr.Mgr.Jana Nováková") == "Nováková"


def test_glued_titles_without_dots():
    assert naming.doctor_surname("MUDrMgrJana") == "Jana"


def test_glued_suffix_title():
    assert naming.doctor_surname("NovakPhD") == "Novak"


# ── 3. an all-caps surname is never cut ──


def test_all_caps_surname_is_never_cut():
    assert naming.doctor_surname("MUDRAK") == "MUDRAK"
    assert naming.doctor_surname("MUDr. MUDRAK") == "MUDRAK"
    assert naming.surname_token("MUDRAK") == "Mudrak"


# ── 4. "Surname, Given" form and hyphenated surnames ──


def test_surname_given_form():
    assert naming.doctor_surname("Horná, Eva") == "Horná"


def test_hyphenated_surname_stays_one_word():
    assert naming.doctor_surname("MUDr. Jana Malá-Horná") == "Malá-Horná"


def test_hyphenated_surname_in_surname_given_form():
    assert naming.doctor_surname("Malá-Horná, Jana (MUDr.)") == "Malá-Horná"


# ── 5. has_title ──


@pytest.mark.parametrize("token", ["MUDr", "Mgr", "prof.", "MUDrNovak", "NovakPhD"])
def test_has_title_true_for_token_holding_a_title(token):
    assert naming.has_title(token) is True


@pytest.mark.parametrize("token", ["Novak", "Horna", "MUDRAK", "DRAHOS", "", None])
def test_has_title_false_for_plain_surname(token):
    assert naming.has_title(token) is False


# ── 6. subject_token ──


def test_subject_id_like_run_is_dropped():
    assert naming.subject_token("Kontrola 1234567") == "Kontrola"
    assert naming.subject_token("CT hrudnika 20310412 kontrola") == "CTHrudnikaKontrola"


def test_subject_short_digit_run_inside_is_kept():
    assert naming.subject_token("Biopsia 12345") == "Biopsia12345"


def test_subject_leading_digit_run_is_dropped():
    assert naming.subject_token("2. cyklus") == "Cyklus"
    assert naming.subject_token("3 kontrola po 73") == "KontrolaPo73"


@pytest.mark.parametrize("value", ["12", "2031", "1234567", "", None])
def test_subject_never_all_digits(value):
    assert naming.subject_token(value) is None


def test_subject_is_capped():
    token = naming.subject_token("a" * 100)
    assert token is not None
    assert len(token) == naming.SUBJECT_MAX
