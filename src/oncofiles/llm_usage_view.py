"""The admin view of local-model usage (#1423): ``GET /api/admin/llm-usage``.

Reads the ``llm_usage_daily`` / ``llm_usage_system_daily`` rollups of the last
30 or 90 UTC days (plus today's counters not flushed yet, from memory) and
returns counts only: totals, a daily series grouped by caller, model or
patient, and one table per model, caller and patient. Patients are named by
display name and slug (admin only, as in the #709 adoption view); calls that
belong to no patient are one ``system`` row. Never a document, a text or an
address. The cloud line (``prompt_log``) is included only when cloud AI is
on or the window has rows. Every query runs one at a time.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from oncofiles import llm_usage
from oncofiles.constants import SYSTEM_NO_PATIENT

DAYS = (30, 90)
DEFAULT_DAYS = 30
GROUPS = ("caller", "model", "patient")
DEFAULT_GROUP = "caller"
# Series keys beyond this many (by tokens) are folded into "other" (keeps the
# stacked bars readable; the tables still list everything).
MAX_SERIES_KEYS = 8
SYSTEM_KEY = "system"
OTHER_KEY = "_other"


def clamp_days(raw) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_DAYS
    return n if n in DAYS else DEFAULT_DAYS


def clamp_group(raw) -> str:
    return raw if raw in GROUPS else DEFAULT_GROUP


def _empty() -> dict:
    return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0,
            "model_seconds": 0.0}  # fmt: skip


def _add(acc: dict, row: dict) -> None:
    acc["calls"] += int(row["call_count"] or 0)
    acc["prompt_tokens"] += int(row["prompt_tokens"] or 0)
    acc["completion_tokens"] += int(row["completion_tokens"] or 0)
    acc["reasoning_tokens"] += int(row["reasoning_tokens"] or 0)
    acc["model_seconds"] += float(row["model_seconds"] or 0.0)


def _tokens(acc: dict) -> int:
    return acc["prompt_tokens"] + acc["completion_tokens"]


def _rounded(acc: dict) -> dict:
    return {**acc, "model_seconds": round(acc["model_seconds"], 1)}


def _pending(since: str) -> list[dict]:
    """Counters still in memory (not flushed), without draining them."""
    with llm_usage._lock:
        snapshot = {k: list(v) for k, v in llm_usage._counts.items() if k[0] >= since}
    return [
        {"usage_date": k[0], "model_alias": k[1], "caller_code": k[2], "lane": k[3],
         "patient_id": None if k[4] == SYSTEM_NO_PATIENT else k[4], "call_count": v[0],
         "prompt_tokens": v[1], "completion_tokens": v[2], "reasoning_tokens": v[3],
         "model_seconds": v[4]}
        for k, v in snapshot.items()
    ]  # fmt: skip


async def _cloud(db, since_ts: str) -> dict:
    from oncofiles import config

    async with db.db.execute(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
        "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
        "COALESCE(SUM(estimated_cost_usd), 0.0) AS cost_usd FROM prompt_log "
        "WHERE created_at >= ?",
        (since_ts,),
    ) as cur:
        row = await cur.fetchone()
    calls = int(row["calls"] or 0) if row else 0
    enabled = bool(config.CLOUD_AI_ENABLED)
    return {
        "enabled": enabled,
        "show": enabled or calls > 0,
        "calls": calls,
        "input_tokens": int(row["input_tokens"] or 0) if row else 0,
        "output_tokens": int(row["output_tokens"] or 0) if row else 0,
        "cost_usd": round(float(row["cost_usd"] or 0.0), 4) if row else 0.0,
    }


def since_of(today: date, days: int) -> str:
    return (today - timedelta(days=days - 1)).isoformat()


async def overview(
    db, *, days: int = DEFAULT_DAYS, group: str = DEFAULT_GROUP, today: date | None = None
) -> dict:
    """The route's payload: the DB rows, the unflushed counters, the patient
    labels and the cloud line, one query at a time, then :func:`build`."""
    today = today or datetime.now(UTC).date()
    since = since_of(today, days)
    rows = await db.llm_usage_rows(since=since)
    rows += _pending(since)
    pids = sorted({r["patient_id"] for r in rows if r["patient_id"]})
    labels = await db.llm_usage_patient_labels(pids) if pids else {}
    cloud = await _cloud(db, f"{since}T00:00:00Z")
    return build(rows, labels, days=days, group=group, today=today, cloud=cloud)


def build(
    rows: list[dict], labels: dict[str, dict], *, days: int, group: str, today: date, cloud: dict
) -> dict:
    """Pure aggregation (also the demo twin's builder, invented rows).

    ``rows``: ``usage_date``, ``model_alias``, ``caller_code``, ``lane``,
    ``patient_id`` (None = system) and the counts; ``labels``: patient id ->
    ``{slug, display_name}``."""
    first = today - timedelta(days=days - 1)
    since = first.isoformat()
    rows = [r for r in rows if since <= r["usage_date"] <= today.isoformat()]

    def patient_key(pid: str | None) -> str:
        if not pid or pid not in labels:
            return SYSTEM_KEY
        return labels[pid]["slug"] or pid[:8]

    def key_of(row: dict) -> str:
        if group == "model":
            return row["model_alias"]
        if group == "patient":
            return patient_key(row["patient_id"])
        return row["caller_code"]

    totals = _empty()
    by_model: dict[str, dict] = {}
    by_caller: dict[str, dict] = {}
    by_patient: dict[str, dict] = {}
    by_lane: dict[str, dict] = {}
    per_key_day: dict[str, dict[str, dict]] = {}
    for r in rows:
        _add(totals, r)
        _add(by_model.setdefault(r["model_alias"], _empty()), r)
        _add(by_caller.setdefault(r["caller_code"], _empty()), r)
        _add(by_lane.setdefault(r["lane"], _empty()), r)
        _add(by_patient.setdefault(patient_key(r["patient_id"]), _empty()), r)
        _add(per_key_day.setdefault(key_of(r), {}).setdefault(r["usage_date"], _empty()), r)

    day_list = [(first + timedelta(days=i)).isoformat() for i in range(days)]
    ranked = sorted(per_key_day, key=lambda k: (-sum(_tokens(a) for a in per_key_day[k].values()),
                                                k))  # fmt: skip
    shown, folded = ranked[:MAX_SERIES_KEYS], ranked[MAX_SERIES_KEYS:]
    series_keys = shown + ([OTHER_KEY] if folded else [])

    def cell(keys: list[str], day: str) -> dict:
        acc = _empty()
        for k in keys:
            got = per_key_day[k].get(day)
            if got:
                for f in ("calls", "prompt_tokens", "completion_tokens", "reasoning_tokens"):
                    acc[f] += got[f]
                acc["model_seconds"] += got["model_seconds"]
        return acc

    series = {
        "days": day_list,
        "keys": series_keys,
        "tokens": {
            k: [_tokens(cell(folded if k == OTHER_KEY else [k], d)) for d in day_list]
            for k in series_keys
        },
        "calls": {
            k: [cell(folded if k == OTHER_KEY else [k], d)["calls"] for d in day_list]
            for k in series_keys
        },
    }

    def table(acc_by: dict[str, dict], name: str) -> list[dict]:
        out = [{name: k, **_rounded(v)} for k, v in acc_by.items()]
        out.sort(key=lambda x: (-(x["prompt_tokens"] + x["completion_tokens"]), -x["calls"],
                                str(x[name])))  # fmt: skip
        return out

    patients = []
    by_slug = {(v["slug"] or pid[:8]): (pid, v) for pid, v in labels.items()}
    for row in table(by_patient, "key"):
        key = row.pop("key")
        if key == SYSTEM_KEY:
            patients.append({"system": True, "slug": None, "display_name": None, **row})
        else:
            _, v = by_slug.get(key, (None, {"slug": key, "display_name": None}))
            patients.append(
                {"system": False, "slug": v["slug"], "display_name": v["display_name"], **row}
            )

    return {
        "days": days,
        "group": group,
        "since": since,
        "until": today.isoformat(),
        "totals": _rounded(totals),
        "series": series,
        "by_model": table(by_model, "model_alias"),
        "by_caller": table(by_caller, "caller_code"),
        "by_lane": table(by_lane, "lane"),
        "by_patient": patients,
        "cloud": cloud,
    }
