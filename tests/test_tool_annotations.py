"""#608: MCP tool annotations (readOnlyHint / destructiveHint).

Locks the declarative classification in ``oncofiles.tool_annotations``:
every registered tool is classified, read-only tools carry
``readOnlyHint=true`` on the wire, and nothing that writes is marked
read-only.
"""

from __future__ import annotations

import asyncio
import inspect
import re

import pytest

from oncofiles.tool_annotations import (
    DESTRUCTIVE_TOOLS,
    EGRESS_TOOLS,
    READ_ONLY_TOOLS,
    WRITE_TOOLS,
)

ALL_CLASSIFIED = READ_ONLY_TOOLS | DESTRUCTIVE_TOOLS | EGRESS_TOOLS | WRITE_TOOLS

# Modules that annotate their own tools or belong to another work stream.
SELF_MANAGED_MODULES = (
    "oncofiles.tools.clinical_facts",
    "oncofiles.tools.curated",
    # #742: verify_fact / unverify_fact / correct_fact set explicit write
    # annotations (readOnlyHint=false) at registration.
    "oncofiles.tools.fact_review",
    # #1175: outreach tools set explicit read / non-destructive write annotations.
    "oncofiles.tools.outreach",
    # #1353: exercise_program registers with explicit read-only annotations.
    "oncofiles.tools.exercises",
    # #1353: the operator exercise extraction tools set their own annotations.
    "oncofiles.tools.exercise_extract",
    # #1674: the operator dry run of administrative events is read-only by registration.
    "oncofiles.tools.admin_extract",
    # #1258: visit_brief registers with explicit read-only annotations.
    "oncofiles.tools.visit_brief",
    # #1408: the artifact registry tools set explicit read / write annotations.
    "oncofiles.tools.artifacts",
    # #1458: genetic_predispositions registers with explicit read-only annotations.
    "oncofiles.tools.genetics",
    # #1496: the care workspace tools set explicit read / non-destructive write annotations.
    "oncofiles.tools.care_workspace",
    # #1554: assistant_rows_backfill registers with explicit non-destructive write annotations.
    "oncofiles.tools.assistant_rows",
)


@pytest.fixture(scope="module")
def tools():
    from oncofiles.server import mcp

    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def _managed(tools):
    return {n: t for n, t in tools.items() if t.fn.__module__ not in SELF_MANAGED_MODULES}


def test_sets_are_disjoint():
    sets = [READ_ONLY_TOOLS, DESTRUCTIVE_TOOLS, EGRESS_TOOLS, WRITE_TOOLS]
    assert sum(len(s) for s in sets) == len(ALL_CLASSIFIED)


def test_every_tool_is_classified(tools):
    """A new tool must be put in READ_ONLY_TOOLS, DESTRUCTIVE_TOOLS,
    EGRESS_TOOLS or WRITE_TOOLS (oncofiles/tool_annotations.py) before it ships."""
    classified = ALL_CLASSIFIED
    missing = sorted(set(_managed(tools)) - classified)
    assert missing == [], f"classify these tools in tool_annotations.py: {missing}"


def test_no_stale_names(tools):
    classified = ALL_CLASSIFIED
    assert sorted(classified - set(tools)) == []


def test_read_only_tools_annotated(tools):
    for name in READ_ONLY_TOOLS:
        ann = tools[name].annotations
        assert ann is not None, name
        assert ann.read_only_hint is True, name
        assert ann.destructive_hint is False, name


def test_destructive_tools_annotated(tools):
    for name in DESTRUCTIVE_TOOLS:
        ann = tools[name].annotations
        assert ann is not None and ann.read_only_hint is False and ann.destructive_hint is True


def test_bulk_export_tools_keep_manual_allow(tools):
    """Bulk patient-data egress into a chat must never be auto-approvable."""
    assert {"export_manifest", "export_document_package"} <= EGRESS_TOOLS
    # #1256: the spec defaults are written out (readOnlyHint false,
    # destructiveHint true): never auto-approvable, as before
    for name in EGRESS_TOOLS:
        ann = tools[name].annotations
        assert ann.read_only_hint is False and ann.destructive_hint is True, name


def test_write_tools_keep_spec_defaults(tools):
    for name in WRITE_TOOLS:
        ann = tools[name].annotations
        assert ann is None or ann.read_only_hint is not True, name


def test_self_managed_annotations_untouched(tools):
    """clinical_facts sets its own READ_ONLY; curated tools are not touched here."""
    for name, t in tools.items():
        if t.fn.__module__ == "oncofiles.tools.curated":
            assert name not in ALL_CLASSIFIED


_WRITE_NAME = re.compile(
    r"^(add|delete|update|set|store|upload|restore|rename|repair|reassign|backfill|"
    r"enhance|extract|detect|sync|setup|fetch|log|select|unblock|validate|consolidate)_"
)


def test_read_only_names_do_not_look_like_writes():
    assert [n for n in READ_ONLY_TOOLS if _WRITE_NAME.match(n)] == []


# Calls that write somewhere; none may appear in a read-only tool's body.
_WRITE_CALL = re.compile(
    r"\b(?:db|gdrive|files)\.(?:insert|update|delete|set|save|add|upsert|store|record|"
    r"restore|upload|rename|move|trash|create|mark|replace|log)_?\w*\(|"
    r"_ensure_ocr_text|_get_client\(|\bcommit\(|create_task\(",
)


def test_read_only_bodies_have_no_write_calls(tools):
    offenders = {}
    for name in READ_ONLY_TOOLS:
        hits = _WRITE_CALL.findall(inspect.getsource(tools[name].fn))
        if hits:
            offenders[name] = hits
    assert offenders == {}


def test_annotations_reach_the_wire():
    """What an MCP client actually receives from tools/list."""
    from fastmcp import Client

    from oncofiles.server import mcp

    async def _list():
        async with Client(mcp) as client:
            return {t.name: t for t in await client.list_tools()}

    wire = asyncio.run(_list())
    assert wire["list_documents"].annotations.read_only_hint is True
    assert wire["query_db"].annotations.read_only_hint is True
    assert wire["delete_document"].annotations.destructive_hint is True
    export = wire["export_manifest"].annotations  # #1256: spec defaults written out
    assert export.read_only_hint is False and export.destructive_hint is True
    upload = wire["upload_document"].annotations
    assert upload is None or upload.read_only_hint is not True
