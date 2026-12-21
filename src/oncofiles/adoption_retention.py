"""The #709 adoption retention as a lifespan loop (the #999 / #1022 pattern).

Maintainer decision 2026-12-04 (#709): raw ``activity_log`` rows are deleted
180 days after they were written, and the daily usage rollups
(``usage_daily``) after 13 months; since #1423 also the local-model usage
rollups (``llm_usage_daily``, ``llm_usage_system_daily``) after 13 months.
All are hard deletes in chunks of at most
``adoption_sql.CHUNK_ROWS`` rows, committed per chunk; predicates and
statements: ``oncofiles.adoption_sql`` (shared with ``job_dryrun
adoption_retention``). Nothing else is touched: no document, fact or patient
row. Side effect, accepted: the trial funnel's ``first_mcp_call`` and the
adoption funnel's first OAuth / chat instants read the retained log only.

**Ships off.** ``ADOPTION_RETENTION_MODE`` (runtime env) = ``off`` (default;
the loop runs and touches nothing) | ``report`` (counts what each step WOULD
delete, writes nothing) | ``on`` (deletes). An unknown value is ``off`` plus
one warning. ``on`` after a ``job_dryrun adoption_retention`` count on a
snapshot copy and the RUNBOOK lifecycle row.

Once per UTC day at ``SLOT_HOUR_UTC``:``SLOT_MINUTE_UTC`` (04:55 UTC, after
the chat history retention), under ``_sync_semaphore``, in the
``local_only_task`` zone ``adoption_retention``, through
``oncofiles.interval_job.DailyJob``. Telemetry on operator
``/readiness.jobs.adoption_retention`` (``mode``, counts, ``last_deleted`` =
activity rows deleted by the last run) and in the admin job list; never
``/health``. Logs carry counts only.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime

from oncofiles import adoption_sql as q
from oncofiles.interval_job import DailyJob

logger = logging.getLogger(__name__)

JOB_ID = "adoption_retention"
# 04:55 UTC = 05:55 / 06:55 Bratislava: after the chat history retention (04:45).
SLOT_HOUR_UTC = 4
SLOT_MINUTE_UTC = 55

MODE_ENV = "ADOPTION_RETENTION_MODE"
MODES = ("off", "report", "on")
DEFAULT_MODE = "off"
_warned: set[str] = set()


def retention_mode() -> str:
    """``ADOPTION_RETENTION_MODE``; missing → off, unknown → off + one warning."""
    raw = os.environ.get(MODE_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_MODE
    if raw not in MODES:
        if raw not in _warned:
            _warned.add(raw)
            logger.warning("%s: unknown value, treated as off", MODE_ENV)
        return DEFAULT_MODE
    return raw


def summarize(c: dict[str, int]) -> dict[str, int]:
    """Named totals of one pass (counts only)."""
    return {
        "activity_deleted": c.get("activity_deleted", 0),
        "usage_deleted": c.get("usage_deleted", 0),
        "llm_usage_deleted": c.get("llm_usage_deleted", 0),
        "would_delete_activity": c.get("would_delete_activity", 0),
        "would_delete_usage": c.get("would_delete_usage", 0),
        "would_delete_llm_usage": c.get("would_delete_llm_usage", 0)
        + c.get("would_delete_llm_usage_system", 0),
        "would_delete_discovery": c.get("would_delete_discovery", 0),  # #1556
    }


class AdoptionRetentionJob(DailyJob):
    """The daily job plus its mode in ``status``."""

    def status(self) -> dict:
        out = super().status()
        out["mode"] = retention_mode()
        return out


ADOPTION_RETENTION = AdoptionRetentionJob(
    JOB_ID, SLOT_HOUR_UTC, SLOT_MINUTE_UTC, summarize=summarize, deleted_key="activity_deleted"
)
JOBS = {JOB_ID: ADOPTION_RETENTION}


async def adoption_retention_iteration(
    db, semaphore: asyncio.Semaphore, *, now: datetime | None = None
) -> dict[str, int]:
    """One pass in the current mode; returns counts only, logs counts only."""
    mode = retention_mode()
    if mode == "off":
        return {"mode_off": 1}
    now = now or datetime.now(UTC)
    act_cut, use_cut = q.activity_cutoff(now), q.usage_cutoff(now)
    async with semaphore:
        if mode == "report":
            counts = await db.count_adoption_retention(
                activity_cutoff=act_cut, usage_cutoff=use_cut
            )
            logger.info(
                "Adoption retention (report): would delete %d activity rows, %d usage rows",
                counts["would_delete_activity"],
                counts["would_delete_usage"],
            )
            return {"mode_report": 1, **counts}
        activity = await db.delete_expired_activity_log(activity_cutoff=act_cut)
        usage = await db.delete_expired_usage_daily(usage_cutoff=use_cut)
        llm = await db.delete_expired_llm_usage(usage_cutoff=use_cut)  # #1423
    logger.info(
        "Adoption retention: deleted %d activity rows, %d usage rows, %d llm usage rows",
        activity,
        usage,
        llm,
    )
    return {
        "mode_on": 1,
        "activity_deleted": activity,
        "usage_deleted": usage,
        "llm_usage_deleted": llm,
    }


async def adoption_retention_loop(
    db, semaphore: asyncio.Semaphore, *, grace_s: float | None = None
) -> None:
    await ADOPTION_RETENTION.loop(
        lambda: adoption_retention_iteration(db, semaphore), grace_s=grace_s
    )


def _reset_for_tests() -> None:
    ADOPTION_RETENTION.reset()
    _warned.clear()
