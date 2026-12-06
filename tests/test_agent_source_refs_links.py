"""Pure link and label helpers of source_refs (#1127; rules of #1051).

Invented ids, names and titles only.
"""

from __future__ import annotations

import pytest

from oncofiles import source_refs

DRIVE_ID = "Abc123_-XYZsynthetic"

# ── 1. dashboard_url ──


def test_dashboard_url_without_page():
    assert source_refs.dashboard_url(42) == "https://oncofiles.com/dashboard#doc=42"


def test_dashboard_url_with_page():
    assert source_refs.dashboard_url(42, 3) == "https://oncofiles.com/dashboard#doc=42&page=3"


def test_dashboard_url_ignores_a_non_positive_page():
    assert source_refs.dashboard_url(42, 0) == "https://oncofiles.com/dashboard#doc=42"


@pytest.mark.parametrize("bad", [None, 0, -1, "42", "some-slug", True])
def test_dashboard_url_needs_a_positive_integer_id(bad):
    assert source_refs.dashboard_url(bad) is None


def test_dashboard_url_carries_ids_only():
    url = source_refs.dashboard_url(9031, 47)
    assert url.split("#", 1)[1] == "doc=9031&page=47"
    assert "?" not in url


# ── 2. drive_url ──


def test_drive_url_from_gdrive_file_id():
    assert source_refs.drive_url(None, f"gdrive:{DRIVE_ID}") == (
        f"https://drive.google.com/file/d/{DRIVE_ID}/view"
    )


def test_drive_url_from_plain_drive_id():
    assert source_refs.drive_url(DRIVE_ID) == f"https://drive.google.com/file/d/{DRIVE_ID}/view"


def test_holding_row_never_gets_a_drive_url():
    assert source_refs.drive_url(None, "holding:synthetic-held-copy-abcdef") is None
    assert source_refs.drive_url(DRIVE_ID, "holding:synthetic-held-copy-abcdef") is None


@pytest.mark.parametrize("bad", ["abc/def?x=1234", "abc def 12345", "abc<script>12", "short"])
def test_drive_url_refuses_ids_outside_the_alphabet(bad):
    assert source_refs.drive_url(bad) is None
    assert source_refs.drive_url(None, f"gdrive:{bad}") is None


# ── 3. safe_title ──


def test_safe_title_refuses_a_patient_token():
    tokens = source_refs.name_tokens("Zuzana Testovská")
    assert source_refs.safe_title("Kontrola Testovská", tokens) is None
    assert source_refs.safe_title("Kontrola onkológia", tokens) == "Kontrola onkológia"


def test_safe_title_refuses_a_file_name():
    assert source_refs.safe_title("nalez_2031.pdf") is None


def test_safe_title_keeps_a_title_of_the_maximum_length():
    title = "x" * source_refs.TITLE_MAX
    assert source_refs.safe_title(title) == title


def test_safe_title_collapses_whitespace_and_refuses_non_text():
    assert source_refs.safe_title("  Kontrola   2031 ") == "Kontrola 2031"
    assert source_refs.safe_title(None) is None
    assert source_refs.safe_title("   ") is None


# ── 4. doc_label ──


def test_doc_label_category_wins():
    sk, en = source_refs.doc_label({"category": "labs", "title": "Krvny obraz"})
    assert (sk, en) == ("Laboratórne výsledky", "Lab results")


def test_doc_label_falls_back_to_safe_title():
    assert source_refs.doc_label({"category": "", "title": "Krvny obraz"}) == (
        "Krvny obraz",
        "Krvny obraz",
    )


def test_doc_label_never_uses_an_unsafe_title():
    tokens = source_refs.name_tokens("Zuzana Testovská")
    assert source_refs.doc_label({"title": "Kontrola Testovská"}, tokens) == (
        "Dokument",
        "Document",
    )
    assert source_refs.doc_label({"category": "unknown", "title": "scan.pdf"}) == (
        "Dokument",
        "Document",
    )


def test_doc_label_without_row():
    assert source_refs.doc_label(None) == ("Dokument", "Document")
