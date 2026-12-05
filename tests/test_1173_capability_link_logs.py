"""#1173 slice B: capability-link tokens never reach a log line.

``/s/<token>`` (public read-only link) and ``/q/<token>`` (#950 quarantine
e-mail button) carry the credential in the path. The rate limiter's 413 / 429
lines go through ``ratelimit.log_path`` (the access-log masking), and the
global ``app_log.RedactFilter`` masks both patterns in ANY log line.
Synthetic tokens only.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from oncofiles import app_log, ratelimit
from oncofiles.ratelimit import (
    QLINK,
    SLINK,
    ClassLimits,
    Limit,
    RateLimitConfig,
    RateLimitMiddleware,
)

S_TOKEN = "Sx" + "AbCdEfGh" * 5 + "z"  # 43 characters, the urlsafe shape
Q_TOKEN = "Qy" + "eFgHiJkL" * 5 + "w"
PATHS = [f"/s/{S_TOKEN}", f"/q/{Q_TOKEN}"]
TOKENS = {f"/s/{S_TOKEN}": S_TOKEN, f"/q/{Q_TOKEN}": Q_TOKEN}


class _Clock:
    t = 1000.0

    def __call__(self) -> float:
        return self.t


async def _ok_app(scope, receive, send):
    while True:
        msg = await receive()
        if not msg.get("more_body"):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _mw(*, burst: int, body: int) -> RateLimitMiddleware:
    lim = Limit(60, burst)
    big = Limit(6000, 1000)
    classes = {c: ClassLimits(big, big, big, 1 << 20) for c in ratelimit.CLASSES}
    classes[QLINK] = ClassLimits(lim, big, big, body)
    classes[SLINK] = ClassLimits(lim, big, big, body)
    cfg = RateLimitConfig(classes=classes, static_bearer="x")
    return RateLimitMiddleware(_ok_app, config=cfg, clock=_Clock())


def _client(app) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 1234))
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


def _assert_clean(caplog, token: str) -> None:
    lines = [r.getMessage() for r in caplog.records]
    assert lines, "the limiter should have logged the refusal"
    assert not any(token in line for line in lines), lines


@pytest.mark.parametrize("path", PATHS)
async def test_429_keeps_the_token_out_of_the_log(path, caplog):
    caplog.set_level(logging.DEBUG, logger="oncofiles.ratelimit")
    assert ratelimit.classify(path) in (QLINK, SLINK)
    async with _client(_mw(burst=1, body=4096)) as c:
        assert (await c.get(path)).status_code == 200
        refused = await c.get(path)
        # a refusal of these classes is the neutral page, 200 + Retry-After
        assert refused.status_code == 200 and refused.headers["retry-after"]
    _assert_clean(caplog, TOKENS[path])
    assert any("[redacted]" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("path", PATHS)
async def test_413_by_content_length_keeps_the_token_out_of_the_log(path, caplog):
    caplog.set_level(logging.DEBUG, logger="oncofiles.ratelimit")
    async with _client(_mw(burst=100, body=10)) as c:
        assert (await c.post(path, content=b"x" * 50)).status_code == 200
    _assert_clean(caplog, TOKENS[path])


async def _chunks():
    for _ in range(4):
        yield b"x" * 20


@pytest.mark.parametrize("path", PATHS)
async def test_streamed_413_keeps_the_token_out_of_the_log(path, caplog):
    caplog.set_level(logging.DEBUG, logger="oncofiles.ratelimit")
    async with _client(_mw(burst=100, body=10)) as c:
        assert (await c.post(path, content=_chunks())).status_code == 200
    _assert_clean(caplog, TOKENS[path])


@pytest.mark.parametrize(
    "line",
    [
        f"GET /s/{S_TOKEN} failed",
        f"opening https://oncofiles.com/s/{S_TOKEN}?x=1 now",
        f'path="/q/{Q_TOKEN}"',
        f"/q/{Q_TOKEN}",
    ],
)
def test_redact_filter_masks_both_link_patterns_in_any_line(line):
    record = logging.LogRecord("any.logger", logging.INFO, "", 0, "%s", (line,), None)
    app_log.RedactFilter().filter(record)
    msg = record.getMessage()
    assert S_TOKEN not in msg and Q_TOKEN not in msg
    assert "/[redacted]" in msg or "s/[redacted]" in msg or "q/[redacted]" in msg


def test_redact_filter_leaves_ordinary_paths():
    for text in ("/sk/privacy", "/static/assets/app.js", "/api/documents", "/s/short"):
        assert app_log.redact(text) == text


def test_log_path_masks_before_truncating():
    long = f"/s/{S_TOKEN}" + "/x" * 200
    out = ratelimit.log_path(long)
    assert S_TOKEN not in out and S_TOKEN[:20] not in out
