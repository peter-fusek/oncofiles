"""Care workspace, area three: care options and search runs (#1496).

Locks: the verdict write rule (recommended / watch only for phase3 | standard |
registered; an early option only archived, with a reason), an option's run
resolved within this patient, the summary grouped by verdict, archive instead
of delete, all-or-nothing import and the surfaces. Everything is invented.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from oncofiles.database import Database
from oncofiles.sharing import VIEWER_TOOLS
from oncofiles.tool_surface import USER_TOOL_TITLES, USER_TOOLS
from oncofiles.tools import care_workspace as tools


class _Ctx:
    session_id = None

    class _Req:
        def __init__(self, db):
            self.lifespan_context = {"db": db}

    def __init__(self, db):
        self.request_context = self._Req(db)


@pytest.fixture
def env(db: Database):
    return SimpleNamespace(db=db, ctx=_Ctx(db))


def _j(raw: str) -> dict:
    return json.loads(raw)


RUN = {"external_id": "run.2028-02", "run_date": "2028-02-01", "scope": "KRAS",
       "query": "fáza 3, kolorektum", "summary": "Tri štúdie, jedna vhodná."}  # fmt: skip
OPTION = {"external_id": "opt.study-a", "kind": "study", "title": "Vymyslená štúdia A",
          "identifier": "NCT00000000", "phase_class": "phase3", "verdict": "recommended",
          "verdict_reason": "Zodpovedá línii liečby.", "run": "run.2028-02",
          "source_url": "https://example.test/study-a"}  # fmt: skip


async def test_option_with_its_run_and_the_summary(env):
    assert _j(await tools.care_runs_upsert(env.ctx, item=RUN))["created"]
    made = _j(await tools.care_options_upsert(env.ctx, item=OPTION))
    assert made["created"] and made["option"]["run"] == "run.2028-02"
    summary = _j(await tools.care_options_summary(env.ctx))
    assert [o["external_id"] for o in summary["options"]["recommended"]] == ["opt.study-a"]
    assert summary["runs"][0]["external_id"] == "run.2028-02"


async def test_an_unknown_run_is_not_found(env):
    out = _j(await tools.care_options_upsert(env.ctx, item={**OPTION, "run": "run.missing"}))
    assert out == {"error": "not_found", "field": "run"}


@pytest.mark.parametrize(
    "item",
    [
        {**OPTION, "phase_class": "early"},  # early recommended
        {**OPTION, "phase_class": "other", "verdict": "watch"},
        {**OPTION, "phase_class": "early", "verdict": "unsuitable"},  # early: only archived
        {**OPTION, "phase_class": None},  # recommended without a phase class
    ],
)
async def test_the_verdict_rule(env, item):
    item = {k: v for k, v in item.items() if k != "run"}
    out = _j(await tools.care_options_upsert(env.ctx, item=item))
    assert out["error"] == "verdict_not_allowed"
    assert _j(await tools.care_options_summary(env.ctx, include_archived=True))["count"] == 0


async def test_an_early_option_is_archived_with_a_reason(env):
    early = {k: v for k, v in OPTION.items() if k != "run"}
    early.update(external_id="opt.early-b", phase_class="early", verdict="archived")
    assert _j(await tools.care_options_upsert(env.ctx, item=early))["error"] == "missing_field"
    ok = _j(await tools.care_options_upsert(env.ctx, item={**early, "archive_reason": "fáza 1"}))
    assert ok["created"] and ok["option"]["verdict"] == "archived"
    assert _j(await tools.care_options_summary(env.ctx))["count"] == 0  # archived hidden
    every = _j(await tools.care_options_summary(env.ctx, include_archived=True))
    assert every["options"]["archived"][0]["archive_reason"] == "fáza 1"


async def test_a_change_keeps_the_rule_and_the_version(env):
    plain = {k: v for k, v in OPTION.items() if k != "run"}
    _j(await tools.care_options_upsert(env.ctx, item=plain))
    to_early = _j(await tools.care_options_upsert(
        env.ctx, item={"external_id": "opt.study-a", "phase_class": "early"}, expected_version=1
    ))  # fmt: skip
    assert to_early["error"] == "verdict_not_allowed"
    watch = _j(await tools.care_options_upsert(
        env.ctx, item={"external_id": "opt.study-a", "verdict": "watch"}, expected_version=1
    ))  # fmt: skip
    assert watch["option"]["verdict"] == "watch" and watch["option"]["version"] == 2


async def test_import_runs_then_options(env):
    assert _j(await tools.care_runs_import(env.ctx, items=[RUN], dry_run=False))["created"] == 1
    items = [OPTION, {**OPTION, "external_id": "opt.drug-c", "kind": "drug",
                      "phase_class": "registered", "verdict": "watch"}]  # fmt: skip
    assert _j(await tools.care_options_import(env.ctx, items=items))["would_create"] == len(items)
    assert _j(await tools.care_options_import(env.ctx, items=items, dry_run=False))["created"]
    bad = [{**OPTION, "external_id": "opt.x", "phase_class": "early"}]
    refused = _j(await tools.care_options_import(env.ctx, items=bad, dry_run=False))
    assert refused["error"] == "verdict_not_allowed" and refused["index"] == 0


def test_surfaces():
    for name in tools.CARE_READ_TOOLS | tools.CARE_WRITE_TOOLS:
        assert name in USER_TOOLS and USER_TOOL_TITLES[name]
    assert "care_options_summary" not in VIEWER_TOOLS  # caregiver's workspace
    assert tools.CARE_WRITE_TOOLS.isdisjoint(VIEWER_TOOLS)
