"""#1256: connector-directory metadata of every user tool.

* every user tool declares all three hints (readOnlyHint, destructiveHint,
  openWorldHint) as booleans; openWorldHint is true exactly for the tools in
  ``OPEN_WORLD_USER_TOOLS`` (they reach Google or the Files API for the user);
* every parameter of a user tool has a non-empty description;
* no user tool description is longer than ``MAX_DESCRIPTION_CHARS``.

In-process ``list_tools`` (outside an HTTP request the full surface is
served, with the same ``with_meta`` the public ``/mcp`` applies).
"""

from __future__ import annotations

import pytest

from oncofiles import server
from oncofiles.tool_surface import OPEN_WORLD_USER_TOOLS, USER_TOOLS

MAX_DESCRIPTION_CHARS = 1500


@pytest.fixture(scope="module")
async def user_tools():
    tools = await server.mcp.list_tools()
    found = {t.name: t for t in tools if t.name in USER_TOOLS}
    assert set(found) == set(USER_TOOLS)
    return found


def test_open_world_set_is_user_tools_only():
    assert OPEN_WORLD_USER_TOOLS <= USER_TOOLS


async def test_every_user_tool_declares_all_three_hints(user_tools):
    for name, tool in sorted(user_tools.items()):
        ann = tool.annotations
        assert ann is not None, name
        for hint in ("read_only_hint", "destructive_hint", "open_world_hint"):
            value = getattr(ann, hint)
            assert isinstance(value, bool), f"{name}: {hint} is {value!r}"


async def test_open_world_hint_matches_the_classification(user_tools):
    wrong = {
        name: tool.annotations.open_world_hint
        for name, tool in user_tools.items()
        if tool.annotations.open_world_hint != (name in OPEN_WORLD_USER_TOOLS)
    }
    assert wrong == {}


async def test_every_user_tool_parameter_has_a_description(user_tools):
    missing = {}
    for name, tool in sorted(user_tools.items()):
        props = (tool.parameters or {}).get("properties", {})
        bad = [p for p, schema in props.items() if not (schema.get("description") or "").strip()]
        if bad:
            missing[name] = bad
    assert missing == {}


async def test_user_tool_descriptions_are_short(user_tools):
    long = {
        name: len(tool.description or "")
        for name, tool in user_tools.items()
        if len(tool.description or "") > MAX_DESCRIPTION_CHARS
    }
    assert long == {}
