"""The waitlist is not a membership oracle (#879).

Nobody may learn from a public route whether an address is on the waitlist,
and no e-mail address may travel in a URL the landing builds. Since onboarding
opened (#1110) there is no public waitlist route at all: the former
``POST /api/newsletter/subscribe`` was removed with its e-mails.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "oncofiles"
from tests import site_source  # noqa: E402  (landing-v2: the shipped site)

LANDING = site_source.landing()
# Every browser-side source the app serves (landing, dashboard, demo, atlas).
CLIENT_FILES = sorted(
    p for p in SRC.rglob("*") if p.suffix in {".html", ".js"} and "__pycache__" not in p.parts
)


# ── routes ───────────────────────────────────────────────────────────────


def test_no_public_waitlist_route():
    from oncofiles import server

    waitlist = {
        (r.path, frozenset(r.methods or ()))
        for r in server.mcp._additional_http_routes
        if "newsletter" in getattr(r, "path", "") or "waitlist" in getattr(r, "path", "")
    }
    assert waitlist == set()
    assert not hasattr(server, "api_newsletter_subscribe")
    assert not hasattr(server, "_newsletter_rate")


def test_check_route_is_gone():
    from oncofiles import server

    paths = {getattr(r, "path", "") for r in server.mcp._additional_http_routes}
    assert "/api/newsletter/check" not in paths
    assert not hasattr(server, "api_newsletter_check")
    assert not hasattr(server, "_newsletter_check_rate")


# (file, exact statement) -> why it is no oracle. Admin-only reads, reviewed one by one.
REVIEWED_READS = {
    ("account_erasure.py", "SELECT email FROM newsletter_subscribers"): (
        "erasure on request (#1618, maintainer decision 2026-12-30): finds the erased "
        "person's own address; only the operator tool erase_patient reaches it, and it "
        "answers a count, never an address"
    ),
}


def test_no_code_reads_the_subscriber_list():
    """No module SELECTs from newsletter_subscribers (only the INSERT exists)
    but the reviewed ones.

    A read path is how a membership oracle comes back; one that is genuinely
    needed must be admin-only and land here as a reviewed exception.
    """
    found = set()
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"SELECT[^;\"']*?FROM\s+newsletter_subscribers", text, re.I | re.S):
            found.add((str(path.relative_to(SRC)), m.group(0)))
    assert found == set(REVIEWED_READS)


def test_the_reviewed_read_is_reached_only_by_the_erasure():
    users = {
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if "forget_accounts" in p.read_text(encoding="utf-8")
    }
    assert users == {"account_erasure.py", "patient_erasure.py"}
    callers = {
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if "patient_erasure.erase_patient(" in p.read_text(encoding="utf-8")
    }
    assert callers == {"tools/patient.py"}
    from oncofiles.tool_surface import OPERATOR_TOOLS

    assert "erase_patient" in OPERATOR_TOOLS


# ── landing / client JS ──────────────────────────────────────────────────


def test_landing_has_no_membership_precheck():
    assert "newsletter/check" not in LANDING
    assert "already on the list" not in LANDING.lower()
    assert "Už ste na zozname" not in LANDING


@pytest.mark.parametrize("path", CLIENT_FILES, ids=lambda p: str(p.relative_to(SRC)))
def test_no_client_code_calls_newsletter_check(path):
    assert "newsletter/check" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "path",
    [p for p in CLIENT_FILES if p.name in {"landing.html", "dashboard.js", "dashboard.html"}],
    ids=lambda p: p.name,
)
def test_no_email_in_any_url_built_by_client_js(path):
    """No `?email=` / `&email=` query and no fetch URL concatenated with an email."""
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"[?&]e-?mail=", text, re.I), "e-mail address in a query string"
    for m in re.finditer(r"fetch\(\s*([^,)]*)", text):
        url_expr = m.group(1)
        assert "email" not in url_expr.lower(), f"fetch URL built from an e-mail: {url_expr!r}"


def test_landing_sends_no_email_address_anywhere():
    """The waitlist form is gone (2026-11-21): the landing's only fetch is the
    public config GET, which carries nothing about the visitor."""
    fetches = re.findall(r"fetch\(\s*'([^']*)'", LANDING)
    assert fetches == ["/api/public-config"]
    assert "newsletter" not in LANDING
