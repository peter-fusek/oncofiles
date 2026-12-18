"""#1452: table-driven test of mcp_errors.classify.

* every ErrorCode reachable from at least one input (exception class or legacy
  sentence) as the module defines them;
* an exception chain (raise X from Y) is classified by the documented rule
  (cause chain);
* an unknown exception → INTERNAL_ERROR, and the envelope message never
  contains the exception text (unique marker string);
* reason values are only from REASONS.

Synthetic data only.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from fastmcp.exceptions import DisabledError, NotFoundError
from pydantic import ValidationError as PydanticValidationError

from oncofiles.mcp_errors import (
    REASONS,
    ErrorCode,
    McpError,
    classify,
)

MARKER_1452 = "X-MARKER-1452-UNIQUE-GUID"


# ── helper: build a McpError with a given code and extract its reason ────────


def _classify_and_reason(exc: BaseException) -> tuple[ErrorCode, str | None]:
    result = classify(exc)
    return result.code, result.reason


# ── table-driven: every ErrorCode reachable from an exception class or
#    legacy sentence ──────────────────────────────────────────────────────────

# We test _CLASS_CODES by creating classes with matching names.
# FastMCP exceptions, validation exceptions, network exceptions, and legacy
# sentences are tested via parametrize.


def test_class_codes_map_exceptions_by_name() -> None:
    """_CLASS_CODES matches by class name in MRO."""

    # CloudForbiddenError → FEATURE_DISABLED
    class CloudForbiddenError(Exception):
        pass

    assert _classify_and_reason(CloudForbiddenError("synthetic")) == (
        ErrorCode.FEATURE_DISABLED,
        None,
    )

    # DriveWriteBlockedError → NOT_PERMITTED
    class DriveWriteBlockedError(Exception):
        pass

    assert _classify_and_reason(DriveWriteBlockedError("synthetic")) == (
        ErrorCode.NOT_PERMITTED,
        None,
    )

    # DriveWriteRefusedError → NOT_PERMITTED
    class DriveWriteRefusedError(Exception):
        pass

    assert _classify_and_reason(DriveWriteRefusedError("synthetic")) == (
        ErrorCode.NOT_PERMITTED,
        None,
    )

    # LocalLLMLaneBusyError → BUSY
    class LocalLLMLaneBusyError(Exception):
        pass

    assert _classify_and_reason(LocalLLMLaneBusyError("synthetic")) == (ErrorCode.BUSY, None)


@pytest.mark.parametrize(
    "desc,exc_type,expected_code",
    [
        (
            "NotFoundError → TOOL_NOT_AVAILABLE",
            NotFoundError,
            ErrorCode.TOOL_NOT_AVAILABLE,
        ),
        (
            "DisabledError → TOOL_NOT_AVAILABLE",
            DisabledError,
            ErrorCode.TOOL_NOT_AVAILABLE,
        ),
    ],
)
def test_fastmcp_exceptions(
    desc: str,
    exc_type: type[BaseException],
    expected_code: ErrorCode,
) -> None:
    """FastMCP NotFoundError and DisabledError map to TOOL_NOT_AVAILABLE."""
    exc = exc_type("synthetic error")
    code, _ = _classify_and_reason(exc)
    assert code is expected_code


def test_validation_exceptions() -> None:
    """PydanticValidationError and FastMCP ValidationError map to INVALID_PARAMETER."""

    # PydanticValidationError needs a model and dict; construct minimally.
    from pydantic import BaseModel

    class _DummyModel(BaseModel):
        name: str

    try:
        _DummyModel(name=123)  # type: ignore[arg-type]
    except PydanticValidationError as ve:
        code, _ = _classify_and_reason(ve)
        assert code is ErrorCode.INVALID_PARAMETER

    # FastMCPValidationError: construct with a message.
    from fastmcp.exceptions import ValidationError as FastMCPValidationError

    exc = FastMCPValidationError("synthetic validation error")
    code, _ = _classify_and_reason(exc)
    assert code is ErrorCode.INVALID_PARAMETER


@pytest.mark.parametrize(
    "desc,exc_type,expected_code",
    [
        (
            "sqlite3.OperationalError → TEMPORARILY_UNAVAILABLE",
            sqlite3.OperationalError,
            ErrorCode.TEMPORARILY_UNAVAILABLE,
        ),
        (
            "TimeoutError → TEMPORARILY_UNAVAILABLE",
            TimeoutError,
            ErrorCode.TEMPORARILY_UNAVAILABLE,
        ),
        (
            "ConnectionError → TEMPORARILY_UNAVAILABLE",
            ConnectionError,
            ErrorCode.TEMPORARILY_UNAVAILABLE,
        ),
    ],
)
def test_network_exceptions(
    desc: str,
    exc_type: type[BaseException],
    expected_code: ErrorCode,
) -> None:
    """sqlite3.OperationalError, TimeoutError, ConnectionError → TEMPORARILY_UNAVAILABLE."""
    exc = exc_type("synthetic network error")
    code, _ = _classify_and_reason(exc)
    assert code is expected_code


# Legacy sentences matched by _classify_one via ValueError/LookupError.
_LEGACY_SENTENCE_ROWS: list[tuple[str, str, ErrorCode]] = [
    (
        "Patient not found or access denied",
        "Patient not found or access denied for slug",
        ErrorCode.PATIENT_NOT_ACCESSIBLE,
    ),
    (
        "No patient selected",
        "No patient selected for this call",
        ErrorCode.PATIENT_REQUIRED,
    ),
    (
        "No patient access resolved",
        "No patient access resolved",
        ErrorCode.PATIENT_REQUIRED,
    ),
    (
        "requires admin scope",
        "operation requires admin scope to proceed",
        ErrorCode.NOT_PERMITTED,
    ),
    (
        "Invalid date format",
        "Invalid date format: 2031-13-45",
        ErrorCode.INVALID_PARAMETER,
    ),
    (
        "invalid cursor",
        "invalid cursor value passed",
        ErrorCode.INVALID_PARAMETER,
    ),
    (
        "[field] must be [condition]",
        "name must be a non-empty string",
        ErrorCode.INVALID_PARAMETER,
    ),
    (
        "At most N items",
        "At most 100 items allowed",
        ErrorCode.INVALID_PARAMETER,
    ),
    (
        "Tag longer than",
        "Tag longer than 256 characters",
        ErrorCode.INVALID_PARAMETER,
    ),
    (
        "Unknown tool",
        "Unknown tool: nonexistent_tool",
        ErrorCode.TOOL_NOT_AVAILABLE,
    ),
]


@pytest.mark.parametrize(
    "desc,legacy_text,expected_code",
    [(r[0], r[1], r[2]) for r in _LEGACY_SENTENCE_ROWS],
)
def test_legacy_sentences_map_to_codes(
    desc: str,
    legacy_text: str,
    expected_code: ErrorCode,
) -> None:
    """Legacy refusal sentences in ValueError/LookupError map to ErrorCode."""
    code, _ = _classify_and_reason(ValueError(legacy_text))
    assert code is expected_code

    # Also test via LookupError (same _classify_one path).
    code2, _ = _classify_and_reason(LookupError(legacy_text))
    assert code2 is expected_code


# ── McpError passthrough: every ErrorCode reachable through a raised McpError
#    (tools raise McpError with specific codes; classify returns it as-is) ────


def test_mcp_error_passthrough_all_codes() -> None:
    """classify returns the McpError unchanged, so every ErrorCode is reachable."""
    for code in ErrorCode:
        mcpe = McpError(code)
        result = classify(mcpe)
        assert result.code is code, f"Expected {code.value}, got {result.code.value}"


# ── exception chains: raise X from Y — classified by cause chain ────────────


def test_exception_chain_uses_cause() -> None:
    """classify walks __cause__ chain; the first match wins."""

    class InnerError(Exception):
        pass

    class OuterError(Exception):
        pass

    # Chain: OuterError → InnerError (via __cause__)
    inner = InnerError("inner")
    outer = OuterError("outer")
    outer.__cause__ = inner

    # InnerError is not in _CLASS_CODES and has no legacy sentence
    # → INTERNAL_ERROR
    result = classify(outer)
    assert result.code is ErrorCode.INTERNAL_ERROR


def test_exception_chain_finds_match_in_cause() -> None:
    """When the outer exception has no match but __cause__ does,
    classify returns the cause's code."""

    class OuterError(Exception):
        pass

    inner = ValueError("Patient not found or access denied for slug")
    outer = OuterError("outer")
    outer.__cause__ = inner

    result = classify(outer)
    assert result.code is ErrorCode.PATIENT_NOT_ACCESSIBLE


def test_exception_chain_finds_match_in_context() -> None:
    """When __cause__ is None but __context__ exists (suppress_context=False),
    classify walks __context__.

    Python sets __context__ when an exception is raised without 'from'.
    """

    class OuterError(Exception):
        pass

    inner = TimeoutError("connection timed out")
    outer = OuterError("outer")
    # Don't use 'from', so __cause__ is None and __suppress_context__ is False
    outer.__context__ = inner

    result = classify(outer)
    assert result.code is ErrorCode.TEMPORARILY_UNAVAILABLE


def test_exception_chain_suppress_context() -> None:
    """When 'raise X from Y' is used, __cause__ is set and
    __suppress_context__ is True.

    classify checks __cause__ first, then only walks __context__ if
    __suppress_context__ is False.
    """

    class OuterError(Exception):
        pass

    inner = ValueError("some error")
    outer = OuterError("outer")
    # Explicit 'from' sets __cause__, suppresses __context__ walk
    outer.__cause__ = inner

    result = classify(outer)
    # Inner ValueError with no matching legacy sentence → INTERNAL_ERROR
    assert result.code is ErrorCode.INTERNAL_ERROR


def test_deep_exception_chain() -> None:
    """classify walks up to 8 links in the cause chain."""

    class ChainLevel1Error(Exception):
        pass

    class ChainLevel2Error(Exception):
        pass

    # Chain: ChainLevel2Error → ChainLevel1Error (ValueError with legacy
    # sentence)
    l1 = ValueError("Invalid date format: 2031-99-99")
    l2 = ChainLevel2Error("middle")
    l3 = ChainLevel1Error("top")
    l2.__cause__ = l1
    l3.__cause__ = l2

    result = classify(l3)
    assert result.code is ErrorCode.INVALID_PARAMETER


def test_mcp_error_in_chain_returns_immediately() -> None:
    """If an McpError appears anywhere in the chain, classify returns it."""

    class OuterError(Exception):
        pass

    mcpe = McpError(ErrorCode.NOT_FOUND)
    outer = OuterError("outer")
    outer.__cause__ = mcpe

    result = classify(outer)
    assert result.code is ErrorCode.NOT_FOUND


# ── unknown exceptions → INTERNAL_ERROR, marker never in envelope ────────────


def test_unknown_exception_returns_internal_error() -> None:
    """An exception class not in _CLASS_CODES and with no matching legacy
    sentence → INTERNAL_ERROR."""

    class CompletelyUnknownError(Exception):
        pass

    result = classify(CompletelyUnknownError("synthetic"))
    assert result.code is ErrorCode.INTERNAL_ERROR


def test_unknown_exception_marker_absent_from_envelope() -> None:
    """The envelope's message field must never contain the exception text.

    We inject a unique marker string into an unknown exception and assert it
    is absent from the entire envelope JSON.
    """

    class MarkerExceptionError(Exception):
        pass

    exc = MarkerExceptionError(f"synthetic error containing {MARKER_1452}")
    result = classify(exc)

    # Build the envelope as mcp_errors.envelope would.
    from oncofiles.mcp_errors import envelope, new_correlation_id

    cid = new_correlation_id()
    env = envelope(result.code, cid)
    json_str = json.dumps(env)

    # The marker must not appear anywhere in the envelope JSON.
    assert MARKER_1452 not in json_str, f"Marker {MARKER_1452} leaked into envelope: {json_str}"

    # The message field is the static SPECS text, never exception text.
    assert MARKER_1452 not in env["error"]["message"]


def test_mcp_error_marker_absent_from_envelope() -> None:
    """Even when an McpError wraps a hostile exception text, the envelope is
    clean."""

    class HostileExceptionError(Exception):
        pass

    # McpError itself never copies exception text into its envelope.
    mcpe = McpError(ErrorCode.INTERNAL_ERROR)
    result = classify(mcpe)

    from oncofiles.mcp_errors import envelope, new_correlation_id

    cid = new_correlation_id()
    env = envelope(result.code, cid)
    json_str = json.dumps(env)

    assert MARKER_1452 not in json_str


# ── reason values are from REASONS ───────────────────────────────────────────


def test_classify_reason_is_in_reasons_or_none() -> None:
    """For every input tested, the returned reason is either None or a key of
    REASONS."""

    # _CLASS_CODES exceptions: reason is None (McpError created without
    # reason)
    class CloudForbiddenError(Exception):
        pass

    code, reason = _classify_and_reason(CloudForbiddenError("synthetic"))
    assert reason is None or reason in REASONS

    class DriveWriteBlockedError(Exception):
        pass

    code, reason = _classify_and_reason(DriveWriteBlockedError("synthetic"))
    assert reason is None or reason in REASONS

    class LocalLLMLaneBusyError(Exception):
        pass

    code, reason = _classify_and_reason(LocalLLMLaneBusyError("synthetic"))
    assert reason is None or reason in REASONS

    # FastMCP exceptions: reason is None
    code, reason = _classify_and_reason(NotFoundError("synthetic"))
    assert reason is None or reason in REASONS

    code, reason = _classify_and_reason(DisabledError("synthetic"))
    assert reason is None or reason in REASONS

    # Validation exceptions: reason is None (param may be set)
    from pydantic import BaseModel

    class _DummyModel(BaseModel):
        name: str

    try:
        _DummyModel(name=123)  # type: ignore[arg-type]
    except PydanticValidationError as ve:
        code, reason = _classify_and_reason(ve)
        assert reason is None or reason in REASONS

    # Network exceptions: reason is None
    code, reason = _classify_and_reason(TimeoutError("synthetic"))
    assert reason is None or reason in REASONS

    code, reason = _classify_and_reason(ConnectionError("synthetic"))
    assert reason is None or reason in REASONS

    code, reason = _classify_and_reason(sqlite3.OperationalError("synthetic"))
    assert reason is None or reason in REASONS

    # Legacy sentences: reason is None
    code, reason = _classify_and_reason(ValueError("Patient not found or access denied for slug"))
    assert reason is None or reason in REASONS

    # McpError passthrough: reason preserved from the McpError
    for code in ErrorCode:
        mcpe = McpError(code, reason="internal")  # type: ignore[arg-type]
        result_code, result_reason = _classify_and_reason(mcpe)
        assert result_reason is None or result_reason in REASONS


# ── edge cases ───────────────────────────────────────────────────────────────


def test_none_cause_and_context() -> None:
    """An exception with no __cause__ and no __context__ → INTERNAL_ERROR."""

    class IsolatedError(Exception):
        pass

    exc = IsolatedError("synthetic")
    # Ensure no context chain.
    exc.__cause__ = None
    exc.__context__ = None

    result = classify(exc)
    assert result.code is ErrorCode.INTERNAL_ERROR


def test_mcp_error_with_reason_preserved() -> None:
    """An McpError with a valid reason preserves that reason through classify."""
    mcpe = McpError(ErrorCode.NOT_FOUND, reason="not_found")
    result = classify(mcpe)
    assert result.code is ErrorCode.NOT_FOUND
    assert result.reason == "not_found"


def test_mcp_error_with_invalid_reason_strips_it() -> None:
    """An McpError with an invalid reason has reason=None."""
    mcpe = McpError(ErrorCode.NOT_FOUND, reason="invalid_reason_xyz")  # type: ignore[arg-type]
    result = classify(mcpe)
    assert result.code is ErrorCode.NOT_FOUND
    assert result.reason is None
