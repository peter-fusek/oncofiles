"""Startup check of the configured model ids + gateway refusal counters (#1203).

Incident 2026-12-06: ``LOCAL_LLM_MODEL`` named an LM Studio id instead of the
LiteLLM alias, and every app LLM call got HTTP 403 until a manual rollback.

``check()`` reads the LiteLLM model list once (``llm.allowed_models``: one GET
of ``{LOCAL_LLM_BASE_URL}/models`` with ``LOCAL_LLM_API_KEY``, the same #925
host check as ``llm.chat`` BEFORE anything is sent, a short timeout, no retry;
never a completion) and compares every configured model id with it:
``LOCAL_LLM_MODEL``, each ``LOCAL_LLM_MODEL_<TASK>`` (``llm.TASK_ENV``) and
each alias named in ``LLM_MODEL_SLOTS``. The result stays in memory:

- ``ok``: every configured id is listed;
- ``model_unknown``: ``missing`` = the env names whose id is not listed
  (``LLM_MODEL_SLOTS[<alias>]`` for a slots entry) and ``missing_ids`` = those
  ids (config values, not secrets); one ERROR log line;
- ``unchecked``: the list could not be read, ``code`` = ``unreachable`` |
  ``http_<status>`` | ``bad_payload`` | ``host_refused`` | ``not_configured``
  (no base URL or no model id) | ``error``.

Startup is never refused (the app serves much more than the model), and the
check never changes routing (#1162 keeps its own validation).

An ``unchecked`` result whose code may pass (every code but ``not_configured``
and ``host_refused``, which only an env change fixes) is checked again after
``RECHECK_DELAYS_S``, then every ``RECHECK_INTERVAL_S``, until the result is
``ok`` or ``model_unknown`` (#1535: a container that starts while the gateway
restarts must not report ``unreachable`` until its next restart). ``attempts``
counts the checks run since startup.

``note_gateway_refusal`` counts HTTP 400 (not a context overflow) / 401 / 403
/ 404 answers of the gateway per ``llm.CALLERS`` code (``llm.chat`` calls it;
the request body is unchanged). Both are served on operator ``/readiness``
(``llm_config``, ``llm_gateway_refusals``), never on ``/health``. Codes, env
names, config ids and counts only; never the key, the URL or any content.

No module-level import of ``curated.llm`` (it imports this module).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

CHECK_TIMEOUT_S = 5.0
STARTUP_DELAY_S = 5.0
RECHECK_DELAYS_S = (30.0, 60.0, 120.0, 300.0)
RECHECK_INTERVAL_S = 900.0
FINAL_CODES = frozenset({"not_configured", "host_refused"})
SLOTS_ENV_PREFIX = "LLM_MODEL_SLOTS"

_LOCK = threading.Lock()
_STATE: dict = {"state": "pending", "checked_at": None}
_REFUSALS: dict[str, dict[str, int]] = {}  # caller code -> {status: count}


def configured_ids() -> list[tuple[str, str]]:
    """(env name, model id) of every configured model id, in a fixed order:
    ``LOCAL_LLM_MODEL``, the per-task envs, then the ``LLM_MODEL_SLOTS``
    aliases. Empty envs are left out; a slots alias is named
    ``LLM_MODEL_SLOTS[<alias>]``."""
    from oncofiles import config
    from oncofiles.curated import llm, llm_lanes

    out: list[tuple[str, str]] = []
    base = str(config.LOCAL_LLM_MODEL or "").strip()
    if base:
        out.append(("LOCAL_LLM_MODEL", base))
    for task in llm.TASKS:
        env = llm.TASK_ENV[task]
        value = str(getattr(config, env, "") or "").strip()
        if value:
            out.append((env, value))
    for alias in sorted(llm_lanes.model_slots()):
        out.append((f"{SLOTS_ENV_PREFIX}[{alias[:64]}]", alias))
    return out


def _record(result: dict) -> dict:
    result = {**result, "checked_at": datetime.now(UTC).isoformat(timespec="seconds")}
    with _LOCK:
        _STATE.clear()
        _STATE.update(result)
    return dict(result)


def check(*, client=None, timeout: float = CHECK_TIMEOUT_S) -> dict:
    """Run the check once (blocking; also the manual re-check) and record the
    result. Never raises."""
    from oncofiles import config
    from oncofiles.curated import llm

    try:
        ids = configured_ids()
        if not config.LOCAL_LLM_BASE_URL or not ids:
            return _record({"state": "unchecked", "code": "not_configured"})
        try:
            listed = llm.allowed_models(client=client, timeout=timeout)
        except llm.LocalLLMHostRefusedError:
            return _record({"state": "unchecked", "code": "host_refused"})
        except llm.LocalLLMError as exc:
            code = getattr(exc, "code", None) or "error"
            logger.warning("llm config check (#1203): model list unavailable (%s)", code)
            return _record({"state": "unchecked", "code": code})
        missing = [(env, mid) for env, mid in ids if mid not in listed]
        if not missing:
            logger.info("llm config check (#1203): ok (%d configured ids)", len(ids))
            return _record({"state": "ok", "configured": len(ids)})
        logger.error(
            "llm config check (#1203): model_unknown: %s not in the gateway model list",
            ", ".join(f"{env}={llm._log_model(mid)}" for env, mid in missing),
        )
        return _record(
            {
                "state": "model_unknown",
                "configured": len(ids),
                "missing": [env for env, _ in missing],
                "missing_ids": [llm._log_model(mid) for _, mid in missing],
            }
        )
    except Exception as exc:  # never let a check break startup
        logger.warning("llm config check (#1203): failed (%s)", type(exc).__name__)
        return _record({"state": "unchecked", "code": "error"})


def needs_recheck(result: dict) -> bool:
    """True for an ``unchecked`` result that a later check may turn into a
    real answer (a gateway down or restarting, a bad answer)."""
    return result.get("state") == "unchecked" and result.get("code") not in FINAL_CODES


async def check_at_startup(
    delay: float = STARTUP_DELAY_S,
    recheck_delays: tuple[float, ...] = RECHECK_DELAYS_S,
    recheck_interval: float = RECHECK_INTERVAL_S,
) -> dict:
    """The lifespan's background check: waits ``delay`` seconds, then
    ``check`` in a worker thread; a transient ``unchecked`` result is checked
    again (``recheck_delays``, then every ``recheck_interval``) until it is
    final. Never blocks startup; cancelled with the lifespan."""
    if delay:
        await asyncio.sleep(delay)
    attempts = 0
    waits = iter(recheck_delays)
    while True:
        result = await asyncio.to_thread(check)
        attempts += 1
        with _LOCK:
            _STATE["attempts"] = attempts
        result = {**result, "attempts": attempts}
        if not needs_recheck(result):
            return result
        await asyncio.sleep(next(waits, recheck_interval))


def status() -> dict:
    """The last result (``state`` pending | ok | model_unknown | unchecked)."""
    with _LOCK:
        return dict(_STATE)


def note_gateway_refusal(caller: str, status_code: int) -> None:
    """Count one refused gateway answer for ``caller`` (an ``llm.CALLERS``
    code, already resolved by ``llm.chat``)."""
    key = str(int(status_code))
    with _LOCK:
        per = _REFUSALS.setdefault(caller, {})
        per[key] = per.get(key, 0) + 1


def gateway_refusals() -> dict:
    """``{"total": n, "by_caller": {code: {status: count}}}``."""
    with _LOCK:
        by_caller = {c: dict(v) for c, v in sorted(_REFUSALS.items())}
    return {"total": sum(sum(v.values()) for v in by_caller.values()), "by_caller": by_caller}


def _reset_for_tests() -> None:
    with _LOCK:
        _STATE.clear()
        _STATE.update({"state": "pending", "checked_at": None})
        _REFUSALS.clear()
