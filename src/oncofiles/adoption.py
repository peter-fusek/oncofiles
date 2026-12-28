"""#709 admin adoption view: who uses Oncofiles, through which channel (counts only).

``overview(db, weeks=8)`` builds the payload of ``GET /api/admin/adoption``
(admin only, ``server._require_admin``) and of the weekly digest
(``adoption_digest``). Per active patient (display name and slug, shown to
admins only by maintainer decision 2026-12-04; created_at, patient type,
trial flag):

* ``weekly_active_days``: distinct UTC days per ISO week with a person's
  activity (MCP call, chat turn, or a ``usage_daily`` counter), oldest first;
* ``mcp_by_client``: people's MCP calls by ``client_kind`` (operator traffic
  and the poll tools of ``adoption_sql.POLL_TOOLS`` excluded);
* ``chat_by_result``: chat turns by ``result`` (the scorecard excluded);
* ``usage``: ``usage_daily`` signals summed over the window;
* ``funnel``: created → Drive connected → first document → first OAuth MCP
  call → first chat turn → active in week 2 (true / false, or null while the
  second week is not over).

Totals: WAU / MAU (distinct keyed caller hashes of OAuth MCP calls, dashboard
chat turns and dashboard sign-ins), the top ten user tools and the error rate
of people's MCP calls. All queries run one after another and are bounded by
the window (the funnel's first instants read the whole retained log).
Never a document, a filename, a value or an address.

``week(db, now=)`` is the input of the weekly digest: the last FINISHED week
(Monday to Sunday) next to the week before it, counts only.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta

from oncofiles import adoption_sql as q

WEEKS_DEFAULT = 8
WEEKS_MAX = 26
TOP_TOOLS = 10


def clamp_weeks(raw) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return WEEKS_DEFAULT
    return max(1, min(WEEKS_MAX, n))


def week_key(day: date) -> str:
    y, w, _ = day.isocalendar()
    return f"{y}-W{w:02d}"


def week_keys(today: date, weeks: int) -> list[str]:
    monday = today - timedelta(days=today.weekday())
    return [week_key(monday - timedelta(weeks=i)) for i in range(weeks - 1, -1, -1)]


def _day(raw: str) -> date | None:
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _patient_type(pid: str) -> str:
    try:
        from oncofiles.patient_context import get_context

        return str(get_context(pid).get("patient_type") or "oncology")
    except Exception:  # noqa: BLE001 - an unknown context is the default type
        return "oncology"


async def overview(db, *, weeks: int = WEEKS_DEFAULT, now: datetime | None = None) -> dict:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    today = now.date()
    keys = week_keys(today, weeks)
    since_day = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    since = since_day.isoformat() + "T00:00:00Z"

    # sequential: one DB connection
    patients = await db.adoption_patients()
    mcp = await db.adoption_mcp_rows(since=since)
    chat = await db.adoption_chat_rows(since=since)
    usage_rows = await db.usage_daily_rows(since=since_day.isoformat())
    funnel_rows = await db.adoption_funnel_rows()
    week2 = await db.adoption_week2_active()
    wau = await db.adoption_distinct_callers(since=q.ts(now - timedelta(days=7)))
    mau = await db.adoption_distinct_callers(since=q.ts(now - timedelta(days=30)))

    active: dict[str, set[date]] = defaultdict(set)
    by_client: dict[str, Counter] = defaultdict(Counter)
    by_result: dict[str, Counter] = defaultdict(Counter)
    usage: dict[str, Counter] = defaultdict(Counter)
    tools: Counter = Counter()
    calls = errors = 0
    for r in mcp:
        pid, n = r["patient_id"], int(r["n"])
        d = _day(r["day"])
        if d:
            active[pid].add(d)
        by_client[pid][r["client_kind"] or "other"] += n
        tools[r["tool_name"]] += n
        calls += n
        errors += n if r["status"] == "error" else 0
    for r in chat:
        pid, n = r["patient_id"], int(r["n"])
        d = _day(r["day"])
        if d:
            active[pid].add(d)
        by_result[pid][r["result"] or "unknown"] += n
    for r in usage_rows:
        pid = r["patient_id"]
        d = _day(r["usage_date"])
        if d:
            active[pid].add(d)
        usage[pid][r["signal"]] += int(r["event_count"])

    out_patients = []
    for p in patients:
        pid = p["patient_id"]
        weekly = Counter(week_key(d) for d in active.get(pid, ()))
        f = funnel_rows.get(pid, {})
        created = p.get("created_at")
        created_day = _day(created) if created else None
        if pid in week2:
            w2 = True
        elif created_day and today >= created_day + timedelta(days=14):
            w2 = False
        else:
            w2 = None
        out_patients.append(
            {
                "patient_id": pid,
                "slug": p.get("slug") or "",
                "display_name": p.get("display_name") or "",
                "created_at": created,
                "patient_type": _patient_type(pid),
                "trial": bool(p.get("trial")),
                "weekly_active_days": [weekly.get(k, 0) for k in keys],
                "mcp_by_client": dict(sorted(by_client.get(pid, Counter()).items())),
                "chat_by_result": dict(sorted(by_result.get(pid, Counter()).items())),
                "usage": dict(sorted(usage.get(pid, Counter()).items())),
                "funnel": {
                    "created_at": created,
                    "drive_connected_at": f.get("drive_connected_at"),
                    "first_document_at": f.get("first_document_at"),
                    "first_oauth_mcp_at": f.get("first_oauth_mcp_at"),
                    "first_chat_at": f.get("first_chat_at"),
                    "active_week2": w2,
                },
            }
        )
    return {
        "generated_at": q.ts(now),
        "weeks": keys,
        "since": since_day.isoformat(),
        "poll_tools_excluded": list(q.POLL_TOOLS),
        "people_auth_methods": list(q.PEOPLE_AUTH_METHODS),
        "patients": out_patients,
        "totals": {
            "wau": wau,
            "mau": mau,
            "mcp_calls": calls,
            "mcp_errors": errors,
            "error_rate": round(errors / calls, 4) if calls else None,
            "top_tools": [{"tool": t, "calls": n} for t, n in tools.most_common(TOP_TOOLS)],
            "chat_turns": sum(sum(c.values()) for c in by_result.values()),
            "active_patients_this_week": sum(
                1 for p in out_patients if p["weekly_active_days"] and p["weekly_active_days"][-1]
            ),
        },
    }


def last_week(day: date) -> tuple[date, date]:
    """Monday and Sunday of the last finished week before ``day``'s own week."""
    monday = day - timedelta(days=day.weekday() + 7)
    return monday, monday + timedelta(days=6)


def _held_in_inbox(pid: str) -> int:
    """Inbox files held for a person, from the in-memory probe snapshot (0 when
    unknown)."""
    from oncofiles.tools.curated import inbox_snapshot

    return sum(1 for e in inbox_snapshot(pid) if e.get("review"))


async def week(db, *, now: datetime | None = None, day: date | None = None) -> dict:
    """The last finished week before ``day`` (default: today in UTC), with the
    week before it for comparison. Days are UTC days, as everywhere in #709."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    first, last = last_week(day or now.date())
    end = last + timedelta(days=1)
    before = first - timedelta(days=7)

    def at(d: date) -> str:
        return d.isoformat() + "T00:00:00Z"

    # sequential: one DB connection
    patients = await db.adoption_patients()
    mcp = await db.adoption_mcp_rows(since=at(before))
    chat = await db.adoption_chat_rows(since=at(before))
    usage_rows = await db.usage_daily_rows(since=before.isoformat())
    docs = await db.adoption_new_documents(since=first.isoformat(), until=end.isoformat())
    docs_before = await db.adoption_new_documents(since=before.isoformat(), until=first.isoformat())
    people = await db.adoption_distinct_callers(since=at(first), until=at(end))
    people_before = await db.adoption_distinct_callers(since=at(before), until=at(first))
    people_30d = await db.adoption_distinct_callers(
        since=at(end - timedelta(days=30)), until=at(end)
    )

    now_c: Counter = Counter()
    before_c: Counter = Counter()
    per: dict[str, Counter] = defaultdict(Counter)
    active: dict[str, set[date]] = defaultdict(set)

    def add(pid: str, d: date | None, key: str, n: int) -> bool:
        """Count one row in its week; True when it belongs to the reported week."""
        if d is None or not before <= d < end:
            return False
        if d < first:
            before_c[key] += n
            return False
        now_c[key] += n
        per[pid][key] += n
        active[pid].add(d)
        return True

    for r in mcp:
        n = int(r["n"])
        if add(r["patient_id"], _day(r["day"]), "ai_calls", n) and r["status"] == "error":
            now_c["ai_errors"] += n
    for r in chat:
        n = int(r["n"])
        if add(r["patient_id"], _day(r["day"]), "chat_turns", n) and r["result"] == "error":
            now_c["chat_errors"] += n
    for r in usage_rows:
        key = "web_visits" if r["signal"] == "session" else "other_use"
        add(r["patient_id"], _day(r["usage_date"]), key, int(r["event_count"]))

    out = []
    for p in patients:
        pid = p["patient_id"]
        c = per.get(pid, Counter())
        review = await db.count_curated_review_rows(patient_id=pid) + _held_in_inbox(pid)
        out.append(
            {
                "slug": p.get("slug") or "",
                "display_name": p.get("display_name") or "",
                "trial": bool(p.get("trial")),
                "is_new": first <= (_day(p.get("created_at") or "") or date.min) < end,
                "active_days": len(active.get(pid, ())),
                "ai_calls": c["ai_calls"],
                "chat_turns": c["chat_turns"],
                "web_visits": c["web_visits"],
                "review": review,
            }
        )
    return {
        "first": first,
        "last": last,
        "people": people,
        "people_before": people_before,
        "people_30d": people_30d,
        "ai_calls": now_c["ai_calls"],
        "ai_calls_before": before_c["ai_calls"],
        "ai_errors": now_c["ai_errors"],
        "chat_turns": now_c["chat_turns"],
        "chat_turns_before": before_c["chat_turns"],
        "chat_errors": now_c["chat_errors"],
        "documents": sum(docs.values()),
        "documents_before": sum(docs_before.values()),
        "patients": out,
    }
