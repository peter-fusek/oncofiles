"""#1618: the ``__Host-`` session cookie, and no inline script on a public page
without its hash."""

from __future__ import annotations

from datetime import timedelta
from urllib.parse import quote

import pytest

from oncofiles import csp_hashes, ratelimit, server, session_cookie
from tests.test_1027_pentest_low import _get, production_http_app

ACCOUNT = "carer-1618@example.test"


@pytest.fixture
def token(monkeypatch) -> str:
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1618")
    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", "synthetic-bearer-1618")
    return server._make_session_token(ACCOUNT)


def _clock(monkeypatch, **offset) -> None:
    moment = session_cookie.LEGACY_UNTIL + timedelta(**offset)
    monkeypatch.setattr(session_cookie, "_now", lambda: moment)


def _account(cookie: str) -> str | None:
    scope = {"type": "http", "path": "/", "headers": [(b"cookie", cookie.encode())]}
    found = server._session_from_scope(scope)
    return found and found[0]


def test_an_older_session_keeps_working_until_the_transition_ends(monkeypatch, token):
    old = f"{session_cookie.LEGACY_NAME}={quote(token, safe='')}"
    _clock(monkeypatch, days=-1)
    assert _account(old) == ACCOUNT
    _clock(monkeypatch, days=0)
    assert _account(old) is None


def test_the_new_name_works_after_the_transition(monkeypatch, token):
    assert session_cookie.NAME.startswith("__Host-")
    _clock(monkeypatch, days=1)
    assert _account(f"theme=dark; {session_cookie.NAME}={quote(token, safe='')}") == ACCOUNT


@pytest.mark.parametrize("own", ["", "not-a-session"])
def test_a_planted_old_cookie_never_replaces_the_new_one(monkeypatch, token, own):
    _clock(monkeypatch, days=-1)
    planted = f"{session_cookie.LEGACY_NAME}={quote(token, safe='')}"
    assert _account(f"{planted}; {session_cookie.NAME}={own}") is None


def test_the_rate_limiter_reads_the_same_cookie(token):
    seen = []
    cookie = f"{session_cookie.NAME}={quote(token, safe='')}"
    ratelimit.principal_for(
        {"type": "http", "path": "/", "headers": [(b"cookie", cookie.encode())]},
        ratelimit.classify("/api/documents"),
        ratelimit.RateLimitConfig(),
        lambda value: seen.append(value),
    )
    assert seen == [token]


@pytest.mark.parametrize("path", ["/demo/assistant", "/start", "/faq", "/privacy"])
async def test_every_inline_script_of_a_public_page_has_its_hash(monkeypatch, path):
    response = await _get(production_http_app(monkeypatch), "oncofiles.com", path)
    policy = response.headers["content-security-policy"]
    script_src = next(d for d in policy.split(";") if d.strip().startswith("script-src "))
    assert "'unsafe-inline'" not in script_src
    for source in csp_hashes.inline_script_hashes(response.text):
        assert source in script_src
