"""User tools with read-style names are marked readOnlyHint=True (#1301).

A user tool whose name starts with ``get_``, ``list_``, ``search_`` or
``find_``, or ends with ``_status`` / ``_overview`` / ``_detail`` should
be marked ``readOnlyHint=True``.  Exceptions are tools that write (OCR
cache, tokens) — every entry must exist and still match a pattern.

May only shrink; a new entry needs a reason."""

from __future__ import annotations

import re

from oncofiles import server, tool_surface

# May only shrink; a new entry needs a reason.
EXCEPTIONS: dict[str, str] = {
    "gdrive_auth_status": "reads OAuth token status from DB (no write)",
}


def _matches_read_pattern(name: str) -> bool:
    return name.startswith(("get_", "list_", "search_", "find_")) or bool(
        re.search(r"_(status|overview|detail)$", name)
    )


async def test_user_tools_with_read_names_are_read_only():
    tools = await server.mcp.list_tools()
    user_tools = {t.name: t for t in tools if t.name in tool_surface.USER_TOOLS}
    mismatches = []
    for name, t in user_tools.items():
        if not _matches_read_pattern(name):
            continue
        ro = t.annotations.readOnlyHint if t.annotations else None
        if name not in EXCEPTIONS and ro is not True:
            mismatches.append(name)
    assert mismatches == [], f"read-style tools without readOnlyHint=True: {mismatches}"
    # Every exception must still match a pattern (no stale entries).
    for name in EXCEPTIONS:
        assert _matches_read_pattern(name), f"{name} no longer matches a read pattern"
