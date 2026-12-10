"""The shared writer of every device connector (#1304, epic #762).

A connector (a scale, a blood-pressure cuff, a watch, a ring …) hands one
batch to :func:`store`; nothing else writes device measurements. A device
measurement is a ``clinical_records`` Observation fact with:

* ``verification = device`` ("measured by a device" / "namerané zariadením"),
  never ``machine`` / ``verified``: it was not read from a document. A person
  may still verify or correct it (``verify_fact`` / ``correct_fact``);
* ``extracted_by = device:<source>`` (``fact_labels.method_of`` → ``device``),
  ``source_document_id`` NULL, ``record_type = vital``;
* ``metadata.device`` = the shared ``devices`` row (kind, name, model: a model,
  never a serial number), ``metadata.mode`` = ``point`` | ``day`` and, for a day,
  ``metadata.aggregate`` = what the device reported (min / max / mean / last /
  n) in the canonical unit;
* a stable id (``fact_identity.device_fact_id``, family ``device:<source>``).

Volume rule: a point measurement a person takes on purpose (a weighing, a blood
pressure reading, a temperature) is stored as it is, at its UTC instant; every
other metric is ONE fact per day (``effective_start`` = ``effective_end`` = the
day). No raw high-frequency samples in ``clinical_records``.

Idempotency: the same measurement delivered again is a no-op; a changed day
aggregate becomes a new version of the same fact (the old row soft-deleted
with an audit row). A fact a person verified or corrected is never replaced.

No interpretation (#711): no flag, no alert, no reference range is computed.

Every DB call runs on the event loop, one after another (single connection,
no ``gather``). Logs carry counts and codes only, never a value.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from oncofiles import fact_identity
from oncofiles.database._tenant import require_patient_id
from oncofiles.models import Device

logger = logging.getLogger(__name__)

POINT = "point"
DAY = "day"
RECORD_TYPE = "vital"
DEVICE_VERIFICATION = "device"


@dataclass(frozen=True)
class Metric:
    mode: str  # POINT | DAY
    ucum: str  # UCUM code of the canonical unit (clinical_records.unit_ucum)


# fact code → how a device delivers it. Point codes are the document vitals of
# migration 072 (reused, never duplicated); day codes are migration 124's.
METRICS: dict[str, Metric] = {
    "WEIGHT": Metric(POINT, "kg"),
    "BP_SYS": Metric(POINT, "mm[Hg]"),
    "BP_DIA": Metric(POINT, "mm[Hg]"),
    "TEMP": Metric(POINT, "Cel"),
    "HR_REST": Metric(DAY, "/min"),
    "HRV": Metric(DAY, "ms"),
    "SPO2": Metric(DAY, "%"),
    "STEPS": Metric(DAY, "{steps}"),
    "SLEEP_DURATION": Metric(DAY, "h"),
    "ACTIVE_ENERGY": Metric(DAY, "kcal"),
}
AGGREGATE_KEYS = ("min", "max", "mean", "last", "n")
MAX_ITEMS = 5000  # one batch; a connector pages larger syncs
MAX_FUTURE = timedelta(days=1)  # device clocks drift; anything later is refused
MIN_YEAR = 1900

_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_DEVICE_FIELDS = {"kind": 40, "name": 80, "model": 80, "version": 40}
_TEXT_RE = re.compile(r"^[\w .,:;()/+&'-]+$")

SKIP_REASONS = (
    "not_an_object", "unknown_metric", "bad_time", "future", "bad_value", "unit_unknown",
    "implausible", "bad_aggregate", "duplicate_in_batch",
)  # fmt: skip


def _now() -> datetime:
    """The current UTC time (one place, so tests can fix the clock)."""
    return datetime.now(UTC)


def _check_source(source: object) -> str:
    if not isinstance(source, str) or not _SOURCE_RE.match(source):
        raise ValueError("source must be a short lower-case connector id ([a-z0-9_-])")
    return source


def _check_device(device: object) -> Device:
    """The device as a shared ``devices`` row: kind, name, optional model and
    version. Anything else (a serial number, an owner) is refused."""
    if not isinstance(device, dict):
        raise ValueError("device must be an object with kind and name")
    extra = set(device) - set(_DEVICE_FIELDS)
    if extra:
        raise ValueError(f"device field(s) not allowed: {sorted(extra)}")
    clean: dict[str, str] = {}
    for key, cap in _DEVICE_FIELDS.items():
        value = device.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or len(value) > cap or not _TEXT_RE.match(value):
            raise ValueError(f"device.{key} must be plain text of at most {cap} characters")
        clean[key] = value.strip()
    if not clean.get("kind") or not clean.get("name"):
        raise ValueError("device.kind and device.name are required")
    return Device(
        kind=clean["kind"],
        name=clean["name"],
        version=clean.get("version", ""),
        model=clean.get("model"),
        note="device connector (#1304)",
    )


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _unit_key(unit: str | None) -> str:
    return (unit or "").lower().replace("µ", "u").replace("μ", "u").replace(" ", "")


def _factor(code_row: dict, unit: object) -> float | None:
    """Printed unit → canonical factor (fact_codes conversions); None = unknown."""
    if unit is None or unit == "":
        return 1.0
    if not isinstance(unit, str):
        return None
    if _unit_key(unit) == _unit_key(code_row.get("unit_canonical")):
        return 1.0
    conv = {_unit_key(k): f for k, f in (code_row.get("unit_conversions") or {}).items()}
    factor = conv.get(_unit_key(unit))
    return float(factor) if factor is not None else None


def _plausible(code_row: dict, value: float) -> bool:
    lo, hi = code_row.get("plausible_low"), code_row.get("plausible_high")
    return (lo is None or value >= lo) and (hi is None or value <= hi)


def _when(item: dict, mode: str, now: datetime) -> tuple[str, str] | str:
    """(``when`` for the id + occurred_at, effective precision) or a skip reason."""
    if mode == DAY:
        raw = item.get("day")
        if not isinstance(raw, str) or len(raw) != 10:
            return "bad_time"
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            return "bad_time"
        if day.year < MIN_YEAR:
            return "bad_time"
        if day > (now + MAX_FUTURE).date():
            return "future"
        return day.isoformat(), "day"
    raw = item.get("at")
    if not isinstance(raw, str):
        return "bad_time"
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return "bad_time"
    if at.tzinfo is None:
        return "bad_time"  # a point needs its instant, never a guessed zone
    at = at.astimezone(UTC).replace(microsecond=0)
    if at.year < MIN_YEAR:
        return "bad_time"
    if at > now + MAX_FUTURE:
        return "future"
    return at.strftime("%Y-%m-%dT%H:%M:%SZ"), "datetime"


def _aggregate(item: dict, factor: float) -> dict | None | str:
    """The day's statistics in the canonical unit, None, or ``bad_aggregate``."""
    stats = item.get("stats")
    if stats is None:
        return None
    if not isinstance(stats, dict) or set(stats) - set(AGGREGATE_KEYS):
        return "bad_aggregate"
    out: dict = {}
    for key in AGGREGATE_KEYS:
        if key not in stats:
            continue
        value = _number(stats[key])
        if value is None:
            return "bad_aggregate"
        if key == "n":
            if value < 1 or value != int(value):
                return "bad_aggregate"
            out["n"] = int(value)
        else:
            out[key] = round(value * factor, 6)
    lo, hi = out.get("min"), out.get("max")
    if lo is not None and hi is not None and lo > hi:
        return "bad_aggregate"
    for key in ("mean", "last"):
        if out.get(key) is not None and (
            (lo is not None and out[key] < lo) or (hi is not None and out[key] > hi)
        ):
            return "bad_aggregate"
    return out or None


def _build_row(
    item: object,
    *,
    patient_id: str,
    source: str,
    device_meta: dict,
    codes: dict[str, dict],
    now: datetime,
) -> dict | str:
    """One validated ``clinical_records`` row, or a skip reason."""
    if not isinstance(item, dict):
        return "not_an_object"
    code = item.get("metric")
    metric = METRICS.get(code) if isinstance(code, str) else None
    code_row = codes.get(code) if metric else None
    if metric is None or code_row is None:
        return "unknown_metric"
    when = _when(item, metric.mode, now)
    if isinstance(when, str):
        return when
    at, precision = when
    value = _number(item.get("value"))
    if value is None:
        return "bad_value"
    factor = _factor(code_row, item.get("unit"))
    if factor is None:
        return "unit_unknown"
    canonical = round(value * factor, 6)
    if not _plausible(code_row, canonical):
        return "implausible"
    aggregate = _aggregate(item, factor) if metric.mode == DAY else None
    if aggregate == "bad_aggregate":
        return aggregate
    unit = item.get("unit") or code_row.get("unit_canonical")
    measured = {"code": code, "at": at, "value": canonical, "aggregate": aggregate}
    meta: dict = {
        "device": device_meta,
        "mode": metric.mode,
        # what was measured, nothing else: the same measurement → the same digest
        "digest": hashlib.sha256(
            json.dumps(measured, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()[:32],
    }
    if aggregate:
        meta["aggregate"] = aggregate
    return {
        "record_type": RECORD_TYPE,
        "code": code,
        "occurred_at": at,
        "value_num": value,
        "unit": unit,
        "value_canonical": canonical,
        "unit_canonical": code_row.get("unit_canonical"),
        "unit_ucum": metric.ucum,
        "effective_start": at if metric.mode == DAY else None,
        "effective_end": at if metric.mode == DAY else None,
        "effective_precision": precision,
        "result_status": "final",
        "extracted_by": fact_identity.device_family(source),
        "verification": DEVICE_VERIFICATION,
        "metadata_json": json.dumps(meta, ensure_ascii=False),
        "fhir_id": fact_identity.device_fact_id(patient_id, source=source, code=code, when=at),
    }


async def store(db, *, patient_id: str, source: str, device: dict, items: list) -> dict:
    """Store one connector batch for one patient. Idempotent.

    ``items``: ``{"metric": <fact code>, "value": <number>, "unit": <optional>,
    "at": <ISO instant with zone>}`` for a point metric, or ``{"metric", "value",
    "unit", "day": "YYYY-MM-DD", "stats": {"min", "max", "mean", "last", "n"}}``
    (``stats`` optional) for a day metric. Invalid items are skipped by reason
    code, never raised; a bad ``patient_id``, an unknown or inactive patient,
    a bad ``source`` or ``device`` raises ``ValueError`` before anything is written.

    Returns counts: ``inserted``, ``versioned``, ``unchanged``,
    ``kept_protected``, ``skipped`` ({reason: n}), plus ``device_id`` and
    ``provenance_id`` (None when nothing was written).
    """
    require_patient_id(patient_id)
    source = _check_source(source)
    device_row = _check_device(device)
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"at most {MAX_ITEMS} items per batch")
    if not await db.device_patient_active(patient_id=patient_id):
        raise ValueError("patient not found")  # a foreign / unknown patient: refused
    vocabulary = await db.fact_code_vocabulary()
    codes = {r["code"]: r for r in vocabulary if r["code"] in METRICS}
    stored_device = await db.upsert_device(device_row)
    device_meta = {
        "id": stored_device.id,
        "kind": stored_device.kind,
        "name": stored_device.name,
        **({"model": stored_device.model} if stored_device.model else {}),
    }
    now = _now()
    skipped: dict[str, int] = {}
    by_id: dict[str, dict] = {}
    for item in items:
        row = _build_row(
            item,
            patient_id=patient_id,
            source=source,
            device_meta=device_meta,
            codes=codes,
            now=now,
        )
        if isinstance(row, str):
            skipped[row] = skipped.get(row, 0) + 1
            continue
        if row["fhir_id"] in by_id:
            skipped["duplicate_in_batch"] = skipped.get("duplicate_in_batch", 0) + 1
        by_id[row["fhir_id"]] = row  # the last delivery of a measurement wins
    result = await db.store_device_facts(
        patient_id=patient_id,
        rows=list(by_id.values()),
        device_id=stored_device.id,
        agent=fact_identity.device_family(source),
    )
    out = {
        "inserted": result["inserted"],
        "versioned": result["versioned"],
        "unchanged": result["unchanged"],
        "kept_protected": result["kept_protected"],
        "skipped": skipped,
        "device_id": stored_device.id,
        "provenance_id": result["provenance_id"],
    }
    logger.info(
        "device_store: source=%s patient=%s inserted=%d versioned=%d unchanged=%d "
        "kept_protected=%d skipped=%d",
        source, patient_id[:8], out["inserted"], out["versioned"], out["unchanged"],
        out["kept_protected"], sum(skipped.values()),
    )  # fmt: skip
    return out
