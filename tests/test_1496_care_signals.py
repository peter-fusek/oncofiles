"""Care workspace, area four: signals and watched sources (#1496).

Locks: a signal's source resolved within this patient, the verdict values
(fits | does_not_fit | archived, archived with a reason), the summary grouped
by verdict with the sources, all-or-nothing import and the surfaces.
Everything is invented.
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


SOURCE = {"external_id": "src.registry", "name": "Vymyslený register štúdií",
          "url": "https://example.test/registry", "last_checked": "2028-04-02"}  # fmt: skip
SIGNAL = {"external_id": "sig.update-1", "title": "Nová ramena štúdie A",
          "signal_date": "2028-04-01", "source": "src.registry", "verdict": "fits",
          "verdict_reason": "Otvára rameno pre KRAS.", "url": "https://example.test/a"}  # fmt: skip


async def test_signal_with_its_source_and_the_summary(env):
    assert _j(await tools.care_sources_upsert(env.ctx, item=SOURCE))["created"]
    made = _j(await tools.care_signals_upsert(env.ctx, item=SIGNAL))
    assert made["created"] and made["signal"]["source"] == "src.registry"
    summary = _j(await tools.care_signals_summary(env.ctx))
    assert [s["external_id"] for s in summary["signals"]["fits"]] == ["sig.update-1"]
    assert summary["sources"][0]["external_id"] == "src.registry"


async def test_unknown_source_and_bad_verdict(env):
    assert _j(await tools.care_signals_upsert(env.ctx, item=SIGNAL)) == {
        "error": "not_found",
        "field": "source",
    }
    plain = {k: v for k, v in SIGNAL.items() if k != "source"}
    bad = _j(await tools.care_signals_upsert(env.ctx, item={**plain, "verdict": "maybe"}))
    assert bad["error"] == "invalid_value" and bad["field"] == "verdict"
    no_title = _j(await tools.care_signals_upsert(env.ctx, item={**plain, "title": None}))
    assert no_title == {"error": "missing_field", "field": "title"}


async def test_archive_and_import(env):
    _j(await tools.care_sources_import(env.ctx, items=[SOURCE], dry_run=False))
    items = [SIGNAL, {**SIGNAL, "external_id": "sig.other-2", "verdict": "does_not_fit"}]
    assert _j(await tools.care_signals_import(env.ctx, items=items, dry_run=False))["created"]
    gone = _j(await tools.care_signals_upsert(
        env.ctx, expected_version=1,
        item={"external_id": "sig.other-2", "verdict": "archived", "archive_reason": "staré"},
    ))  # fmt: skip
    assert gone["signal"]["verdict"] == "archived"
    assert _j(await tools.care_signals_summary(env.ctx))["count"] == 1
    assert _j(await tools.care_signals_summary(env.ctx, include_archived=True))["count"] == 2


def test_surfaces():
    for name in ("care_signals_summary", "care_signals_upsert", "care_signals_import",
                 "care_sources_upsert", "care_sources_import"):  # fmt: skip
        assert name in USER_TOOLS and USER_TOOL_TITLES[name]
        assert name not in VIEWER_TOOLS
