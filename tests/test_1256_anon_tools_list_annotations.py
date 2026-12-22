"""#1256: anonymous tools/list returns title + hints for every user tool.

Over real HTTP (uvicorn on 127.0.0.1, the production app built by
``mcp.http_app`` with the real ``PersistentOAuthProvider``):

* without any Authorization header, ``tools/list`` answers and every listed
  tool carries a non-empty ``title`` (matching ``USER_TOOL_TITLES``) and
  explicit ``readOnlyHint`` / ``destructiveHint`` / ``idempotentHint`` /
  ``openWorldHint`` annotations;
* no operator tool name appears in the anonymous list;
* a tool with ``readOnlyHint: true`` never has ``destructiveHint: true``.

Synthetic token and data only.
"""

from __future__ import annotations

from oncofiles.tool_surface import OPERATOR_TOOLS, USER_TOOL_TITLES, USER_TOOLS
from tests.test_1004_anon_tools_list import _payloads, _post  # noqa: F401
from tests.test_tool_surface import live_server  # noqa: F401

LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}


async def test_anonymous_list_has_no_operator_tools(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    names = {t["name"] for t in listed["result"]["tools"]}
    assert names & OPERATOR_TOOLS == set()


async def test_anonymous_list_names_match_user_tools(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    names = {t["name"] for t in listed["result"]["tools"]}
    from oncofiles.health_facts import TOOLS as HEALTH_FACTS_TOOLS

    # #1560: the health-facts tools are never in the anonymous catalogue
    assert names == set(USER_TOOLS) - set(HEALTH_FACTS_TOOLS)


async def test_every_tool_has_non_empty_title(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    for tool in listed["result"]["tools"]:
        name = tool["name"]
        title = tool.get("title")
        assert title, f"tool {name!r} has no title; add it to USER_TOOL_TITLES in tool_surface.py"
        assert len(title) > 0, f"tool {name!r} has empty title"


async def test_titles_match_user_tool_titles_dict(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    for tool in listed["result"]["tools"]:
        name = tool["name"]
        title = tool.get("title")
        expected = USER_TOOL_TITLES.get(name)
        assert title == expected, f"tool {name!r} title is {title!r}, expected {expected!r}"


async def test_every_tool_has_all_four_hints(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    for tool in listed["result"]["tools"]:
        name = tool["name"]
        annotations = tool.get("annotations")
        assert annotations is not None, f"tool {name!r} has no annotations dict"
        assert "readOnlyHint" in annotations, f"tool {name!r} annotations missing readOnlyHint"
        assert "destructiveHint" in annotations, (
            f"tool {name!r} annotations missing destructiveHint"
        )
        assert "idempotentHint" in annotations, f"tool {name!r} annotations missing idempotentHint"
        assert "openWorldHint" in annotations, f"tool {name!r} annotations missing openWorldHint"


async def test_hints_are_boolean(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    for tool in listed["result"]["tools"]:
        name = tool["name"]
        ro = tool["annotations"]["readOnlyHint"]
        ds = tool["annotations"]["destructiveHint"]
        ow = tool["annotations"]["openWorldHint"]
        idem = tool["annotations"]["idempotentHint"]
        assert isinstance(idem, bool), f"tool {name!r} idempotentHint is {idem!r}, expected bool"
        assert isinstance(ow, bool), f"tool {name!r} openWorldHint is {ow!r}, expected bool"
        assert isinstance(ro, bool), f"tool {name!r} readOnlyHint is {ro!r}, expected bool"
        assert isinstance(ds, bool), f"tool {name!r} destructiveHint is {ds!r}, expected bool"


async def test_no_tool_has_both_hints_true(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    for tool in listed["result"]["tools"]:
        name = tool["name"]
        ro = tool["annotations"]["readOnlyHint"]
        ds = tool["annotations"]["destructiveHint"]
        assert not (ro and ds), (
            f"tool {name!r} has readOnlyHint=true AND destructiveHint=true; "
            "a read-only tool must not be marked destructive"
        )
