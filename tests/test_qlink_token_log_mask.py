"""Capability tokens of /q/<token> (#950) never reach a log line: the rate
limiter's 413/429 lines mask them, and the global RedactFilter masks them in
any log record. Synthetic tokens only."""

from __future__ import annotations

import logging

from oncofiles import app_log, ratelimit

TOKEN = "Zq9xSynthetic_TokenValue-0123456789abcdefABCDEF"


def test_log_path_masks_the_quarantine_token_and_query():
    out = ratelimit.log_path(f"/q/{TOKEN}?x=secret")
    assert TOKEN not in out and "secret" not in out
    assert out.startswith("/q/")


def test_log_path_keeps_ordinary_paths():
    assert ratelimit.log_path("/api/documents") == "/api/documents"


def test_redact_filter_masks_q_tokens_in_any_record():
    record = logging.LogRecord("x", logging.INFO, __file__, 1,
                               "GET /q/%s -> 404", (TOKEN,), None)  # fmt: skip
    app_log.RedactFilter().filter(record)
    assert TOKEN not in record.getMessage()


def test_reject_lines_use_the_masking_helper():
    import inspect

    src = inspect.getsource(ratelimit.RateLimitMiddleware)
    assert "safe_for_log(path)" not in src
    assert 'safe_for_log(scope.get("path"))' not in src
    assert src.count("log_path(") >= 3
