"""The MCP server instructions name only tools the public connector can call (#1283, #887)."""

from __future__ import annotations

import re

from oncofiles import server, tool_surface


async def _named_tools() -> set[str]:
    # mcp.list_tools() outside an HTTP request lists the full surface without
    # starting the lifespan (a Client would reconfigure logging, caplog pitfall)
    names = {t.name for t in await server.mcp.list_tools()}
    text = server._MCP_INSTRUCTIONS
    return {
        n for n in names if re.search(rf"(?<![A-Za-z0-9_]){re.escape(n)}(?![A-Za-z0-9_])", text)
    }


async def test_instructions_name_only_user_tools():
    named = await _named_tools()
    not_user = sorted(named - set(tool_surface.USER_TOOLS))
    assert not not_user, f"instructions name tools the connector cannot call: {not_user}"
    operator = sorted(named & set(tool_surface.OPERATOR_TOOLS))
    assert not operator, f"instructions name operator tools: {operator}"


async def test_instructions_name_at_least_one_user_tool():
    assert await _named_tools() & set(tool_surface.USER_TOOLS), (
        "no user tool named in _MCP_INSTRUCTIONS; did the text move?"
    )
