"""Apple Health import (#1305, epic #762): the first device connector.

Two ways in, both written through ``device_store.store`` (#1304), never to
Drive and never as a ``documents`` row:

1. **Push from the phone** (``POST /ingest/apple-health``): the REST JSON of
   the Health Auto Export app's automation. Documented shape (vendor help
   centre, "Export format" / "Health metrics"): ``{"data": {"metrics":
   [{"name", "units", "data": [...]}, ...], "workouts": [...], ...}}``, dates
   ``"yyyy-MM-dd HH:mm:ss Z"`` (e.g. ``2027-02-06 14:30:00 +0100``). Only the
   metric shapes the vendor documents are mapped (``PUSH_METRICS``):
   ``step_count`` (``qty``, ``count``), ``active_energy`` (``qty``, kcal / kJ),
   ``blood_pressure`` (``systolic`` / ``diastolic``, mmHg) and
   ``sleep_analysis`` (summarized: ``totalSleep`` / ``asleep`` / ``core`` +
   ``deep`` + ``rem``; unaggregated: ``qty`` + ``value`` stage + ``end``,
   units ``hr``). Every other metric (also ``heart_rate``, which is not the
   resting rate) is counted as ``unsupported_metrics`` and ignored, never an
   error. Weight, temperature, resting heart rate, HRV and oxygen saturation
   come from the export upload until their push names are confirmed on a
   real payload (adding them is a data change in ``PUSH_METRICS``).
2. **Upload of the Apple Health export** (``export.zip`` / ``export.xml``):
   streamed through expat with element handlers only (no tree is built, so
   memory stays bounded by the per-day accumulators, never by the file), the
   DTD may not declare entities, the zip member is size- and ratio-checked.
   Only the HealthKit types of ``XML_TYPES`` are read, aggregated per day
   (points for weight, blood pressure and temperature).

Per patient (``device_source_settings``): the source on / off and the metric
selection (``GROUPS``). Disconnect = every token revoked + source off; the
stored measurements stay (deletion on request, #856).

The ingest token (``ah_`` + 43 urlsafe characters) is NOT the MCP patient
token: only a keyed HMAC is stored (``secrets_keys.device_ingest_token_key``,
from the mandatory ``HOLDING_STORE_SECRET``), it is shown once, one live token
per patient (a new one revokes the previous). Payloads are never stored and
never logged: logs and answers carry counts and codes only.
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import hmac
import json
import logging
import re
import secrets
import struct
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

SOURCE = "apple_health"
TOKEN_PREFIX = "ah_"
_TOKEN_RE = re.compile(r"^ah_[A-Za-z0-9_-]{43}$")
DEVICE = {"kind": "health_app", "name": "Apple Health"}

# selection key → the fact codes it covers (device_store.METRICS)
GROUPS: dict[str, tuple[str, ...]] = {
    "weight": ("WEIGHT",),
    "blood_pressure": ("BP_SYS", "BP_DIA"),
    "temperature": ("TEMP",),
    "resting_heart_rate": ("HR_REST",),
    "hrv": ("HRV",),
    "oxygen_saturation": ("SPO2",),
    "steps": ("STEPS",),
    "active_energy": ("ACTIVE_ENERGY",),
    "sleep": ("SLEEP_DURATION",),
}
DEFAULT_GROUPS = tuple(GROUPS)

MAX_CREATES_PER_DAY = 10
PUSH_MAX_BODY_BYTES = 10 * 1024 * 1024  # = the ingest class cap of the rate limiter
PUSH_MAX_POINTS = 200_000  # data points read from one push; the rest counted
UPLOAD_MAX_BYTES = 512 * 1024 * 1024  # = the device import cap of the rate limiter
XML_MAX_BYTES = 4 * 1024 * 1024 * 1024  # decompressed export.xml
ZIP_MAX_RATIO = 100  # declared decompressed / compressed size of the member
ZIP_MAX_MEMBERS = 200_000
# bytes of the zip central directory read before zipfile builds one ZipInfo
# per record (checked first, so a huge directory never reaches the heap)
ZIP_MAX_CENTRAL_DIR_BYTES = 32 * 1024 * 1024
MAX_DAY_KEYS = 50_000  # (code, day) accumulators held while parsing
MAX_POINT_ITEMS = 100_000
MAX_SOURCES_PER_DAY = 20
MAX_SOURCE_SLOTS = 200_000  # (day, source) totals across the whole export
MAX_SOURCE_NAMES = 1_000  # distinct source names interned per export
SOURCE_NAME_MAX_CHARS = 100  # a longer sourceName is cut before it becomes a key
MAX_SLEEP_INTERVALS_PER_DAY = 2_000  # disjoint intervals kept per day (merged on arrival)
MAX_SLEEP_INTERVALS = 200_000  # disjoint sleep intervals across the whole export
# a record dated outside [EARLIEST_RECORD, now + LATEST_SKEW] is refused
EARLIEST_RECORD = datetime(1990, 1, 1, tzinfo=UTC)
LATEST_SKEW = timedelta(days=1)
CHUNK = 64 * 1024

# Export upload fairness (security review): reads never hold the shared lock
IMPORT_READ_SLOTS = 2  # uploads read at once (one per patient)
IMPORT_READ_DEADLINE_S = 900.0  # a whole upload must arrive within this
IMPORT_LOCK_WAIT_S = 5.0  # wait for the parse + store lock, then busy

_import_reading: set[str] = set()
_import_lock: tuple[object, asyncio.Lock] | None = None


def claim_import_slot(patient_id: str) -> bool:
    """One of ``IMPORT_READ_SLOTS`` read slots, never two for one patient."""
    if patient_id in _import_reading or len(_import_reading) >= IMPORT_READ_SLOTS:
        return False
    _import_reading.add(patient_id)
    return True


def release_import_slot(patient_id: str) -> None:
    _import_reading.discard(patient_id)


def import_lock() -> asyncio.Lock:
    """The process-wide parse + store lock (one per running event loop)."""
    global _import_lock
    loop = asyncio.get_running_loop()
    if _import_lock is None or _import_lock[0] is not loop:
        _import_lock = (loop, asyncio.Lock())
    return _import_lock[1]


TMP_DIR_NAME = "tmp-ingest"
_BACKGROUND: set[asyncio.Task] = set()
# patient id → (import_uuid, task) of the import running for that patient
_RUNNING: dict[str, tuple[str, asyncio.Task]] = {}


def tmp_dir():
    """``<DATA_DIR>/tmp-ingest`` (0700), created on demand. Uploads land here
    ONLY as anonymous ``tempfile.TemporaryFile`` objects: unlinked when they
    are created, so nothing is ever visible on disk, nothing reaches a backup
    and nothing needs a sweep or a delete call (#734 unchanged). On the data
    volume, never in the container's /tmp (memory-backed, infra review)."""
    import os
    from pathlib import Path

    from oncofiles import config

    path = Path(config.DATA_DIR) / TMP_DIR_NAME
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def new_import_file():
    import tempfile

    from oncofiles.disk_space import ensure_free

    path = tmp_dir()
    ensure_free(path)  # security review 2026-12-15: never fill the DB's volume
    return tempfile.TemporaryFile(dir=path)


def new_import_ref() -> str:
    """An opaque id for one export import (32 hex characters)."""
    return secrets.token_hex(16)


async def mark_interrupted(db) -> int:
    """At startup: an import still ``running`` was cut by the restart; the
    caregiver uploads again."""
    n = await db.mark_interrupted_device_imports(now=_iso(_now()))
    if n:
        logger.warning("apple_health: marked %d import(s) interrupted by the restart", n)
    return n


class _Handover:
    """The temp file and the held parse + store lock of one background import.

    Released exactly once, by whichever runs first: the coroutine's own
    ``finally`` or the task's done-callback. A task cancelled before its first
    step never runs the coroutine body (so never its ``finally``); without the
    callback the process-wide lock would stay held until a restart."""

    __slots__ = ("fh", "lock", "started", "released")

    def __init__(self, fh, lock) -> None:
        self.fh = fh
        self.lock = lock
        self.started = False
        self.released = False

    def close_file(self) -> None:
        try:
            self.fh.close()
        except Exception as exc:  # noqa: BLE001 - a close never raises out
            logger.warning("apple_health: temp file close failed (%s)", type(exc).__name__)

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        self.close_file()
        self.lock.release()


async def _finish_unstarted(db, *, patient_id: str, import_uuid: str) -> None:
    """The import row of a task cancelled before it ran: ``interrupted``."""
    try:
        await db.finish_device_import(
            patient_id=patient_id, source=SOURCE, import_uuid=import_uuid,
            state="interrupted", code="cancelled", now=_iso(_now()),
        )  # fmt: skip
    except Exception as exc:  # noqa: BLE001
        logger.warning("apple_health: import state write failed (%s)", type(exc).__name__)


def start_background_import(db, *, patient_id: str, import_uuid: str, fh, codes, lock) -> None:
    """Run parse + store after the 202. ``fh`` (the anonymous temp file) and
    the already-held ``lock`` move into the task, which closes and releases
    them when it ends, whatever happens (also when it is cancelled before its
    first step: the done-callback does it then)."""
    handover = _Handover(fh, lock)
    task = asyncio.create_task(
        _run_import(
            db, patient_id=patient_id, import_uuid=import_uuid, codes=codes, handover=handover
        )
    )
    _BACKGROUND.add(task)
    _RUNNING[patient_id] = (import_uuid, task)

    def _done(t: asyncio.Task) -> None:
        _BACKGROUND.discard(t)
        if _RUNNING.get(patient_id, (None, None))[1] is t:
            _RUNNING.pop(patient_id, None)
        started = handover.started
        handover.release()  # idempotent: a no-op after the coroutine's finally
        if not started:
            # cancelled before the body ran: record it on the event loop (the
            # callback runs there); one awaited write, never concurrent
            _count("imports_cancelled_before_start")
            follow = asyncio.get_running_loop().create_task(
                _finish_unstarted(db, patient_id=patient_id, import_uuid=import_uuid)
            )
            _BACKGROUND.add(follow)
            follow.add_done_callback(_BACKGROUND.discard)

    task.add_done_callback(_done)


async def cancel_import(patient_id: str, *, wait_s: float = 5.0) -> bool:
    """Cancel this patient's running import task (disconnect, switching the
    source off, erasure) and wait briefly for it to end; the task records
    ``interrupted`` / ``cancelled`` itself and stores nothing after this."""
    entry = _RUNNING.get(patient_id)
    if entry is None:
        return False
    task = entry[1]
    if task.done() or task is asyncio.current_task():
        return False
    task.cancel()
    await asyncio.wait({task}, timeout=wait_s)
    _count("imports_cancelled")
    return True


async def _still_allowed(db, *, patient_id: str, import_uuid: str) -> frozenset[str] | None:
    """Re-check after the parse, before any write: the feature is on, the
    patient is active (an erased patient has no row), the source is still on,
    the settings row still names THIS running import. Returns the codes
    selected NOW, or None (store nothing)."""
    if not available():
        return None
    if not await db.device_patient_active(patient_id=patient_id):
        return None
    current = await settings(db, patient_id)
    row = current["row"] or {}
    if not current["enabled"]:
        return None
    if row.get("import_uuid") != import_uuid or row.get("import_state") != "running":
        return None
    return enabled_codes(current["metrics"])


async def _run_import(db, *, patient_id: str, import_uuid: str, codes, handover) -> None:
    handover.started = True
    state, code = "failed", "internal"
    try:
        try:
            agg = await asyncio.to_thread(parse_export_file, handover.fh, codes)
        except ExportError as exc:
            code = str(exc.args[0])
            logger.info("apple_health: export refused code=%s", code)
            return
        finally:
            handover.close_file()
        allowed = await _still_allowed(db, patient_id=patient_id, import_uuid=import_uuid)
        if allowed is None:
            state, code = "interrupted", "cancelled"
            logger.info("apple_health: export import cancelled after the parse")
            return
        items = [i for i in agg.items() if i["metric"] in allowed]
        stored = await store_items(db, patient_id=patient_id, items=items, via="export")
        state, code = "done", "ok"
        logger.info(
            "apple_health: export import records=%d items=%d inserted=%d versioned=%d",
            agg.counts.get("records", 0), len(items), stored["inserted"], stored["versioned"],
        )  # fmt: skip
    except asyncio.CancelledError:
        state, code = "interrupted", "cancelled"
        raise
    except Exception as exc:  # noqa: BLE001 - recorded as a code, never re-raised
        logger.error("apple_health: export import failed (%s)", type(exc).__name__)
    finally:
        handover.release()
        try:
            await db.finish_device_import(
                patient_id=patient_id, source=SOURCE, import_uuid=import_uuid,
                state=state, code=code, now=_iso(_now()),
            )  # fmt: skip
        except Exception as exc:  # noqa: BLE001
            logger.warning("apple_health: import state write failed (%s)", type(exc).__name__)


STATUS_BY_CODE = {
    "apple_health_unavailable": 503,
    "daily_limit": 429,
    "invalid_metrics": 400,
    "invalid_enabled": 400,
    "not_found": 404,
    "import_running": 409,
}

_counters: dict[str, int] = {}


def _count(name: str, n: int = 1) -> None:
    _counters[name] = _counters.get(name, 0) + n


def counters() -> dict[str, int]:
    return dict(_counters)


def available() -> bool:
    from oncofiles.secrets_keys import holding_store_secret_set

    return holding_store_secret_set()


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ── token ────────────────────────────────────────────────────────────────


def token_hash(token: object) -> str | None:
    """Keyed hash of a well-formed token, else None (never raises)."""
    if not isinstance(token, str) or not _TOKEN_RE.match(token):
        return None
    try:
        from oncofiles.secrets_keys import device_ingest_token_key

        key = device_ingest_token_key()
    except Exception:  # noqa: BLE001 - no key = no token
        return None
    return hmac.new(key, token.encode(), hashlib.sha256).hexdigest()


def bearer_from_header(value: str | None) -> str:
    """The token of ``Authorization: Bearer ah_…`` (else empty)."""
    raw = (value or "").strip()
    if raw[:7].lower() != "bearer ":
        return ""
    return raw[7:].strip()


async def lookup(db, token: str) -> dict | None:
    """``{"id", "patient_id"}`` of a live token of an active patient, else None."""
    digest = token_hash(token)
    if digest is None:
        return None
    return await db.live_device_token(token_hash=digest, source=SOURCE)


async def note_push(db, row: dict) -> None:
    """The token's ``last_used_at`` after an accepted push."""
    await db.touch_device_token(int(row["id"]), patient_id=row["patient_id"], now=_iso(_now()))
    _count("pushes")


def _owner_hash(email: str | None) -> str | None:
    from oncofiles.secrets_keys import caller_email_hash

    return caller_email_hash(email or "")


async def _audit(db, patient_id: str, action: str, email: str | None, data: dict) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="apple_health",
                agent_id="dashboard",
                tool_name=f"apple_health_{action}",
                input_summary=json.dumps(
                    {"caller_email_hash": _owner_hash(email), **data}, sort_keys=True
                ),
                output_summary=json.dumps({"result": "ok"}),
                status="ok",
                tags=json.dumps(["apple_health", action]),
            )
        )
    except Exception as exc:  # noqa: BLE001 - the action stands without the audit row
        logger.warning("apple_health: audit write failed (%s)", type(exc).__name__)


def _refusal(code: str) -> dict:
    return {"ok": False, "code": code}


async def settings(db, patient_id: str) -> dict:
    """``{"enabled": bool, "metrics": [group, ...]}`` (defaults before any row)."""
    row = await db.get_device_source_settings(patient_id=patient_id, source=SOURCE)
    if row is None:
        return {"enabled": False, "metrics": list(DEFAULT_GROUPS), "row": None}
    try:
        metrics = json.loads(row.get("metrics_json") or "[]")
    except ValueError:
        metrics = []
    metrics = [m for m in metrics if m in GROUPS] if isinstance(metrics, list) else []
    return {"enabled": bool(row.get("enabled")), "metrics": metrics, "row": row}


def enabled_codes(groups: Iterable[str]) -> frozenset[str]:
    return frozenset(c for g in groups if g in GROUPS for c in GROUPS[g])


async def create_token(db, *, patient_id: str, email: str | None) -> dict:
    """A new ingest token (the previous live one is revoked) and the source on.
    The answer is the ONLY place the token exists in clear."""
    if not available():
        return _refusal("apple_health_unavailable")
    now = _now()
    since = _iso(now - timedelta(days=1))
    if (
        await db.count_device_tokens_since(patient_id=patient_id, source=SOURCE, since=since)
        >= MAX_CREATES_PER_DAY
    ):
        return _refusal("daily_limit")
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    digest = token_hash(token)
    if digest is None:
        return _refusal("apple_health_unavailable")
    revoked = await db.revoke_device_tokens(
        patient_id=patient_id, source=SOURCE, revoked_at=_iso(now)
    )
    token_id = await db.insert_device_token(
        patient_id=patient_id,
        source=SOURCE,
        token_hash=digest,
        created_by_hash=_owner_hash(email),
        created_at=_iso(now),
    )
    current = await settings(db, patient_id)
    await db.upsert_device_source_settings(
        patient_id=patient_id,
        source=SOURCE,
        enabled=True,
        metrics_json=json.dumps(current["metrics"]),
    )
    _count("token_created")
    await _audit(db, patient_id, "token_create", email, {"token_id": token_id, "revoked": revoked})
    logger.info("apple_health: token created revoked_previous=%d", revoked)
    return {"ok": True, "token": token, "token_id": token_id, "created_at": _iso(now)}


async def disconnect(db, *, patient_id: str, email: str | None) -> dict:
    """Revoke every token, switch the source off and cancel a running import.
    Stored data is kept."""
    await cancel_import(patient_id)
    revoked = await db.revoke_device_tokens(
        patient_id=patient_id, source=SOURCE, revoked_at=_iso(_now())
    )
    current = await settings(db, patient_id)
    if current["row"] is not None:
        await db.upsert_device_source_settings(
            patient_id=patient_id,
            source=SOURCE,
            enabled=False,
            metrics_json=json.dumps(current["metrics"]),
        )
    _count("disconnected")
    await _audit(db, patient_id, "disconnect", email, {"revoked": revoked})
    return {"ok": True, "revoked": revoked}


async def update_settings(db, *, patient_id: str, email: str | None, enabled, metrics) -> dict:
    """Source on / off and the metric selection (known group keys only)."""
    if not isinstance(enabled, bool):
        return _refusal("invalid_enabled")
    if (
        not isinstance(metrics, list)
        or len(metrics) > len(GROUPS)
        or any(not isinstance(m, str) or m not in GROUPS for m in metrics)
    ):
        return _refusal("invalid_metrics")
    clean = [g for g in GROUPS if g in metrics]
    await db.upsert_device_source_settings(
        patient_id=patient_id, source=SOURCE, enabled=enabled, metrics_json=json.dumps(clean)
    )
    if not enabled:
        await cancel_import(patient_id)
    await _audit(db, patient_id, "settings", email, {"enabled": enabled, "metrics": clean})
    return {"ok": True, "enabled": enabled, "metrics": clean}


async def status(db, patient_id: str) -> dict:
    """The dashboard card: switches, the live token's times, the last import
    (counts only). Never a token or its hash."""
    current = await settings(db, patient_id)
    tokens = await db.list_device_tokens(patient_id=patient_id, source=SOURCE)
    live = next((t for t in tokens if not t.get("revoked_at")), None)
    row = current["row"] or {}
    try:
        last = json.loads(row.get("last_import_json") or "null")
    except ValueError:
        last = None
    return {
        "enabled": current["enabled"],
        "metrics": current["metrics"],
        "groups": list(GROUPS),
        "token": (
            {
                "id": int(live["id"]),
                "created_at": live["created_at"],
                "last_used_at": live.get("last_used_at"),
            }
            if live
            else None
        ),
        "last_import_at": row.get("last_import_at"),
        "last_import": last if isinstance(last, dict) else None,
        "import": (
            {
                "id": row.get("import_uuid"),
                "state": row.get("import_state"),
                "code": row.get("import_code"),
                "started_at": row.get("import_started_at"),
                "finished_at": row.get("import_finished_at"),
            }
            if row.get("import_state")
            else None
        ),
    }


# ── shared: write through device_store ───────────────────────────────────


async def store_items(db, *, patient_id: str, items: list[dict], via: str) -> dict:
    """Store ``items`` in batches of ``device_store.MAX_ITEMS``; summed counts.
    Records the last import on the settings row (counts only)."""
    from oncofiles import device_store

    totals = {"inserted": 0, "versioned": 0, "unchanged": 0, "kept_protected": 0}
    skipped: dict[str, int] = {}
    for start in range(0, len(items), device_store.MAX_ITEMS):
        result = await device_store.store(
            db,
            patient_id=patient_id,
            source=SOURCE,
            device=dict(DEVICE),
            items=items[start : start + device_store.MAX_ITEMS],
        )
        for key in totals:
            totals[key] += int(result.get(key) or 0)
        for reason, n in (result.get("skipped") or {}).items():
            skipped[reason] = skipped.get(reason, 0) + int(n)
    out = {**totals, "skipped": skipped}
    at = _iso(_now())
    await db.note_device_import(
        patient_id=patient_id,
        source=SOURCE,
        at=at,
        counts_json=json.dumps({"via": via, **out}, sort_keys=True),
    )
    return out


# ── push: Health Auto Export REST JSON ───────────────────────────────────


class PayloadError(ValueError):
    """The push body is not the documented shape (a code, never content)."""


def parse_json_strict(raw: bytes | bytearray):
    """``json.loads`` refusing duplicate keys anywhere and non-finite numbers."""

    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise PayloadError("duplicate_key")
            out[key] = value
        return out

    def no_constant(_name):
        raise PayloadError("non_finite_number")

    try:
        return json.loads(bytes(raw), object_pairs_hook=pairs, parse_constant=no_constant)
    except PayloadError:
        raise
    except (ValueError, RecursionError) as exc:
        raise PayloadError("invalid_json") from exc


_HAE_DATE = "%Y-%m-%d %H:%M:%S %z"


def parse_hae_date(value: object) -> datetime | None:
    """``yyyy-MM-dd HH:mm:ss Z`` (the documented export date) → aware datetime."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        return datetime.strptime(value.strip(), _HAE_DATE)
    except ValueError:
        return None


def _num(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    out = float(value)
    return out if out == out and abs(out) != float("inf") else None


_ENERGY_UNITS = {"kcal": 1.0, "cal": 1.0, "kj": 0.2390057361376673}
_HOUR_UNITS = {"hr": 1.0, "h": 1.0, "hour": 1.0, "hours": 1.0, "min": 1 / 60, "s": 1 / 3600}
_SLEEP_STAGES_ASLEEP = frozenset({"asleep", "core", "rem", "deep", "unspecified"})


@dataclass
class _DaySum:
    """A per-day total built from several points (and how many points)."""

    total: float = 0.0
    n: int = 0


@dataclass
class PushResult:
    items: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def bump(self, key: str, n: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + n


def map_push(payload: object, codes: frozenset[str]) -> PushResult:
    """Health Auto Export JSON → device_store items (only ``codes``)."""
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise PayloadError("not_health_auto_export")
    metrics = payload["data"].get("metrics", [])
    if not isinstance(metrics, list):
        raise PayloadError("metrics_not_a_list")
    res = PushResult()
    sums: dict[tuple[str, str], _DaySum] = {}
    points_left = PUSH_MAX_POINTS
    for metric in metrics:
        res.bump("metrics")
        if not isinstance(metric, dict):
            res.bump("bad_metrics")
            continue
        name = metric.get("name")
        handler = PUSH_METRICS.get(name) if isinstance(name, str) else None
        if handler is None:
            res.bump("unsupported_metrics")
            continue
        data = metric.get("data")
        if not isinstance(data, list):
            res.bump("bad_metrics")
            continue
        wanted = handler.codes & codes
        if not wanted:
            res.bump("not_selected", len(data))
            continue
        units = metric.get("units") if isinstance(metric.get("units"), str) else ""
        for point in data:
            if points_left <= 0:
                res.bump("over_cap")
                continue
            points_left -= 1
            res.bump("data_points")
            if not isinstance(point, dict) or not handler.fn(point, units, wanted, res, sums):
                res.bump("bad_points")
    for (code, day), acc in sums.items():
        res.items.append(
            {"metric": code, "value": round(acc.total, 4), "day": day, "stats": {"n": acc.n}}
        )
    return res


def _add_sum(sums: dict, code: str, day: str, value: float) -> None:
    acc = sums.setdefault((code, day), _DaySum())
    acc.total += value
    acc.n += 1


def _push_sum(code: str, unit_map: dict[str, float] | None):
    def fn(point, units, wanted, res, sums) -> bool:
        when = parse_hae_date(point.get("date"))
        qty = _num(point.get("qty"))
        if when is None or qty is None or qty < 0:
            return False
        factor = 1.0
        if unit_map is not None:
            factor = unit_map.get(units.strip().lower())
            if factor is None:
                res.bump("unit_unknown")
                return True
        _add_sum(sums, code, when.date().isoformat(), qty * factor)
        return True

    return fn


def _push_bp(point, units, wanted, res, sums) -> bool:
    when = parse_hae_date(point.get("date"))
    sys_, dia = _num(point.get("systolic")), _num(point.get("diastolic"))
    if when is None or sys_ is None or dia is None:
        return False
    if units and units.strip().lower() not in ("mmhg", "mm[hg]"):
        res.bump("unit_unknown")
        return True
    at = when.isoformat()
    if "BP_SYS" in wanted:
        res.items.append({"metric": "BP_SYS", "value": sys_, "at": at})
    if "BP_DIA" in wanted:
        res.items.append({"metric": "BP_DIA", "value": dia, "at": at})
    return True


def _push_sleep(point, units, wanted, res, sums) -> bool:
    factor = _HOUR_UNITS.get(units.strip().lower() or "hr")
    if factor is None:
        res.bump("unit_unknown")
        return True
    if "value" in point:  # unaggregated: one stage interval per point
        stage = point.get("value")
        end = parse_hae_date(point.get("end") or point.get("endDate"))
        qty = _num(point.get("qty"))
        if not isinstance(stage, str) or end is None or qty is None or qty < 0:
            return False
        if stage.strip().lower() in _SLEEP_STAGES_ASLEEP:
            _add_sum(sums, "SLEEP_DURATION", end.date().isoformat(), qty * factor)
        return True
    when = parse_hae_date(point.get("date"))
    if when is None:
        return False
    total = _num(point.get("totalSleep"))
    if total is None:
        total = _num(point.get("asleep"))
    if total is None:
        parts = [_num(point.get(k)) for k in ("core", "deep", "rem")]
        if any(p is None for p in parts):
            return False
        total = sum(parts)  # type: ignore[arg-type]
    if total < 0:
        return False
    _add_sum(sums, "SLEEP_DURATION", when.date().isoformat(), total * factor)
    return True


@dataclass(frozen=True)
class _PushMetric:
    codes: frozenset[str]
    fn: object


# vendor metric name → mapping; ONLY names whose shape the vendor documents
PUSH_METRICS: dict[str, _PushMetric] = {
    "step_count": _PushMetric(frozenset({"STEPS"}), _push_sum("STEPS", None)),
    "active_energy": _PushMetric(
        frozenset({"ACTIVE_ENERGY"}), _push_sum("ACTIVE_ENERGY", _ENERGY_UNITS)
    ),
    "blood_pressure": _PushMetric(frozenset({"BP_SYS", "BP_DIA"}), _push_bp),
    "sleep_analysis": _PushMetric(frozenset({"SLEEP_DURATION"}), _push_sleep),
}


# ── upload: Apple Health export.zip / export.xml ─────────────────────────


class ExportError(ValueError):
    """The upload is not a readable export (a code, never content)."""


_XML_DATE = "%Y-%m-%d %H:%M:%S %z"
_SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
_SLEEP_ASLEEP = frozenset(
    {
        "HKCategoryValueSleepAnalysisAsleep",
        "HKCategoryValueSleepAnalysisAsleepUnspecified",
        "HKCategoryValueSleepAnalysisAsleepCore",
        "HKCategoryValueSleepAnalysisAsleepDeep",
        "HKCategoryValueSleepAnalysisAsleepREM",
    }
)
_MASS = {"kg": 1.0, "g": 0.001, "lb": 0.45359237}
_TEMP = {"degc": ("c", 1.0), "degf": ("f", 1.0)}
_PER_MIN = {"count/min": 1.0}
_MS = {"ms": 1.0}
_COUNT = {"count": 1.0}
_ENERGY_XML = {"kcal": 1.0, "cal": 1.0, "kj": 0.2390057361376673}

POINT, MEAN, SUM = "point", "mean", "sum"


@dataclass(frozen=True)
class _XmlType:
    code: str
    kind: str  # POINT | MEAN | SUM
    units: dict


# HealthKit identifier → fact code (Apple's documented type identifiers)
XML_TYPES: dict[str, _XmlType] = {
    "HKQuantityTypeIdentifierBodyMass": _XmlType("WEIGHT", POINT, _MASS),
    "HKQuantityTypeIdentifierBloodPressureSystolic": _XmlType("BP_SYS", POINT, {"mmhg": 1.0}),
    "HKQuantityTypeIdentifierBloodPressureDiastolic": _XmlType("BP_DIA", POINT, {"mmhg": 1.0}),
    "HKQuantityTypeIdentifierBodyTemperature": _XmlType("TEMP", POINT, _TEMP),
    "HKQuantityTypeIdentifierRestingHeartRate": _XmlType("HR_REST", MEAN, _PER_MIN),
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": _XmlType("HRV", MEAN, _MS),
    "HKQuantityTypeIdentifierOxygenSaturation": _XmlType("SPO2", MEAN, {"%": 1.0}),
    "HKQuantityTypeIdentifierStepCount": _XmlType("STEPS", SUM, _COUNT),
    "HKQuantityTypeIdentifierActiveEnergyBurned": _XmlType("ACTIVE_ENERGY", SUM, _ENERGY_XML),
}


def _xml_date(value: str | None) -> datetime | None:
    if not value or len(value) > 40:
        return None
    try:
        return datetime.strptime(value, _XML_DATE)
    except ValueError:
        return None


@dataclass
class _Mean:
    n: int = 0
    total: float = 0.0
    lo: float = float("inf")
    hi: float = float("-inf")
    last_at: str = ""
    last: float = 0.0


class ExportAggregator:
    """Per-day accumulators of one export (bounded, see the caps)."""

    def __init__(self, codes: frozenset[str]) -> None:
        self.codes = codes
        self.counts: dict[str, int] = {}
        self.points: dict[tuple[str, str], float] = {}
        self.means: dict[tuple[str, str], _Mean] = {}
        # (code, day) → {source key: total}: sources are summed apart and the
        # largest wins, so an iPhone and a Watch counting the same walk never
        # double it
        self.sums: dict[tuple[str, str], dict[str, float]] = {}
        # wake-up day → sorted DISJOINT intervals, merged as they arrive, so
        # overlapping samples (phone + watch) never grow the state
        self.sleep: dict[str, list[tuple[float, float]]] = {}
        self._sleep_total = 0
        self._source_slots = 0
        self._source_keys: dict[str, str] = {}
        self._latest = _now() + LATEST_SKEW

    def _when(self, value: str | None) -> datetime | None:
        """A record date inside the plausible window, else None."""
        when = _xml_date(value)
        if when is None or when < EARLIEST_RECORD or when > self._latest:
            return None
        return when

    def bump(self, key: str, n: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + n

    def _day_slot(self, key) -> bool:
        if key in self.means or key in self.sums:
            return True
        if len(self.means) + len(self.sums) + len(self.sleep) >= MAX_DAY_KEYS:
            self.bump("over_cap")
            return False
        return True

    @staticmethod
    def _source_name(name: str | None) -> str:
        return (name or "")[:SOURCE_NAME_MAX_CHARS]

    def _intern_source(self, name: str) -> str | None:
        # an opaque per-export key: the device name never leaves this object.
        # Only called once every other cap passed; the table itself is capped
        if len(self._source_keys) >= MAX_SOURCE_NAMES:
            return None
        key = f"s{len(self._source_keys)}"
        self._source_keys[name] = key
        return key

    def record(self, attrs: dict) -> None:
        rtype = attrs.get("type") or ""
        self.bump("records")
        if rtype == _SLEEP_TYPE:
            self._sleep(attrs)
            return
        spec = XML_TYPES.get(rtype)
        if spec is None:
            self.bump("unsupported_records")
            return
        if spec.code not in self.codes:
            self.bump("not_selected")
            return
        try:
            value = float(attrs.get("value") or "")
        except ValueError:
            self.bump("bad_records")
            return
        if value != value or value in (float("inf"), float("-inf")):
            self.bump("bad_records")
            return
        unit = (attrs.get("unit") or "").strip().lower()
        if spec.code == "TEMP":
            mode = _TEMP.get(unit)
            if mode is None:
                self.bump("unit_unknown")
                return
            if mode[0] == "f":
                value = (value - 32.0) * 5.0 / 9.0
        elif spec.code == "SPO2":
            if unit != "%":
                self.bump("unit_unknown")
                return
            if value <= 1.0:  # HealthKit stores a fraction under the % unit
                value *= 100.0
        else:
            factor = spec.units.get(unit)
            if factor is None:
                self.bump("unit_unknown")
                return
            value *= factor
        start = self._when(attrs.get("startDate"))
        if start is None:
            self.bump("bad_records")
            return
        self.bump("used_records")
        if spec.kind == POINT:
            key = (spec.code, start.isoformat())
            if key not in self.points and len(self.points) >= MAX_POINT_ITEMS:
                self.bump("over_cap")
                return
            if key in self.points:
                self.bump("duplicate_records")
            self.points[key] = value
            return
        day = start.date().isoformat()
        key = (spec.code, day)
        if not self._day_slot(key):
            return
        if spec.kind == MEAN:
            acc = self.means.setdefault(key, _Mean())
            acc.n += 1
            acc.total += value
            acc.lo = min(acc.lo, value)
            acc.hi = max(acc.hi, value)
            stamp = start.isoformat()
            if stamp >= acc.last_at:
                acc.last_at, acc.last = stamp, value
            return
        # look the name up without inserting: a new name is interned only
        # under every cap, so many distinct names never grow the state
        name = self._source_name(attrs.get("sourceName"))
        src = self._source_keys.get(name)
        by_source = self.sums.get(key)
        if by_source is None or src is None or src not in by_source:
            if (by_source is not None and len(by_source) >= MAX_SOURCES_PER_DAY) or (
                self._source_slots >= MAX_SOURCE_SLOTS
            ):
                self.bump("over_cap")
                return
            if src is None:
                src = self._intern_source(name)
                if src is None:
                    self.bump("over_cap")
                    return
            if by_source is None:
                by_source = self.sums[key] = {}
            self._source_slots += 1
        by_source[src] = by_source.get(src, 0.0) + value

    def _sleep(self, attrs: dict) -> None:
        if "SLEEP_DURATION" not in self.codes:
            self.bump("not_selected")
            return
        if attrs.get("value") not in _SLEEP_ASLEEP:
            self.bump("sleep_not_asleep")
            return
        start, end = self._when(attrs.get("startDate")), self._when(attrs.get("endDate"))
        if start is None or end is None or end <= start or end - start > timedelta(hours=24):
            self.bump("bad_records")
            return
        day = end.date().isoformat()  # a night belongs to the day you wake up
        intervals = self.sleep.get(day)
        if intervals is None:
            if len(self.means) + len(self.sums) + len(self.sleep) >= MAX_DAY_KEYS:
                self.bump("over_cap")
                return
            intervals = self.sleep[day] = []
        new_s, new_e = start.timestamp(), end.timestamp()
        # merge with every stored interval it overlaps or touches
        lo = bisect.bisect_left(intervals, (new_s, new_s))
        if lo > 0 and intervals[lo - 1][1] >= new_s:
            lo -= 1
        hi = lo
        while hi < len(intervals) and intervals[hi][0] <= new_e:
            new_s = min(new_s, intervals[hi][0])
            new_e = max(new_e, intervals[hi][1])
            hi += 1
        grows = 1 - (hi - lo)  # +1 when nothing merged, else 0 or fewer
        if grows > 0 and (
            len(intervals) >= MAX_SLEEP_INTERVALS_PER_DAY
            or self._sleep_total >= MAX_SLEEP_INTERVALS
        ):
            self.bump("over_cap")
            return
        intervals[lo:hi] = [(new_s, new_e)]
        self._sleep_total += grows
        self.bump("used_records")

    def items(self) -> list[dict]:
        out: list[dict] = []
        for (code, at), value in sorted(self.points.items()):
            out.append({"metric": code, "value": round(value, 4), "at": at})
        for (code, day), acc in sorted(self.means.items()):
            out.append(
                {
                    "metric": code,
                    "value": round(acc.total / acc.n, 4),
                    "day": day,
                    "stats": {
                        "min": round(acc.lo, 4),
                        "max": round(acc.hi, 4),
                        "mean": round(acc.total / acc.n, 4),
                        "last": round(acc.last, 4),
                        "n": acc.n,
                    },
                }
            )
        for (code, day), by_source in sorted(self.sums.items()):
            out.append({"metric": code, "value": round(max(by_source.values()), 4), "day": day})
        for day, intervals in sorted(self.sleep.items()):
            total = sum(e - s for s, e in intervals)  # already disjoint
            out.append({"metric": "SLEEP_DURATION", "value": round(total / 3600, 4), "day": day})
        return out


def _refuse_entity(*_args) -> None:
    raise ExportError("entity_declaration")


def parse_xml_chunks(chunks: Iterable[bytes], codes: frozenset[str]) -> ExportAggregator:
    """Stream ``export.xml`` chunks through expat (handlers only, no tree).

    Entity declarations are refused (no expansion attack), external entities
    are never loaded, and only ``Record`` start tags are looked at."""
    import pyexpat

    agg = ExportAggregator(codes)
    parser = pyexpat.ParserCreate()
    parser.specified_attributes = True  # never an ATTLIST default on a Record
    parser.SetParamEntityParsing(pyexpat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.EntityDeclHandler = _refuse_entity
    parser.UnparsedEntityDeclHandler = _refuse_entity
    parser.ExternalEntityRefHandler = lambda *_a: 0  # refuse: parse error
    seen_root: list[bool] = []

    def start(name: str, attrs: dict) -> None:
        if not seen_root:
            if name != "HealthData":
                raise ExportError("not_an_apple_health_export")
            seen_root.append(True)
            return
        if name == "Record":
            agg.record(attrs)

    # the byte offset of expat's latest event (any token it finished)
    last_event = [0]

    def seen(*_args) -> None:
        last_event[0] = parser.CurrentByteIndex

    def start_and_mark(name: str, attrs: dict) -> None:
        seen()
        start(name, attrs)

    parser.StartElementHandler = start_and_mark
    parser.EndElementHandler = seen
    parser.CharacterDataHandler = seen
    parser.CommentHandler = seen
    parser.ProcessingInstructionHandler = seen
    parser.StartCdataSectionHandler = seen
    parser.EndCdataSectionHandler = seen
    fed = 0
    try:
        for chunk in chunks:
            parser.Parse(chunk, False)
            fed += len(chunk)
            if fed - last_event[0] > MAX_XML_TOKEN_BYTES:
                raise ExportError("xml_token_too_large")
        parser.Parse(b"", True)
    except pyexpat.ExpatError as exc:
        raise ExportError("xml_malformed") from exc
    if not seen_root:
        raise ExportError("not_an_apple_health_export")
    return agg


# security review 2026-12-15: expat buffers a whole token (a start tag with
# its attributes, a comment, a processing instruction) before it calls a
# handler, so one gigantic token would sit in memory whole. ``parse_xml_chunks``
# refuses once more than this many bytes were fed since expat's last event.
MAX_XML_TOKEN_BYTES = 1024 * 1024


def _read_chunks(fh, limit: int) -> Iterator[bytes]:
    read = 0
    while True:
        chunk = fh.read(CHUNK)
        if not chunk:
            return
        read += len(chunk)
        if read > limit:
            raise ExportError("xml_too_large")
        yield chunk


def _export_member(zf: zipfile.ZipFile) -> zipfile.ZipInfo:
    infos = zf.infolist()
    if len(infos) > ZIP_MAX_MEMBERS:
        raise ExportError("zip_too_many_members")
    found = [
        i
        for i in infos
        if not i.is_dir() and (i.filename == "export.xml" or i.filename.endswith("/export.xml"))
    ]
    if len(found) != 1:
        raise ExportError("export_xml_not_found")
    info = found[0]
    if info.flag_bits & 0x1:
        raise ExportError("zip_encrypted")
    if info.file_size > XML_MAX_BYTES:
        raise ExportError("xml_too_large")
    if info.compress_size <= 0 or info.file_size > info.compress_size * ZIP_MAX_RATIO:
        raise ExportError("zip_ratio")
    return info


_EOCD_SIG = b"PK\x05\x06"
_EOCD_SIZE = 22
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_LOCATOR_SIZE = 20
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_ZIP64_EOCD_SIZE = 56
_CD_ENTRY_SIG = b"PK\x01\x02"
_CD_ENTRY_SIZE = 46
_MAX_ZIP_COMMENT = 0xFFFF


def check_zip_directory(fh) -> int:
    """Count the central directory records of a zip before ``zipfile`` reads it.

    ``zipfile.ZipFile`` materialises one ``ZipInfo`` per directory record, so
    the record count is bounded here first from the end-of-central-directory
    record (and its zip64 form): a declared count above ``ZIP_MAX_MEMBERS`` or
    a directory above ``ZIP_MAX_CENTRAL_DIR_BYTES`` is refused, then the
    records are walked by their headers (``zipfile`` reads until the directory
    size is used up, whatever count is declared). Returns the record count.
    Raises ``ExportError``. Leaves ``fh`` at offset zero."""
    try:
        fh.seek(0, 2)
        size = fh.tell()
        tail_len = min(size, _EOCD_SIZE + _MAX_ZIP_COMMENT)
        fh.seek(size - tail_len)
        tail = fh.read(tail_len)
        pos = tail.rfind(_EOCD_SIG)
        if pos < 0 or len(tail) - pos < _EOCD_SIZE:
            raise ExportError("zip_unreadable")
        eocd_at = size - tail_len + pos
        (_, _, _, count_disk, count_total, cd_size, _, _) = struct.unpack(
            "<4sHHHHIIH", tail[pos : pos + _EOCD_SIZE]
        )
        dir_end = eocd_at
        counts = [count_disk, count_total]
        locator_at = eocd_at - _ZIP64_LOCATOR_SIZE
        if locator_at >= 0:
            fh.seek(locator_at)
            locator = fh.read(_ZIP64_LOCATOR_SIZE)
            if locator[:4] == _ZIP64_LOCATOR_SIG:
                record_at = locator_at - _ZIP64_EOCD_SIZE
                if record_at < 0:
                    raise ExportError("zip_unreadable")
                fh.seek(record_at)
                record = fh.read(_ZIP64_EOCD_SIZE)
                if record[:4] != _ZIP64_EOCD_SIG:
                    raise ExportError("zip_unreadable")
                count_disk64, count_total64, cd_size = struct.unpack("<QQQ", record[24:48])
                counts += [count_disk64, count_total64]
                dir_end = record_at
        if max(counts) > ZIP_MAX_MEMBERS or cd_size > ZIP_MAX_CENTRAL_DIR_BYTES:
            raise ExportError("zip_too_many_members")
        dir_start = dir_end - cd_size
        if dir_start < 0:
            raise ExportError("zip_unreadable")
        fh.seek(dir_start)
        directory = fh.read(cd_size)
    finally:
        fh.seek(0)
    if len(directory) != cd_size:
        raise ExportError("zip_unreadable")
    records = 0
    offset = 0
    while offset < cd_size:
        header = directory[offset : offset + _CD_ENTRY_SIZE]
        if len(header) < _CD_ENTRY_SIZE or header[:4] != _CD_ENTRY_SIG:
            raise ExportError("zip_unreadable")
        name_len, extra_len, comment_len = struct.unpack("<HHH", header[28:34])
        offset += _CD_ENTRY_SIZE + name_len + extra_len + comment_len
        records += 1
        if records > ZIP_MAX_MEMBERS:
            raise ExportError("zip_too_many_members")
    return records


def parse_export_file(fh, codes: frozenset[str]) -> ExportAggregator:
    """An uploaded export (zip or plain XML) from a seekable binary file.
    Runs in a worker thread: no DB, no network."""
    head = fh.read(4)
    fh.seek(0)
    if head.startswith(b"PK\x03\x04"):
        try:
            check_zip_directory(fh)  # bound the directory before zipfile builds it
        except OSError as exc:
            raise ExportError("zip_unreadable") from exc
        try:
            with zipfile.ZipFile(fh) as zf:
                info = _export_member(zf)
                with zf.open(info) as member:
                    return parse_xml_chunks(_read_chunks(member, XML_MAX_BYTES), codes)
        except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError) as exc:
            raise ExportError("zip_unreadable") from exc
        except (EOFError, OSError) as exc:  # a truncated or corrupt member
            raise ExportError("zip_unreadable") from exc
    stripped = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"\xef\xbb\xbf") or stripped.startswith(b"<"):
        return parse_xml_chunks(_read_chunks(fh, XML_MAX_BYTES), codes)
    raise ExportError("not_zip_or_xml")
