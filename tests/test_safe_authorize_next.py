"""Table-driven test for server._safe_authorize_next (the sign-in next rule).

Regression lock for #1384.  Verifies that the Python function
``server._safe_authorize_next`` and its JS counterpart ``safeAuthorizeNext``
in ``dashboard.js`` agree on which ``next`` values are accepted for the
OAuth /authorize redirect.

Accepted: exactly ``/authorize`` or ``/authorize?<query>``, at most 4096
characters, printable ASCII only (no backslash, whitespace, control chars
or fragment).  Anything else is refused so the sign-in page can never
become an open redirect.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from oncofiles.server import _safe_authorize_next

# ── Test table: (input, expected_python_result) ───────────────────────

# accepted values → Python returns the string itself
_ACCEPTED = [
    "/authorize",
    "/authorize?client_id=x",
    "/authorize?response_type=code&client_id=test&redirect_uri=https%3A%2F%2Fexample.test",
    "/authorize?state=abc123&scope=openid+profile",
]

# rejected values → Python returns None
_REJECTED = [
    "//evil.test/authorize",  # protocol-relative → open redirect
    "/authorize/../x",  # path traversal
    "/authorizex",  # different path (no trailing slash match)
    "https://evil.test/authorize",  # absolute URL → open redirect
    "/dashboard",  # wrong path entirely
    "",  # empty string
]

# rejected: contains forbidden characters (backslash, hash, control, non-ASCII)
_REJECTED_CHARS = [
    "/authorize\\back",  # backslash forbidden
    "/authorize#fragment",  # fragment forbidden
    "/authorize\x01ctrl",  # control character (SOH)
    "/authorize\u00e9",  # non-ASCII (é, U+00E9)
    "/authorize\x7f",  # DEL control char (0x7F is excluded by ord >= 0x7F)
]

# rejected: exceeds max length (4096 chars)
_REJECTED_LENGTH = [
    "/authorize?" + "x" * 4097,  # one over the limit
]

# rejected: non-string input types
_REJECTED_TYPES = [
    None,
    123,
    3.14,
    ["/authorize"],
]


# ── Python-side parameterized test ────────────────────────────────────


@pytest.mark.parametrize(
    "value,expected",
    [(v, v) for v in _ACCEPTED]
    + [(v, None) for v in _REJECTED + _REJECTED_CHARS + _REJECTED_LENGTH + _REJECTED_TYPES],
)
def test_safe_authorize_next_table(value, expected):
    """Assert _safe_authorize_next returns the value (accepted) or None (rejected)."""
    result = _safe_authorize_next(value)
    if expected is None:
        assert result is None, f"Expected rejection for {value!r}, got {result!r}"
    else:
        assert result == value, f"Expected acceptance for {value!r}, got {result!r}"


# ── JS-side test (conditional) ───────────────────────────────────────


def _safe_authorize_next_js(value: str, tmp_dir: Path) -> str:
    """Run safeAuthorizeNext from dashboard.js under Node.

    Extracts only the constant and function (avoids browser-API references
    in the rest of dashboard.js).  Returns the JS result (empty string for
    rejection, value for acceptance).
    """
    base = Path(__file__).parent.parent / "src" / "oncofiles"
    js_source = (base / "dashboard.js").read_text()

    # Extract the constant and function body only.
    max_len_start = js_source.index("var AUTHORIZE_NEXT_MAX_LEN")
    line_end = js_source.index("\n", max_len_start)
    func_start = js_source.index("function safeAuthorizeNext(value)")
    # Find the matching closing brace of the function.
    brace_count = 0
    func_end = func_start
    for i in range(func_start, len(js_source)):
        if js_source[i] == "{":
            brace_count += 1
        elif js_source[i] == "}":
            brace_count -= 1
            if brace_count == 0:
                func_end = i
                break
    snippet = (
        js_source[max_len_start : line_end + 1]  # var AUTHORIZE_NEXT_MAX_LEN = 4096;
        + "\n"
        + js_source[func_start : func_end + 1]
    )

    call = f"JSON.stringify(safeAuthorizeNext({json.dumps(value)}))"
    script = snippet + f"\nprocess.stdout.write({call});"

    wrapper = tmp_dir / "_safe_auth_test.js"
    wrapper.write_text(script)
    result = subprocess.run(
        ["node", str(wrapper)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, f"Node execution failed: {result.stderr}"
    return json.loads(result.stdout)


def test_safe_authorize_next_js_matches_python(tmp_path: Path):
    """Assert the JS safeAuthorizeNext mirrors Python _safe_authorize_next.

    Only runs when node is available and dashboard.js can be loaded.
    Skips gracefully if Node is not installed or the file is missing.
    """
    base = Path(__file__).parent.parent / "src" / "oncofiles"
    js_path = base / "dashboard.js"

    # Skip if dashboard.js doesn't exist (e.g. during partial builds)
    if not js_path.exists():
        pytest.skip("dashboard.js not found")

    # Skip if node is not available (check by trying a trivial run)
    try:
        null_result = subprocess.run(
            ["node", "--version"], capture_output=True, text=True, timeout=10
        )
        if null_result.returncode != 0:
            pytest.skip("node not available")
    except FileNotFoundError:
        pytest.skip("node binary not found")

    # Test accepted values — JS should return the value itself
    for value in _ACCEPTED:
        js_result = _safe_authorize_next_js(value, tmp_path)
        assert js_result == value, f"JS rejected accepted value {value!r}, got {js_result!r}"

    # Test rejected values — JS should return empty string
    all_rejected = _REJECTED + _REJECTED_CHARS + _REJECTED_LENGTH
    for value in all_rejected:
        js_result = _safe_authorize_next_js(value, tmp_path)
        assert js_result == "", f"JS accepted rejected value {value!r}, got {js_result!r}"
