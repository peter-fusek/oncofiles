"""#1256: a tool call returns content the way the MCP spec expects.

Our tools return the JSON text the model reads (``-> str``). FastMCP used to
derive an output schema ``{result: string}`` for them and answer
``structuredContent: {"result": "<the JSON as a string>"}`` with
``_meta.fastmcp.wrap_result``; MCP Inspector (and a directory reviewer) then
warns "No text block matches structured content". ``_OncofilesMCP.tool``
registers every tool without an output schema unless its registration names
one, so a call answers one text block (the same text, byte for byte) and no
structured content, and ``tools/list`` carries no ``outputSchema``.

* lock: no registered tool has an output schema (a new tool cannot regress);
* the override: a tool registered on ``_OncofilesMCP`` gets none, an explicit
  one is kept, and the text block is byte-identical to FastMCP's default;
* over real HTTP (uvicorn on 127.0.0.1, the production app): ``tools/list``
  on ``/mcp`` has no ``outputSchema`` and ``whoami`` answers a text block of
  JSON with no ``structuredContent`` and no ``wrap_result`` meta.

Synthetic data only.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.test_tool_surface import OPERATOR_TOKEN, _client, live_server  # noqa: F401


@pytest.fixture(scope="module")
def registered():
    from oncofiles.server import mcp

    return asyncio.run(mcp.list_tools())


def test_no_registered_tool_has_an_output_schema(registered):
    """A tool returning a JSON string must not get FastMCP's wrapped
    ``{result: string}`` schema. If a tool ever returns structured data on
    purpose, give it a real object schema and make its text block the
    serialisation of that object, then list it here deliberately."""
    with_schema = sorted(t.name for t in registered if t.output_schema is not None)
    assert with_schema == []


def test_no_registered_tool_wraps_its_result(registered):
    wrapped = sorted(
        t.name
        for t in registered
        if isinstance(t.output_schema, dict) and t.output_schema.get("x-fastmcp-wrap-result")
    )
    assert wrapped == []


def _demo() -> str:
    """Synthetic tool returning JSON text, like every Oncofiles tool."""
    return json.dumps({"patient": "synthetic", "values": [1, 2.5], "note": "č"}, indent=2)


async def _call(server, name: str):
    from fastmcp import Client

    async with Client(server) as client:
        tools = {t.name: t for t in await client.list_tools()}
        result = await client.call_tool(name, {})
    return tools[name], result


async def test_override_drops_the_schema_and_keeps_the_text_byte_for_byte():
    from fastmcp import FastMCP

    from oncofiles.server import _OncofilesMCP

    plain = FastMCP("plain-1256")
    plain.tool()(_demo)
    ours = _OncofilesMCP("ours-1256")
    ours.tool()(_demo)

    plain_tool, plain_result = await _call(plain, "_demo")
    our_tool, our_result = await _call(ours, "_demo")

    # before: FastMCP's default wraps the string
    assert plain_tool.output_schema is not None
    assert plain_result.structured_content == {"result": _demo()}

    # after: text only, the same bytes
    assert our_tool.output_schema is None
    assert our_result.structured_content is None
    assert [c.type for c in our_result.content] == ["text"]
    assert our_result.content[0].text == plain_result.content[0].text == _demo()
    assert not ((our_result.meta or {}).get("fastmcp") or {}).get("wrap_result")


def test_an_explicit_output_schema_is_kept():
    from oncofiles.server import _OncofilesMCP

    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    ours = _OncofilesMCP("explicit-1256")

    def counted() -> dict:
        return {"n": 1}

    ours.tool(output_schema=schema)(counted)
    tool = asyncio.run(ours.list_tools())[0]
    assert tool.output_schema == schema


async def test_public_mcp_whoami_is_spec_clean(live_server):  # noqa: F811
    async with _client(f"{live_server}/mcp", OPERATOR_TOKEN) as c:
        tools = await c.list_tools()
        result = await c.call_tool("whoami", {}, raise_on_error=False)

    assert tools, "expected user tools on /mcp"
    assert [t.name for t in tools if t.output_schema is not None] == []

    assert not result.is_error
    assert result.structured_content is None
    assert [c.type for c in result.content] == ["text"]
    assert isinstance(json.loads(result.content[0].text), dict)
    assert not ((result.meta or {}).get("fastmcp") or {}).get("wrap_result")
