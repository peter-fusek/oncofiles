"""#1256 (directory review): every user tool states all four behaviour hints
(readOnlyHint, destructiveHint, idempotentHint, openWorldHint) plus a title,
as clients see it through the server's transforms; write and egress tools
are never marked read-only.
"""

from __future__ import annotations

from oncofiles.tool_annotations import EGRESS_TOOLS, WRITE_TOOLS, _annotate
from oncofiles.tool_surface import USER_TOOL_IDEMPOTENT, USER_TOOL_TITLES, USER_TOOLS, with_meta
from tests.test_1004_anon_tools_list import _payloads, _post  # noqa: F401
from tests.test_tool_surface import live_server  # noqa: F401

LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
HINTS = ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint")


async def _raw_user_tools():
    from oncofiles.server import mcp

    # the registered tools, before the server's transforms
    return [t for t in await mcp._local_provider.list_tools() if t.name in USER_TOOLS]


def _as_seen(tool):
    return with_meta(_annotate(tool.model_copy()))


async def test_every_user_tool_has_title_and_four_hints():
    """In process, every user tool (feature-gated ones included)."""
    tools = await _raw_user_tools()
    assert {t.name for t in tools} == set(USER_TOOLS)
    for raw in tools:
        tool = _as_seen(raw)
        assert tool.title == USER_TOOL_TITLES[tool.name]
        for hint in HINTS:
            value = getattr(tool.annotations, hint)
            assert isinstance(value, bool), f"{tool.name}: {hint} is {value!r}"


async def test_idempotent_table_is_exact():
    """The table names exactly the user tools whose registration (and the
    #608 classification) leaves idempotentHint unset: no stale entry."""
    unset = set()
    for raw in await _raw_user_tools():
        ann = _annotate(raw.model_copy()).annotations
        if ann is None or ann.idempotent_hint is None:
            unset.add(raw.name)
    assert set(USER_TOOL_IDEMPOTENT) == unset


async def test_write_and_egress_tools_are_never_read_only():
    for raw in await _raw_user_tools():
        if raw.name in WRITE_TOOLS | EGRESS_TOOLS:
            tool = _as_seen(raw)
            assert tool.annotations.read_only_hint is False, raw.name


def test_choices_for_adds_and_one_time_codes():
    for name in ("add_clinical_record", "add_clinical_record_note", "add_treatment_event"):
        assert USER_TOOL_IDEMPOTENT[name] is False
    assert USER_TOOL_IDEMPOTENT["upload_document"] is False
    assert USER_TOOL_IDEMPOTENT["gdrive_auth_callback"] is False


async def test_anonymous_list_states_all_four_hints(live_server):  # noqa: F811
    r = await _post(f"{live_server}/mcp", LIST)
    assert r.status_code == 200, r.text
    [listed] = _payloads(r.text)
    for tool in listed["result"]["tools"]:
        ann = tool.get("annotations") or {}
        assert tool.get("title"), tool["name"]
        for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(ann.get(key), bool), f"{tool['name']}: {key} = {ann.get(key)!r}"
