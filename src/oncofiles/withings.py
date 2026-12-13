"""Withings connector, personal use only (#1306, epic #762, on #1304).

Maintainer decision 2026-12-12: built for the maintainer's own record only,
with the maintainer's own Withings developer app (Start for Free plan). OFF by
default and never offered to other users. The Withings API terms restrict
using API data as input to an AI model (§11.2) and passing it to third
parties (§8.3); the maintainer accepted this for his own record. Read #1306
before opening this connector to anybody else.

Switches (runtime env, read at call time):

* ``WITHINGS_ENABLED`` (only the exact value ``true``), ``WITHINGS_CLIENT_ID``,
  ``WITHINGS_CLIENT_SECRET`` (env only, never logged) and the mandatory
  ``HOLDING_STORE_SECRET`` (state and token keys). Anything missing = off.
* ``WITHINGS_ALLOWED_PATIENTS``: comma list of patient slugs. Empty = nobody.
  For every other patient the routes are the app's unknown-path 404 and the
  dashboard card is hidden.
* ``WITHINGS_REDIRECT_URI`` (default ``<EN_SITE_URL>/oauth/withings/callback``),
  ``WITHINGS_PULL_HOURS`` (default 6), ``WITHINGS_INITIAL_DAYS`` (default 90).

OAuth2 (documented by Withings, developer.withings.com): the browser goes to
``account.withings.com/oauth2_user/authorize2`` with a signed, single-use,
session-bound ``state``; the callback exchanges the code (valid 30 s) at
``wbsapi.withings.net/v2/oauth2`` ``action=requesttoken``. The access token
lives three hours, the refresh token rotates on every refresh, so the new pair
is stored BEFORE the new access token is used. The tokens and the Withings
user id are sealed with AES-GCM (``secrets_keys.withings_token_key``, AAD
``withings|<patient_id>|<row_uuid>``). Withings has no token revoke for public
apps: a disconnect forgets the grant here (the person can also remove the app
in their Withings account); stored measurements stay.

Pull, not webhooks (phase one; TODO #1306: Notify webhooks later): the
``withings_pull`` lifespan loop wakes every ``INTERVAL_S`` and pulls each
connected grant whose ``next_pull_at`` is due:

* ``/measure action=getmeas`` (``category=1``, never the user's goals) since
  the last ``updatetime``: weight (1), diastolic (9) and systolic (10) blood
  pressure and body temperature (71) as point measurements, SpO2 (54) as one
  value per local day. Manual entries (``attrib`` 2 and 4) are skipped: they
  were not measured by a device. Fat (6 / 8), the pulse of a blood-pressure
  reading (11) and the ambiguous temperature (12) have no device code yet and
  are counted ``unsupported``.
* ``/v2/measure action=getactivity``: steps and active calories per day.
* ``/v2/sleep action=getsummary``: total sleep time per night (summed per day).

Every item goes through ``device_store.store`` (source ``withings``, device
"Withings"), which is idempotent. A Withings throttle (``status`` 601 or HTTP
429) or any other failure backs off (``BACKOFF_BASE_S`` doubling up to
``BACKOFF_MAX_S``); a rejected grant becomes ``needs_reauth`` (connect again).
Logs and answers carry codes and counts only, never a value or a token.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta

from oncofiles.interval_job import IntervalJob

logger = logging.getLogger(__name__)

SOURCE = "withings"
DEVICE = {"kind": "health_app", "name": "Withings"}
AUTHORIZE_URL = "https://account.withings.com/oauth2_user/authorize2"
API_BASE = "https://wbsapi.withings.net"  # tests point it at 127.0.0.1
SCOPES = "user.metrics,user.activity"
CALLBACK_PATH = "/oauth/withings/callback"

JOB_ID = "withings_pull"
INTERVAL_S = 15 * 60
DEFAULT_PULL_HOURS = 6
DEFAULT_INITIAL_DAYS = 90
MAX_INITIAL_DAYS = 730
WINDOW_DAYS = 30  # activity / sleep are asked for in windows of this many days
OVERLAP_DAYS = 2  # a day may still change after the pull that first saw it
MAX_PAGES = 50  # per request kind and pull (a never-ending ``more`` stops here)
MAX_DUE_PER_PASS = 20
HTTP_TIMEOUT_S = 30.0
REFRESH_MARGIN_S = 300
STATE_TTL_S = 600
BACKOFF_BASE_S = 30 * 60
BACKOFF_MAX_S = 24 * 3600

MEASTYPES = "1,9,10,54,71"
_POINT_TYPES = {1: "WEIGHT", 9: "BP_DIA", 10: "BP_SYS", 71: "TEMP"}
_SPO2_TYPE = 54
_MANUAL_ATTRIBS = frozenset({2, 4})
RATE_LIMIT_STATUS = 601
# envelope statuses that mean the grant is no longer valid (connect again)
AUTH_STATUSES = frozenset({100, 101, 102, 200, 283, 284, 286, 293, 294, 401})

STATUS_BY_CODE = {
    "withings_unavailable": 503,
    "session_required": 403,
    "not_connected": 409,
}

_counters: Counter = Counter()


def _count(name: str, n: int = 1) -> None:
    _counters[name] += n


def counters() -> dict[str, int]:
    return dict(_counters)


# ── configuration ────────────────────────────────────────────────────────


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def missing_settings() -> list[str]:
    """Names of the settings that keep the connector off (empty = on)."""
    from oncofiles.secrets_keys import HOLDING_STORE_SECRET_ENV, holding_store_secret_set

    out = []
    if _env("WITHINGS_ENABLED") != "true":
        out.append("WITHINGS_ENABLED")
    if not _env("WITHINGS_CLIENT_ID"):
        out.append("WITHINGS_CLIENT_ID")
    if not _env("WITHINGS_CLIENT_SECRET"):
        out.append("WITHINGS_CLIENT_SECRET")
    if not holding_store_secret_set():
        out.append(HOLDING_STORE_SECRET_ENV)
    return out


def enabled() -> bool:
    return not missing_settings()


def allowed_slugs() -> frozenset[str]:
    raw = _env("WITHINGS_ALLOWED_PATIENTS")
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(_env(name) or default)
    except ValueError:
        return default
    return min(max(value, lo), hi)


def pull_interval_s() -> int:
    return _int_env("WITHINGS_PULL_HOURS", DEFAULT_PULL_HOURS, 1, 24) * 3600


def initial_days() -> int:
    return _int_env("WITHINGS_INITIAL_DAYS", DEFAULT_INITIAL_DAYS, 1, MAX_INITIAL_DAYS)


def redirect_uri() -> str:
    from oncofiles import config

    return _env("WITHINGS_REDIRECT_URI") or f"{config.EN_SITE_URL}{CALLBACK_PATH}"


async def patient_allowed(db, patient_id: str | None) -> bool:
    """The connector is on AND this active patient's slug is listed."""
    if not patient_id or not enabled():
        return False
    slugs = allowed_slugs()
    if not slugs:
        return False
    patient = await db.get_patient(patient_id)
    return bool(patient and patient.is_active and (patient.slug or "").lower() in slugs)


def allowed_patient_ids(patients) -> list[str]:
    """Ids of the given patients the connector serves (no DB; ``/api/patients``)."""
    if not enabled():
        return []
    slugs = allowed_slugs()
    return [
        p.patient_id
        for p in patients
        if p.is_active and (getattr(p, "slug", "") or "").lower() in slugs
    ]


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


# ── OAuth state (signed, single use, bound to the dashboard session) ─────

_consumed_states: dict[str, float] = {}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _state_sig(body: str) -> str:
    from oncofiles.secrets_keys import withings_state_key

    return _b64(hmac.new(withings_state_key(), body.encode(), hashlib.sha256).digest())


def make_state(patient_id: str, session_tid: str, *, now: float | None = None) -> str:
    payload = {
        "pid": patient_id,
        "tid": session_tid,
        "ts": int(time.time() if now is None else now),
        "n": secrets.token_hex(8),
    }
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_state_sig(body)}"


def verify_state(state: object, *, now: float | None = None) -> dict | None:
    """The payload of a valid, unexpired, unused state (consumed now), else None."""
    if not isinstance(state, str) or len(state) > 512 or state.count(".") != 1:
        return None
    body, sig = state.split(".")
    try:
        good = hmac.compare_digest(sig, _state_sig(body))
    except Exception:  # noqa: BLE001 - no key = no state
        return None
    if not good:
        return None
    try:
        payload = json.loads(_unb64(body))
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    pid, tid, ts = payload.get("pid"), payload.get("tid"), payload.get("ts")
    if not (isinstance(pid, str) and pid and isinstance(tid, str) and tid):
        return None
    if not isinstance(ts, int) or isinstance(ts, bool):
        return None
    t = time.time() if now is None else now
    if ts > t + 60 or t - ts > STATE_TTL_S:
        return None
    for key in [k for k, exp in _consumed_states.items() if exp <= t]:
        _consumed_states.pop(key, None)
    digest = hashlib.sha256(state.encode()).hexdigest()
    if digest in _consumed_states:
        return None
    _consumed_states[digest] = ts + STATE_TTL_S
    return payload


def authorize_url(state: str) -> str:
    from urllib.parse import urlencode

    query = urlencode(
        {
            "response_type": "code",
            "client_id": _env("WITHINGS_CLIENT_ID"),
            "scope": SCOPES,
            "redirect_uri": redirect_uri(),
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


# ── sealed tokens ────────────────────────────────────────────────────────

_MAGIC = b"ow1"


def _aad(patient_id: str, row_uuid: str) -> bytes:
    return f"withings|{patient_id}|{row_uuid}".encode()


def seal_tokens(tokens: dict, patient_id: str, row_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import withings_token_key

    nonce = os.urandom(12)
    plain = json.dumps(tokens, separators=(",", ":"), sort_keys=True).encode()
    return (
        _MAGIC
        + nonce
        + AESGCM(withings_token_key()).encrypt(nonce, plain, _aad(patient_id, row_uuid))
    )


def open_tokens(blob, patient_id: str, row_uuid: str) -> dict | None:
    """The tokens, or None when the blob cannot be read (counted, never raised)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import withings_token_key

    try:
        raw = bytes(blob)
        if not raw.startswith(_MAGIC) or len(raw) < len(_MAGIC) + 12 + 16:
            raise ValueError("malformed")
        nonce = raw[len(_MAGIC) : len(_MAGIC) + 12]
        plain = AESGCM(withings_token_key()).decrypt(
            nonce, raw[len(_MAGIC) + 12 :], _aad(patient_id, row_uuid)
        )
        tokens = json.loads(plain)
        if not isinstance(tokens, dict) or not tokens.get("refresh_token"):
            raise ValueError("malformed")
        return tokens
    except Exception as exc:  # noqa: BLE001 - an unreadable row is a reconnect
        _count("token_unreadable")
        logger.warning("withings: unreadable tokens (%s)", type(exc).__name__)
        return None


# ── the Withings API (form POST, ``{status, body}`` envelope) ────────────


class WithingsError(Exception):
    """A failed Withings call; ``code`` is one of the pull result codes."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


async def _post(path: str, data: dict, *, access_token: str | None = None) -> dict:
    import httpx

    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False) as client:
            resp = await client.post(f"{API_BASE}{path}", data=data, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("withings: request failed (%s)", type(exc).__name__)
        raise WithingsError("network") from None
    if resp.status_code == 429:
        raise WithingsError("rate_limited")
    if resp.status_code == 401:
        raise WithingsError("needs_reauth")
    if resp.status_code != 200:
        logger.warning("withings: HTTP %d", resp.status_code)
        raise WithingsError("api_error")
    try:
        envelope = resp.json()
    except ValueError:
        raise WithingsError("malformed") from None
    if not isinstance(envelope, dict):
        raise WithingsError("malformed")
    status = envelope.get("status")
    if status == 0:
        body = envelope.get("body")
        if not isinstance(body, dict):
            raise WithingsError("malformed")
        return body
    if status == RATE_LIMIT_STATUS:
        raise WithingsError("rate_limited")
    if status in AUTH_STATUSES:
        raise WithingsError("needs_reauth")
    logger.warning("withings: envelope status %s", status if isinstance(status, int) else "?")
    raise WithingsError("api_error")


def _token_pair(body: dict, now: datetime) -> dict:
    """The stored token dict from a ``requesttoken`` body (types checked)."""
    access, refresh = body.get("access_token"), body.get("refresh_token")
    if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
        raise WithingsError("malformed")
    expires_in = body.get("expires_in")
    if isinstance(expires_in, bool) or not isinstance(expires_in, int) or expires_in <= 0:
        expires_in = 3 * 3600
    userid = body.get("userid")
    scope = body.get("scope")
    return {
        "access_token": access,
        "refresh_token": refresh,
        "userid": str(userid) if isinstance(userid, (str, int)) else "",
        "scope": scope if isinstance(scope, str) else "",
        "expires_at": _iso(now + timedelta(seconds=expires_in)),
    }


async def exchange_code(code: str) -> dict:
    body = await _post(
        "/v2/oauth2",
        {
            "action": "requesttoken",
            "grant_type": "authorization_code",
            "client_id": _env("WITHINGS_CLIENT_ID"),
            "client_secret": _env("WITHINGS_CLIENT_SECRET"),
            "code": code,
            "redirect_uri": redirect_uri(),
        },
    )
    return _token_pair(body, _now())


async def refresh_tokens(refresh_token: str) -> dict:
    body = await _post(
        "/v2/oauth2",
        {
            "action": "requesttoken",
            "grant_type": "refresh_token",
            "client_id": _env("WITHINGS_CLIENT_ID"),
            "client_secret": _env("WITHINGS_CLIENT_SECRET"),
            "refresh_token": refresh_token,
        },
    )
    tokens = _token_pair(body, _now())
    return tokens


async def _pages(path: str, params: dict, list_key: str, token: str) -> tuple[list, dict]:
    """Every row of a paginated action (``more`` / ``offset``) and the first body."""
    rows: list = []
    first: dict = {}
    offset = None
    for page in range(MAX_PAGES):
        data = dict(params)
        if offset is not None:
            data["offset"] = offset
        body = await _post(path, data, access_token=token)
        if page == 0:
            first = body
        chunk = body.get(list_key) or []
        if not isinstance(chunk, list):
            raise WithingsError("malformed")
        rows.extend(chunk)
        more, offset = body.get("more"), body.get("offset")
        if not more or isinstance(offset, bool) or not isinstance(offset, int):
            break
    else:
        _count("page_cap")
    return rows, first


# ── mapping to device_store items (pure) ─────────────────────────────────


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _zone(name):
    from zoneinfo import ZoneInfo

    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - an unknown zone falls back to UTC
            return UTC
    return UTC


def map_measures(groups: list, default_tz: str | None) -> tuple[list[dict], Counter]:
    """``getmeas`` groups → point items + one SpO2 item per local day."""
    items: list[dict] = []
    skipped: Counter = Counter()
    spo2: dict[str, list[float]] = {}
    for group in groups:
        if not isinstance(group, dict):
            skipped["malformed"] += 1
            continue
        if group.get("category") not in (1, None):
            skipped["not_a_measure"] += 1
            continue
        if _int(group.get("attrib")) in _MANUAL_ATTRIBS:
            skipped["manual_entry"] += 1
            continue
        when = _int(group.get("date"))
        measures = group.get("measures")
        if when is None or not isinstance(measures, list):
            skipped["malformed"] += 1
            continue
        try:
            at = datetime.fromtimestamp(when, UTC)
        except (OverflowError, OSError, ValueError):
            skipped["malformed"] += 1
            continue
        for m in measures:
            mtype = _int(m.get("type")) if isinstance(m, dict) else None
            value, unit = (_int(m.get("value")), _int(m.get("unit"))) if mtype else (None, None)
            if mtype is None or value is None or unit is None or not -12 <= unit <= 12:
                skipped["malformed"] += 1
                continue
            real = round(value * (10.0**unit), 6)
            if mtype in _POINT_TYPES:
                items.append({"metric": _POINT_TYPES[mtype], "value": real, "at": at.isoformat()})
            elif mtype == _SPO2_TYPE:
                day = at.astimezone(_zone(group.get("timezone") or default_tz)).date().isoformat()
                spo2.setdefault(day, []).append(real)
            else:
                skipped["unsupported"] += 1
    for day, values in sorted(spo2.items()):
        mean = round(sum(values) / len(values), 3)
        items.append(
            {
                "metric": "SPO2",
                "value": mean,
                "day": day,
                "stats": {"min": min(values), "max": max(values), "mean": mean, "n": len(values)},
            }
        )
    return items, skipped


def _ymd(value) -> str | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def map_activity(rows: list) -> tuple[list[dict], Counter]:
    """``getactivity`` rows → steps and active energy per day (the largest
    row of a day when Withings sends several, never a sum of two sources)."""
    steps: dict[str, float] = {}
    energy: dict[str, float] = {}
    skipped: Counter = Counter()
    for row in rows:
        day = _ymd(row.get("date")) if isinstance(row, dict) else None
        if day is None:
            skipped["malformed"] += 1
            continue
        s, c = _number(row.get("steps")), _number(row.get("calories"))
        if s is not None:
            steps[day] = max(steps.get(day, 0.0), s)
        if c is not None:
            energy[day] = max(energy.get(day, 0.0), c)
    items = [{"metric": "STEPS", "value": v, "day": d} for d, v in sorted(steps.items())]
    items += [{"metric": "ACTIVE_ENERGY", "value": v, "day": d} for d, v in sorted(energy.items())]
    return items, skipped


def map_sleep(rows: list) -> tuple[list[dict], Counter]:
    """``getsummary`` series → total sleep hours per day (naps summed; a
    series seen twice, e.g. in two overlapping windows, counts once)."""
    totals: dict[str, float] = {}
    counts: Counter = Counter()
    skipped: Counter = Counter()
    seen: set[tuple[int, int]] = set()
    for row in rows:
        if isinstance(row, dict):
            span = (_int(row.get("startdate")), _int(row.get("enddate")))
            if None not in span:
                if span in seen:
                    skipped["duplicate"] += 1
                    continue
                seen.add(span)
        day = _ymd(row.get("date")) if isinstance(row, dict) else None
        data = row.get("data") if isinstance(row, dict) else None
        seconds = _number(data.get("total_sleep_time")) if isinstance(data, dict) else None
        if day is None or seconds is None or seconds < 0:
            skipped["malformed"] += 1
            continue
        totals[day] = totals.get(day, 0.0) + seconds
        counts[day] += 1
    items = [
        {
            "metric": "SLEEP_DURATION",
            "value": round(sec / 3600, 3),
            "day": d,
            "stats": {"n": counts[d]},
        }
        for d, sec in sorted(totals.items())
        if sec > 0
    ]
    return items, skipped


# ── one pull ─────────────────────────────────────────────────────────────


def _windows(start: date, end: date) -> list[tuple[str, str]]:
    out = []
    cursor = start
    while cursor <= end:
        stop = min(cursor + timedelta(days=WINDOW_DAYS - 1), end)
        out.append((cursor.isoformat(), stop.isoformat()))
        cursor = stop + timedelta(days=1)
    return out


async def _store(db, patient_id: str, items: list[dict]) -> dict:
    from oncofiles import device_store

    totals = Counter()
    for start in range(0, len(items), device_store.MAX_ITEMS):
        result = await device_store.store(
            db,
            patient_id=patient_id,
            source=SOURCE,
            device=dict(DEVICE),
            items=items[start : start + device_store.MAX_ITEMS],
        )
        for key in ("inserted", "versioned", "unchanged", "kept_protected"):
            totals[key] += int(result.get(key) or 0)
        totals["store_skipped"] += sum((result.get("skipped") or {}).values())
    return dict(totals)


async def _fresh_access_token(db, row: dict, tokens: dict, now: datetime) -> str:
    """The access token, refreshed (and the new pair stored first) when due."""
    expires = _parse_iso(tokens.get("expires_at")) or _parse_iso(row.get("access_expires_at"))
    if expires is not None and expires > now + timedelta(seconds=REFRESH_MARGIN_S):
        return tokens["access_token"]
    fresh = await refresh_tokens(tokens["refresh_token"])
    fresh["userid"] = fresh.get("userid") or tokens.get("userid", "")
    stored = await db.update_withings_tokens(
        patient_id=row["patient_id"],
        row_uuid=row["row_uuid"],
        tokens_enc=seal_tokens(fresh, row["patient_id"], row["row_uuid"]),
        access_expires_at=fresh["expires_at"],
    )
    if not stored:  # disconnected meanwhile: use nothing
        raise WithingsError("needs_reauth")
    _count("refreshed")
    return fresh["access_token"]


def _backoff_s(failures: int) -> int:
    return min(BACKOFF_MAX_S, BACKOFF_BASE_S * (2 ** max(0, failures - 1)))


async def pull_connection(db, row: dict, counts: Counter, *, now: datetime | None = None) -> str:
    """Pull one grant (a ``due_withings_connections`` row); returns the result code."""
    now = now or _now()
    pid, row_uuid = row["patient_id"], row["row_uuid"]
    failures = int(row.get("consecutive_failures") or 0)
    tokens = open_tokens(row.get("tokens_enc"), pid, row_uuid)
    if tokens is None:
        await db.finish_withings_pull(
            patient_id=pid, row_uuid=row_uuid, result="token_unreadable",
            counts_json="{}", now=_iso(now), next_pull_at=None,
            consecutive_failures=failures + 1, status="needs_reauth",
        )  # fmt: skip
        return "token_unreadable"
    detail: Counter = Counter()
    try:
        token = await _fresh_access_token(db, row, tokens, now)
        since = row.get("meas_lastupdate")
        if not isinstance(since, int):
            since = int((now - timedelta(days=initial_days())).timestamp())
        groups, first = await _pages(
            "/measure",
            {"action": "getmeas", "meastypes": MEASTYPES, "category": 1, "lastupdate": since},
            "measuregrps",
            token,
        )
        updatetime = _int(first.get("updatetime"))
        items, skipped = map_measures(groups, first.get("timezone"))
        detail.update(skipped)
        through = None
        if row.get("synced_through_date"):
            try:
                through = date.fromisoformat(row["synced_through_date"])
            except ValueError:
                through = None
        today = now.date()
        start = (
            through - timedelta(days=OVERLAP_DAYS)
            if through
            else today - timedelta(days=initial_days())
        )
        activity, sleep = [], []
        for lo, hi in _windows(min(start, today), today):
            rows, _ = await _pages(
                "/v2/measure",
                {"action": "getactivity", "startdateymd": lo, "enddateymd": hi,
                 "data_fields": "steps,calories"},
                "activities",
                token,
            )  # fmt: skip
            activity.extend(rows)
            rows, _ = await _pages(
                "/v2/sleep",
                {"action": "getsummary", "startdateymd": lo, "enddateymd": hi,
                 "data_fields": "total_sleep_time"},
                "series",
                token,
            )  # fmt: skip
            sleep.extend(rows)
        for mapped, skipped in (map_activity(activity), map_sleep(sleep)):
            items.extend(mapped)
            detail.update(skipped)
        stored = await _store(db, pid, items)
    except WithingsError as exc:
        code = exc.code
        counts[code] += 1
        reauth = code == "needs_reauth"
        retry_at = None if reauth else _iso(now + timedelta(seconds=_backoff_s(failures + 1)))
        await db.finish_withings_pull(
            patient_id=pid, row_uuid=row_uuid, result=code, counts_json="{}",
            now=_iso(now),
            next_pull_at=retry_at,
            consecutive_failures=failures + 1,
            status="needs_reauth" if reauth else None,
        )  # fmt: skip
        logger.warning("withings: pull %s failures=%d", code, failures + 1)
        return code
    except ValueError as exc:  # device_store: the patient is gone or inactive
        counts["patient_inactive"] += 1
        logger.warning("withings: store refused (%s)", type(exc).__name__)
        await db.finish_withings_pull(
            patient_id=pid, row_uuid=row_uuid, result="patient_inactive", counts_json="{}",
            now=_iso(now), next_pull_at=_iso(now + timedelta(seconds=BACKOFF_MAX_S)),
            consecutive_failures=failures + 1,
        )  # fmt: skip
        return "patient_inactive"
    summary = {**stored, "items": len(items), **{f"skipped_{k}": v for k, v in detail.items()}}
    await db.finish_withings_pull(
        patient_id=pid, row_uuid=row_uuid, result="ok",
        counts_json=json.dumps(summary, sort_keys=True), now=_iso(now),
        next_pull_at=_iso(now + timedelta(seconds=pull_interval_s())),
        consecutive_failures=0,
        meas_lastupdate=updatetime if updatetime is not None else since,
        synced_through_date=today.isoformat(),
    )  # fmt: skip
    counts["pulled"] += 1
    counts["items"] += len(items)
    counts["inserted"] += stored.get("inserted", 0)
    counts["versioned"] += stored.get("versioned", 0)
    logger.info(
        "withings: pull ok items=%d inserted=%d versioned=%d unchanged=%d",
        len(items), stored.get("inserted", 0), stored.get("versioned", 0),
        stored.get("unchanged", 0),
    )  # fmt: skip
    return "ok"


async def run_pass(db, semaphore: asyncio.Semaphore | None = None) -> Counter:
    """One pass over the due grants of listed patients (counts only)."""
    counts: Counter = Counter()
    if not enabled():
        counts["disabled"] = 1
        return counts
    slugs = allowed_slugs()
    async with semaphore or nullcontext():
        due = await db.due_withings_connections(now=_iso(_now()), limit=MAX_DUE_PER_PASS)
    counts["due"] = len(due)
    for row in due:
        if (row.get("slug") or "").lower() not in slugs:
            counts["not_allowed"] += 1
            continue
        async with semaphore or nullcontext():
            try:
                await pull_connection(db, row, counts)
            except Exception as exc:  # noqa: BLE001 - one patient never stops the pass
                counts["internal"] += 1
                logger.error("withings: pull failed (%s)", type(exc).__name__)
    return counts


def summarize(c: dict[str, int]) -> dict[str, int]:
    return {
        "due": c.get("due", 0),
        "pulled": c.get("pulled", 0),
        "items": c.get("items", 0),
        "inserted": c.get("inserted", 0),
        "rate_limited": c.get("rate_limited", 0),
        "needs_reauth": c.get("needs_reauth", 0),
        "errors": sum(
            c.get(k, 0) for k in ("network", "api_error", "malformed", "internal",
                                  "patient_inactive")
        ),
    }  # fmt: skip


WITHINGS_PULL = IntervalJob(JOB_ID, INTERVAL_S, summarize=summarize)
JOBS = {JOB_ID: WITHINGS_PULL}


async def withings_pull_iteration(db, semaphore: asyncio.Semaphore):
    return await run_pass(db, semaphore)


async def withings_pull_loop(db, semaphore: asyncio.Semaphore, *, grace_s: float | None = None):
    await WITHINGS_PULL.loop(lambda: withings_pull_iteration(db, semaphore), grace_s=grace_s)


def _reset_for_tests() -> None:
    WITHINGS_PULL.reset()
    _consumed_states.clear()
    _counters.clear()


# ── dashboard: status, connect, callback, disconnect ─────────────────────


def _owner_hash(email: str | None) -> str | None:
    from oncofiles.secrets_keys import caller_email_hash

    return caller_email_hash(email or "")


async def _audit(db, patient_id: str, action: str, email: str | None, data: dict) -> None:
    from oncofiles.models import ActivityLogEntry

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="withings",
                agent_id="dashboard",
                tool_name=f"withings_{action}",
                input_summary=json.dumps(
                    {"caller_email_hash": _owner_hash(email), **data}, sort_keys=True
                ),
                output_summary=json.dumps({"result": "ok"}),
                status="ok",
                tags=json.dumps(["withings", action]),
            )
        )
    except Exception as exc:  # noqa: BLE001 - the action stands without the audit row
        logger.warning("withings: audit write failed (%s)", type(exc).__name__)


async def status(db, patient_id: str) -> dict:
    """The dashboard card: state, times and the last pull (counts only)."""
    row = await db.get_withings_connection(patient_id=patient_id) or {}
    try:
        last = json.loads(row.get("last_pull_json") or "null")
    except ValueError:
        last = None
    return {
        "status": row.get("status") or "not_connected",
        "connected_at": row.get("connected_at"),
        "last_pull_at": row.get("last_pull_at"),
        "last_pull_result": row.get("last_pull_result"),
        "last_pull": last if isinstance(last, dict) else None,
        "next_pull_at": row.get("next_pull_at"),
    }


async def complete_connect(db, *, patient_id: str, code: str, email: str | None) -> str:
    """Exchange the code and store the sealed grant. Returns a result code
    (``connected`` or a ``WithingsError`` code)."""
    if not isinstance(code, str) or not code or len(code) > 512:
        return "malformed"
    try:
        tokens = await exchange_code(code)
    except WithingsError as exc:
        _count(f"connect_{exc.code}")
        logger.warning("withings: code exchange %s", exc.code)
        return exc.code
    row_uuid = str(uuid.uuid4())
    now = _now()
    await db.store_withings_connection(
        patient_id=patient_id,
        row_uuid=row_uuid,
        tokens_enc=seal_tokens(tokens, patient_id, row_uuid),
        access_expires_at=tokens["expires_at"],
        granted_scope=tokens.get("scope", "")[:200],
        connected_by_hash=_owner_hash(email),
        now=_iso(now),
    )
    _count("connected")
    await _audit(db, patient_id, "connect", email, {})
    logger.info("withings: connected")
    return "connected"


async def disconnect(db, *, patient_id: str, email: str | None) -> dict:
    """Forget the grant here (Withings offers public apps no revoke; the
    person can remove the app in their Withings account). Data is kept."""
    changed = await db.disconnect_withings(patient_id=patient_id, now=_iso(_now()))
    _count("disconnected")
    await _audit(db, patient_id, "disconnect", email, {"changed": changed})
    return {"ok": True, "changed": changed}
