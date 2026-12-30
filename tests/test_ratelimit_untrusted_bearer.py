"""Unverified bearer callers are limited by address (synthetic credentials only).

A bearer the limiter cannot verify without the DB is keyed by the client
address, a token the OAuth provider holds in memory is trusted from its first
request, and one address can never use up the shared anonymous budget.
"""

from __future__ import annotations

import secrets

import httpx
import pytest

from oncofiles import ratelimit
from oncofiles.ratelimit import (
    API,
    AUTH,
    MCP,
    PUBLIC,
    ClassLimits,
    Limit,
    RateLimitConfig,
    RateLimitMiddleware,
    parse_networks,
    principal_for,
)

STATIC = "static-test-bearer-synthetic"
NOISY = "203.0.113.50"
QUIET = "198.51.100.20"
KNOWN_TOKEN = "synthetic-known-access-token"
DOCKER = parse_networks("172.16.0.0/12")
OFF = Limit(per_minute=0, burst=0)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class AuthApp:
    """A stand-in for /mcp: 200 for the tokens in ``valid``, else 401."""

    def __init__(self, valid=()) -> None:
        self.valid = set(valid)
        self.calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        auth = ""
        for k, v in scope.get("headers") or ():
            if k.lower() == b"authorization":
                auth = v.decode()
        status = 200 if auth.removeprefix("Bearer ") in self.valid else 401
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})


def _prod_like_cfg(**overrides) -> RateLimitConfig:
    """The shipped default limits, behind a trusted proxy network."""
    overrides.setdefault("trusted_proxies", DOCKER)
    return RateLimitConfig(static_bearer=STATIC, **overrides)


def _client(app, ip) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(ip, 1234))
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


def _bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


def _scope(ip: str, token: str | None = None, cookie: str | None = None) -> dict:
    headers = []
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    if cookie is not None:
        headers.append((b"cookie", cookie.encode()))
    return {"type": "http", "path": "/mcp", "client": (ip, 1), "headers": headers}


async def _flood(mw, ip: str, count: int, clock: FakeClock, step: float = 0.0) -> list[int]:
    """``count`` requests from one address, each with a fresh random bearer."""
    codes = []
    async with _client(mw, ip) as c:
        for _ in range(count):
            r = await c.post("/mcp", headers=_bearer(secrets.token_urlsafe(24)), content=b"{}")
            codes.append(r.status_code)
            clock.t += step
    return codes


@pytest.mark.parametrize("step", [0.0, 0.5])
async def test_rotating_bearers_from_one_address_leave_room_for_others(step):
    """Many distinct random bearers from one address (in a burst, or at a
    steady two per second), then a valid token the limiter has not seen yet
    from another address: it is served."""
    clock = FakeClock()
    app = AuthApp(valid={"onco_synthetic_patient_token"})
    mw = RateLimitMiddleware(app, config=_prod_like_cfg(), clock=clock)
    codes = await _flood(mw, NOISY, 300, clock, step)
    assert 429 in codes  # the noisy address is held
    async with _client(mw, QUIET) as c:
        r = await c.post("/mcp", headers=_bearer("onco_synthetic_patient_token"), content=b"{}")
    assert r.status_code == 200


async def test_rotating_bearers_share_one_address_bucket():
    clock = FakeClock()
    app = AuthApp()
    limits = {MCP: ClassLimits(Limit(60, 3), Limit(6000, 1000), Limit(6000, 1000), 1000)}
    cfg = RateLimitConfig(
        classes={**ratelimit.DEFAULTS, **limits}, static_bearer=STATIC, trusted_proxies=DOCKER
    )
    mw = RateLimitMiddleware(app, config=cfg, clock=clock)
    codes = await _flood(mw, NOISY, 6, clock)
    assert codes == [401, 401, 401, 429, 429, 429]
    assert app.calls == 3
    # no bucket was minted per token
    assert [k for k in mw._principal if k[0] == MCP] == [(MCP, "ip:" + NOISY)]
    # a caller without any credential from that address shares the bucket
    async with _client(mw, NOISY) as c:
        assert (await c.post("/mcp", content=b"{}")).status_code == 429


async def test_refused_by_own_address_bucket_does_not_spend_the_shared_one():
    clock = FakeClock()
    mw = RateLimitMiddleware(AuthApp(), config=_prod_like_cfg(), clock=clock)
    await _flood(mw, NOISY, 500, clock)
    shared = mw._global[(MCP, False)]
    address = mw._untrusted_limit(MCP)
    assert address.burst < ratelimit.DEFAULTS[MCP].anon_global.burst
    assert shared.capacity - shared.tokens == pytest.approx(address.burst)


def test_untrusted_address_limit_is_a_share_of_the_anonymous_budget():
    mw = RateLimitMiddleware(AuthApp(), config=_prod_like_cfg(), clock=FakeClock())
    for name, limits in ratelimit.DEFAULTS.items():
        got = mw._untrusted_limit(name)
        assert got.per_minute <= limits.principal.per_minute
        assert got.burst <= limits.principal.burst
        if limits.anon_global.per_minute:
            assert got.per_minute <= limits.anon_global.per_minute * mw.config.anon_address_share
    # classes whose per-address limit already sits below the share are unchanged
    for name in (AUTH, PUBLIC, ratelimit.QLINK, ratelimit.SLINK, ratelimit.INGEST):
        assert mw._untrusted_limit(name) == ratelimit.DEFAULTS[name].principal
    # trusted callers keep the class's own per-principal limit
    now = 0.0
    bucket = mw._principal_bucket(MCP, "static", now, trusted=True)
    assert bucket.capacity == ratelimit.DEFAULTS[MCP].principal.burst


def test_no_trusted_proxy_means_no_per_address_share():
    """Without a trusted proxy every client may share one address, so the
    share would be a hidden second global bucket."""
    mw = RateLimitMiddleware(
        AuthApp(), config=RateLimitConfig(static_bearer=STATIC), clock=FakeClock()
    )
    assert mw._untrusted_limit(MCP) == ratelimit.DEFAULTS[MCP].principal
    assert mw._untrusted_limit(API) == ratelimit.DEFAULTS[API].principal


async def test_token_known_to_the_provider_is_trusted_from_its_first_request():
    """A token restored into the provider's memory at startup needs no earlier
    2xx: it draws on the trusted budget even while the anonymous one is empty."""
    clock = FakeClock()
    seen: list[str] = []

    def verifier(token: str) -> bool:
        seen.append(token)
        return token == KNOWN_TOKEN

    limits = {MCP: ClassLimits(Limit(60, 5), Limit(6000, 1000), OFF, 1000)}
    limits[MCP] = ClassLimits(Limit(60, 5), Limit(6000, 1000), Limit(1, 1), 1000)
    cfg = RateLimitConfig(
        classes={**ratelimit.DEFAULTS, **limits}, static_bearer=STATIC, trusted_proxies=DOCKER
    )
    app = AuthApp(valid={KNOWN_TOKEN})
    mw = RateLimitMiddleware(app, config=cfg, clock=clock, token_verifier=verifier)
    async with _client(mw, NOISY) as c:
        assert (await c.post("/mcp", content=b"{}")).status_code == 401
        assert (await c.post("/mcp", content=b"{}")).status_code == 429  # anonymous: empty
        r = await c.post("/mcp", headers=_bearer(KNOWN_TOKEN), content=b"{}")
    assert r.status_code == 200
    assert KNOWN_TOKEN in seen
    p = principal_for(_scope(NOISY, KNOWN_TOKEN), MCP, cfg, token_verifier=verifier)
    assert p.trusted and p.key.startswith("oauth:") and KNOWN_TOKEN not in p.key


def test_token_verifier_is_never_asked_for_static_session_or_oversized_tokens():
    asked: list[str] = []

    def verifier(token: str) -> bool:
        asked.append(token)
        return True

    cfg = _prod_like_cfg()
    assert principal_for(_scope(NOISY, STATIC), MCP, cfg, token_verifier=verifier).key == "static"
    principal_for(_scope(NOISY, "session:a|1|t|" + "a" * 32), MCP, cfg, token_verifier=verifier)
    big = principal_for(
        _scope(NOISY, "x" * (ratelimit.MAX_BEARER_TOKEN_LEN + 1)), MCP, cfg, token_verifier=verifier
    )
    assert asked == [] and not big.trusted


def test_a_failing_token_verifier_is_untrusted_and_silent(caplog):
    def verifier(token: str) -> bool:
        raise RuntimeError("synthetic-secret-in-message")

    with caplog.at_level("DEBUG"):
        p = principal_for(
            _scope(NOISY, "some-token"), MCP, _prod_like_cfg(), token_verifier=verifier
        )
    assert not p.trusted and p.learnable
    assert "synthetic-secret" not in caplog.text and "some-token" not in caplog.text


async def test_learned_token_moves_to_its_own_trusted_bucket_and_is_forgotten_on_401():
    clock = FakeClock()
    token = "onco_synthetic_patient_token"
    app = AuthApp(valid={token})
    mw = RateLimitMiddleware(app, config=_prod_like_cfg(), clock=clock)
    async with _client(mw, QUIET) as c:
        assert (await c.post("/mcp", headers=_bearer(token), content=b"{}")).status_code == 200
        assert (MCP, "ip:" + QUIET) in mw._principal  # first request: by address
        assert (await c.post("/mcp", headers=_bearer(token), content=b"{}")).status_code == 200
        learned = [k for k in mw._principal if k[1].startswith("patient:")]
        assert len(learned) == 1
        app.valid.clear()  # the token was revoked
        assert (await c.post("/mcp", headers=_bearer(token), content=b"{}")).status_code == 401
    assert not mw._known_good


async def test_unverified_sessions_share_the_address_bucket():
    """A forged session cookie mints no bucket of its own either."""
    clock = FakeClock()
    limits = {API: ClassLimits(Limit(60, 2), Limit(6000, 1000), Limit(6000, 1000), 1000)}
    cfg = RateLimitConfig(
        classes={**ratelimit.DEFAULTS, **limits}, static_bearer=STATIC, trusted_proxies=DOCKER
    )
    mw = RateLimitMiddleware(AuthApp(), config=cfg, clock=clock, session_verifier=lambda t: None)
    codes = []
    async with _client(mw, NOISY) as c:
        for i in range(4):
            forged = f"victim@example.test|9999999999|tid{i}|{'f' * 32}"
            r = await c.get("/api/documents", headers=_bearer("session:" + forged))
            codes.append(r.status_code)
    assert codes == [401, 401, 429, 429]


async def test_ip_only_config_ignores_every_credential():
    clock = FakeClock()
    limits = {MCP: ClassLimits(Limit(60, 2), Limit(6000, 1000), Limit(6000, 1000), 1000)}
    cfg = RateLimitConfig(classes={**ratelimit.DEFAULTS, **limits}, ip_only=True)
    app = AuthApp(valid={"anything"})
    mw = RateLimitMiddleware(app, config=cfg, clock=clock, token_verifier=lambda t: True)
    async with _client(mw, NOISY) as c:
        codes = [
            (
                await c.post("/mcp", headers=_bearer(secrets.token_urlsafe(8)), content=b"{}")
            ).status_code
            for _ in range(4)
        ]
        cookie = await c.post(
            "/mcp", headers={"cookie": "__Host-oncofiles_session=x"}, content=b"{}"
        )
    assert codes[2:] == [429, 429] and cookie.status_code == 429
    assert not mw._known_good
    assert list(mw._principal) == [(MCP, "ip:" + NOISY)]
