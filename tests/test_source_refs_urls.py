"""Table-driven tests for source_refs.drive_url and source_refs.dashboard_url (#1428).

Synthetic values only: example.test domains, invented names, dates 2031+.
No network.  One new file under tests/.
"""

from __future__ import annotations

import re

import pytest

from oncofiles import source_refs

# ── helpers ──

_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,200}$")
_DASHBOARD_RE = re.compile(
    r"^https://oncofiles\.com/dashboard#doc=\d+(?:&page=\d+)?$",
)
_DEMO_DASHBOARD_RE = re.compile(
    r"^https://oncofiles\.com/demo#doc=\d+(?:&page=\d+)?$",
)
_GDRIVE_RE = re.compile(
    r"^https://drive\.google\.com/file/d/[A-Za-z0-9_-]{10,200}/view$",
)


def _assert_no_query(url: str | None) -> None:
    """Assert the URL carries no query-string parameters."""
    if url is None:
        return
    assert "?" not in url, f"query parameter found in {url!r}"


def _assert_no_slug(url: str | None) -> None:
    """Assert the URL carries no path slug (a name token in a path segment)."""
    if url is None:
        return
    # dashboard URL fragment must be `doc=<int>` only; no `/slug` segments.
    if "dashboard" in url or "demo" in url:
        fragment = url.split("#", 1)[1] if "#" in url else ""
        assert re.fullmatch(r"doc=\d+(?:&page=\d+)?", fragment), f"slug/token/query in {url!r}"


def _assert_no_token_or_query(url: str | None) -> None:
    """Assert no token, slug or query parameter appears in the URL."""
    _assert_no_query(url)
    _assert_no_slug(url)


# ── 1. drive_url: table-driven edge cases ──

_DRIVE_ID = "Abc123_-XYZsynthetic"  # valid synthetic Drive id (≥ 10 chars)

_DRIVE_URL_CASES = [
    # (gdrive_id, file_id, expected_url_pattern, description)
    (_DRIVE_ID, None, _GDRIVE_RE, "plain Drive id"),
    (None, f"gdrive:{_DRIVE_ID}", _GDRIVE_RE, "gdrive: prefix"),
    (None, f"holding:{_DRIVE_ID}", None, "holding: prefix → None"),
    (None, "holding:some-id", None, "bare holding: → None"),
    (None, "", None, "empty file_id → None"),
    (None, None, None, "both None → None"),
    ("", None, None, "empty gdrive_id → None"),
    (None, "gdrive:", None, "gdrive: with no id → None"),
    (None, f"gdrive:{'short'}", None, "id too short (< 10 chars) → None"),
    (None, f"gdrive:{'abc/def?x=1'}", None, "id with slash/query → None"),
    (None, f"gdrive:{'abc def 12345'}", None, "id with space → None"),
    (None, f"gdrive:{'abc<script>12'}", None, "id with < > → None"),
    ("short", None, None, "plain id too short → None"),
    ("abc/def?x=1", None, None, "plain id with slash/query → None"),
    ("abc def 12345", None, None, "plain id with space → None"),
]


@pytest.mark.parametrize(
    ("gdrive_id", "file_id", "expected_pattern", "description"),
    _DRIVE_URL_CASES,
)
def test_drive_url_table(
    gdrive_id: str | None, file_id: str | None, expected_pattern, description: str
) -> None:
    """Table-driven drive_url edge cases."""
    result = source_refs.drive_url(gdrive_id, file_id)
    if expected_pattern is None:
        assert result is None, f"{description}: expected None, got {result!r}"
    else:
        assert result is not None, f"{description}: expected URL, got None"
        assert expected_pattern.match(result), (
            f"{description}: {result!r} did not match {expected_pattern.pattern}"
        )
        _assert_no_token_or_query(result)


# ── 2. dashboard_url: table-driven edge cases ──

_DASHBOARD_URL_CASES = [
    # (document_id, page, demo, expected_pattern, description)
    (42, None, False, _DASHBOARD_RE, "id only, no page"),
    (42, 3, False, _DASHBOARD_RE, "id with page"),
    (42, 0, False, _DASHBOARD_RE, "page=0 → no page param"),
    (42, -1, False, _DASHBOARD_RE, "page=-1 → no page param"),
    (42, None, True, _DEMO_DASHBOARD_RE, "demo mode"),
    (42, 3, True, _DEMO_DASHBOARD_RE, "demo mode with page"),
    (None, None, False, None, "id=None → None"),
    (0, None, False, None, "id=0 → None"),
    (-1, None, False, None, "id=-1 → None"),
    ("42", None, False, None, "id=string '42' → None"),
    ("some-slug", None, False, None, "id=slug string → None"),
    (True, None, False, None, "id=True (bool) → None"),
]


@pytest.mark.parametrize(
    ("document_id", "page", "demo", "expected_pattern", "description"),
    _DASHBOARD_URL_CASES,
)
def test_dashboard_url_table(
    document_id, page: int | None, demo: bool, expected_pattern, description: str
) -> None:
    """Table-driven dashboard_url edge cases."""
    result = source_refs.dashboard_url(document_id, page, demo=demo)
    if expected_pattern is None:
        assert result is None, f"{description}: expected None, got {result!r}"
    else:
        assert result is not None, f"{description}: expected URL, got None"
        assert expected_pattern.match(result), (
            f"{description}: {result!r} did not match {expected_pattern.pattern}"
        )
        _assert_no_token_or_query(result)
