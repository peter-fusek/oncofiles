"""Every user tool carries a title and explicit hints (connector directories, #1256)."""

from __future__ import annotations

import pytest

from oncofiles import server, tool_surface


def test_every_user_tool_has_a_title_and_nothing_else_does():
    assert set(tool_surface.USER_TOOL_TITLES) == set(tool_surface.USER_TOOLS)
    for name, title in tool_surface.USER_TOOL_TITLES.items():
        assert 3 <= len(title) <= 60 and title[0].isupper(), name


@pytest.fixture
async def tools():
    # mcp.list_tools() goes through the transforms without starting the server
    # lifespan (a Client would reconfigure logging for every later test)
    return {t.name: t for t in await server.mcp.list_tools()}


async def test_listed_user_tools_have_title_and_hints(tools):
    user = {n: t for n, t in tools.items() if n in tool_surface.USER_TOOLS}
    assert set(user) == set(tool_surface.USER_TOOLS)
    for name, t in user.items():
        title = tool_surface.USER_TOOL_TITLES[name]
        assert t.title == title and t.annotations.title == title, name


async def test_every_tool_states_its_hints(tools):
    for name, t in tools.items():
        a = t.annotations
        assert a is not None and a.read_only_hint is not None, name
        if not a.read_only_hint:
            assert a.destructive_hint is not None, name


async def test_folder_status_is_read_only(tools):
    # reads the last run row and the in-memory probe only (#1256 review)
    a = tools["curated_folder_status"].annotations
    assert a.read_only_hint is True and a.destructive_hint is False
    assert a.open_world_hint is False
