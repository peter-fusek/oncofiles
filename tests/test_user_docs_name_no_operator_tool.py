"""Operator tools must not appear in user-facing docs (#1300).

The connector guides (README.md, docs/connectors.md) describe what a
connector user can call.  Operator tools belong on /ops/mcp only and
must not leak into those documents.
"""

from __future__ import annotations

import re
from pathlib import Path

from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOLS

_ROOT = Path(__file__).resolve().parent.parent
_USER_DOCS: list[str] = ["README.md", "docs/connectors.md"]

# Allowlist for operator tools that legitimately appear in user docs.
# Add a name here only when the maintainer confirms it belongs; this list
# may only shrink as docs are cleaned up.
KNOWN: list[str] = []


def test_no_operator_tools_in_user_docs() -> None:
    violations: dict[str, list[str]] = {}

    for doc_path in _USER_DOCS:
        full = _ROOT / doc_path
        text = full.read_text(encoding="utf-8")
        found: list[str] = []
        for tool in sorted(OPERATOR_TOOLS):
            regex = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(tool) + r"(?![A-Za-z0-9_])")
            if regex.search(text):
                found.append(tool)
        if found:
            violations[doc_path] = found

    assert not violations, "Operator tools found in user docs:\n" + "\n".join(
        f"  {doc}: {', '.join(tools)}" for doc, tools in violations.items()
    )


def test_user_docs_name_at_least_one_tool() -> None:
    """Ensure the docs actually name at least one user tool (non-vacuous)."""
    found_any: list[str] = []

    for doc_path in _USER_DOCS:
        full = _ROOT / doc_path
        text = full.read_text(encoding="utf-8")
        for tool in sorted(USER_TOOLS):
            regex = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(tool) + r"(?![A-Za-z0-9_])")
            if regex.search(text):
                found_any.append(f"{doc_path}:{tool}")

    assert found_any, f"No user tool names found in any of {_USER_DOCS}; the scan is vacuous"
