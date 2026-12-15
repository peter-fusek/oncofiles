"""Table-driven edge cases for source_refs.drive_url and dashboard_url (#1428).

Synthetic values only (example.test domains, invented names, dates 2027+).
"""

from __future__ import annotations

import pytest

from oncofiles import source_refs

# A valid Drive id (10–200 chars, [A-Za-z0-9_-])
_VALID_DRIVE_ID = "Abc123_-XYZsynthetic"


# ── 1. drive_url table-driven test ───────────────────────────────────────


@pytest.mark.parametrize(
    "gdrive_id,file_id,expected",
    [
        # gdrive:<id> in file_id → Drive link
        (
            None,
            f"gdrive:{_VALID_DRIVE_ID}",
            f"https://drive.google.com/file/d/{_VALID_DRIVE_ID}/view",
        ),
        # bare valid gdrive_id → Drive link (file_id absent)
        (_VALID_DRIVE_ID, None, f"https://drive.google.com/file/d/{_VALID_DRIVE_ID}/view"),
        # bare valid gdrive_id wins over holding: file_id (holding: is rejected first)
        (_VALID_DRIVE_ID, "holding:synthetic-held-copy", None),
        # holding: in file_id → always None, even with a valid gdrive_id
        (None, "holding:abc123def456", None),
        # empty string file_id, no gdrive_id → None
        (None, "", None),
        # both None → None
        (None, None, None),
        # id outside the Drive alphabet: slashes
        ("abc/def?x=1234", None, None),
        # id outside the Drive alphabet: spaces
        ("abc def 12345", None, None),
        # id outside the Drive alphabet: HTML entity
        ("abc<script>12", None, None),
        # id too short (below 10 chars)
        ("short", None, None),
        # gdrive: prefix with an invalid remainder
        (None, "gdrive:abc/def", None),
        # gdrive: prefix with too-short remainder
        (None, "gdrive:short", None),
    ],
)
def test_drive_url_table(gdrive_id, file_id, expected):
    """Drive URL is returned only for a valid Drive-backed row; None otherwise."""
    result = source_refs.drive_url(gdrive_id, file_id)
    assert result == expected


@pytest.mark.parametrize(
    "gdrive_id,file_id",
    [
        (None, f"gdrive:{_VALID_DRIVE_ID}"),
        (_VALID_DRIVE_ID, None),
    ],
)
def test_drive_url_never_leaks_slug_or_token(gdrive_id, file_id):
    """A returned drive_url carries no query string, fragment, or token."""
    url = source_refs.drive_url(gdrive_id, file_id)
    assert url is not None
    # No query parameters or tracking tokens
    assert "?" not in url, "drive_url must not carry query parameters"
    # No fragment (the Drive view URL itself uses /view, no #)
    assert "#" not in url, "drive_url must not carry a fragment"


# ── 2. dashboard_url table-driven test ───────────────────────────────────


@pytest.mark.parametrize(
    "document_id,page,demo,expected",
    [
        # basic: id only, no page
        (42, None, False, "https://oncofiles.com/dashboard#doc=42"),
        # id with page → includes &page=<n>
        (42, 3, False, "https://oncofiles.com/dashboard#doc=42&page=3"),
        # demo mode → /demo instead of /dashboard
        (42, None, True, "https://oncofiles.com/demo#doc=42"),
        # demo mode with page
        (42, 7, True, "https://oncofiles.com/demo#doc=42&page=7"),
        # page of 0 is ignored (no &page= appended)
        (42, 0, False, "https://oncofiles.com/dashboard#doc=42"),
        # negative page is ignored (no &page= appended)
        (42, -5, False, "https://oncofiles.com/dashboard#doc=42"),
        # None document_id → None (regardless of page)
        (None, 1, False, None),
        # string document_id → None (must be int)
        ("42", 1, False, None),
        # boolean document_id → None (bool is not int in our check)
        (True, 1, False, None),
        # negative document_id → None
        (-1, 1, False, None),
    ],
)
def test_dashboard_url_table(document_id, page, demo, expected):
    """Dashboard URL is returned only for a positive-integer document id."""
    result = source_refs.dashboard_url(document_id, page, demo=demo)
    assert result == expected


@pytest.mark.parametrize(
    "document_id,page",
    [
        (9031, None),
        (9031, 47),
    ],
)
def test_dashboard_url_never_leaks_slug_or_token(document_id, page):
    """A returned dashboard_url carries no query parameters (only #doc=…[&page=…])."""
    url = source_refs.dashboard_url(document_id, page)
    assert url is not None
    # No query-string parameters (only the fragment carries data)
    assert "?" not in url, "dashboard_url must not carry query parameters"
    # No tracking tokens or patient data in the URL
    fragment = url.split("#", 1)[1] if "#" in url else ""
    assert "token" not in fragment.lower()
    assert "patient" not in fragment.lower()
