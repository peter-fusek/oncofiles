"""Direct-to-consumer genetics: storage + import (#1455, #1456, epic #1454).

Personal use only (maintainer decision 2026-12-16): built for the maintainer's
own record. OFF by default and never offered to other users; ``/privacy`` and
``CONSENT_VERSION`` are unchanged, so the maintainer decides before opening it
to anybody else.

Switches (runtime env, read at call time):

* ``DTC_GENETICS_ENABLED`` (only the exact value ``true``) and the mandatory
  ``HOLDING_STORE_SECRET`` (the payload key). Anything missing = off: the
  routes are the app's unknown-path 404.
* ``DTC_GENETICS_ALLOWED_PATIENTS``: comma list of patient slugs. Empty =
  nobody. Every other patient gets the same unknown-path 404 after the ACL.

The input is one capture of the provider's results pages, format
``oncofiles.dtc_capture.v1`` (``FORMAT``)::

    {"format": "oncofiles.dtc_capture.v1", "provider": "dnaera",
     "captured_at": "<ISO>", "source": "<text>", "list_text": "<list page>",
     "result_links": <int>,
     "results": {"<PROVIDER_CODE>": {"path_category": "<seg1>/<seg2>",
                 "ok": true, "parts": {"main": "<text>", "tab:<Name>": "<text>"}}}}

Rsids and genotypes ARE stored (maintainer decision on #1455), but only inside
the WHOLE uploaded JSON, sealed with AES-GCM in
``genetic_test_snapshots.payload_enc`` (``secrets_keys.dtc_genetics_payload_key``,
AAD ``dtc|<patient_id>|<row_uuid>``). No column holds an rsID or a genotype in
clear. The parse is deterministic (no model, no network, no DB, run in a worker
thread under caps) and reads only what the list page prints: per result the
title (the first line of ``parts.main`` that the list page prints as a title)
and the line printed right under that title on the list page (the status).
Nothing else of the text is interpreted. No ``documents`` row is created, so
the payload never reaches ``llm_input`` or any extractor, chat or index; this
module imports no model client (AST lock in its tests).

Re-import: the same bytes (sha256) answer ``already_imported``; a capture older
than the newest stored one is refused (``older_than_latest``, keeps the history
linear); a new capture is diffed per provider code (new / changed / unchanged
/ missing). A result the new capture no longer lists stays live (``missing``
history row, nothing deleted, #734).

Logs and answers carry codes and counts only, never a title, a code or text.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

FORMAT = "oncofiles.dtc_capture.v1"
PROVIDERS = ("dnaera",)
STATUSES = ("variant_found", "variant_not_found", "other")
CATEGORIES = (
    "health_risk",
    "carrier_status",
    "drug_response",
    "traits",
    "wellness",
    "ancestry",
    "other",
)
# the whole printed status (stripped, case-folded) → status code; else "other"
_STATUS_TEXT = {"variant found": "variant_found", "variant not found": "variant_not_found"}
# first path segment, folded (no diacritics, lower case, separators → spaces) →
# category. Document-reading data: the provider prints Slovak or English.
CATEGORY_ALIASES: dict[str, str] = {
    "health": "health_risk",
    "health risk": "health_risk",
    "health risks": "health_risk",
    "zdravie": "health_risk",
    "zdravotne rizika": "health_risk",
    "zdravotne predispozicie": "health_risk",
    "predispozicie": "health_risk",
    "carrier": "carrier_status",
    "carrier status": "carrier_status",
    "nosicstvo": "carrier_status",
    "drug response": "drug_response",
    "pharmacogenetics": "drug_response",
    "pharmacogenomics": "drug_response",
    "farmakogenetika": "drug_response",
    "lieky": "drug_response",
    "traits": "traits",
    "vlastnosti": "traits",
    "wellness": "wellness",
    "nutrition": "wellness",
    "fitness": "wellness",
    "sport": "wellness",
    "vyziva": "wellness",
    "ancestry": "ancestry",
    "povod": "ancestry",
    "predkovia": "ancestry",
    # the first provider's URL category slugs (folded), as seen in a capture
    "medications": "drug_response",
    "intolerances": "health_risk",
    "health other": "health_risk",
    "heart and blood vessels": "health_risk",
    "mental and neurological health": "health_risk",
    "oncology": "health_risk",
    "beauty": "traits",
    "sport predispositions": "wellness",
    "nutrition and health": "wellness",
    "vitamins and minerals": "wellness",
}

# ── caps (security review: bounded parse in a worker thread) ─────────────
UPLOAD_MAX_BYTES = 32 * 1024 * 1024
MAX_RESULTS = 2000
MAX_PARTS_PER_RESULT = 30
LIST_TEXT_MAX_CHARS = 4_000_000
PART_MAX_CHARS = 1_000_000
SOURCE_MAX_CHARS = 500
PATH_MAX_CHARS = 300
PART_NAME_MAX_CHARS = 100
TITLE_MAX_CHARS = 300
READ_DEADLINE_S = 60.0
PARSE_TIMEOUT_S = 60.0
CAPTURED_MIN = datetime(2000, 1, 1, tzinfo=UTC)
_CODE_RE = re.compile(r"[A-Z0-9_]{1,64}")
_TOP_KEYS = frozenset(
    {"format", "provider", "captured_at", "source", "list_text", "result_links", "results"}
)
_RESULT_KEYS = frozenset({"path_category", "ok", "parts"})

# result code → HTTP status of the routes
STATUS_BY_CODE = {
    "dtc_genetics_unavailable": 503,
    "already_imported": 200,
    "older_than_latest": 409,
    "busy": 429,
    "body_too_large": 413,
    "parse_timeout": 503,
}

_import_lock = asyncio.Lock()


class CaptureError(ValueError):
    """A capture refused before anything is stored; ``code`` is the reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ── configuration ────────────────────────────────────────────────────────


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def missing_settings() -> list[str]:
    """Names of the settings that keep the import off (empty = on)."""
    from oncofiles.secrets_keys import HOLDING_STORE_SECRET_ENV, holding_store_secret_set

    out = []
    if _env("DTC_GENETICS_ENABLED") != "true":
        out.append("DTC_GENETICS_ENABLED")
    if not holding_store_secret_set():
        out.append(HOLDING_STORE_SECRET_ENV)
    return out


def enabled() -> bool:
    return not missing_settings()


def allowed_slugs() -> frozenset[str]:
    raw = _env("DTC_GENETICS_ALLOWED_PATIENTS")
    return frozenset(s.strip().lower() for s in raw.split(",") if s.strip())


async def patient_allowed(db, patient_id: str | None) -> bool:
    """The import is on AND this active patient's slug is listed."""
    if not patient_id or not enabled():
        return False
    slugs = allowed_slugs()
    if not slugs:
        return False
    patient = await db.get_patient(patient_id)
    return bool(patient and patient.is_active and (patient.slug or "").lower() in slugs)


def allowed_patient_ids(patients) -> list[str]:
    """Ids of the given (own) patients the feature serves (no DB;
    ``/api/patients`` ``genetics_patients``, #1459): the card asks
    ``GET /api/genetics`` only for these."""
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


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── sealed payload ───────────────────────────────────────────────────────

_MAGIC = b"od1"


def _aad(patient_id: str, row_uuid: str) -> bytes:
    return f"dtc|{patient_id}|{row_uuid}".encode()


def seal_payload(raw: bytes, patient_id: str, row_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import dtc_genetics_payload_key

    nonce = os.urandom(12)
    return (
        _MAGIC
        + nonce
        + AESGCM(dtc_genetics_payload_key()).encrypt(nonce, bytes(raw), _aad(patient_id, row_uuid))
    )


def open_payload(blob, patient_id: str, row_uuid: str) -> bytes | None:
    """The uploaded bytes, or None when the blob cannot be opened (never raised)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import dtc_genetics_payload_key

    try:
        raw = bytes(blob)
        if not raw.startswith(_MAGIC) or len(raw) < len(_MAGIC) + 12 + 16:
            raise ValueError("malformed")
        nonce = raw[len(_MAGIC) : len(_MAGIC) + 12]
        return AESGCM(dtc_genetics_payload_key()).decrypt(
            nonce, raw[len(_MAGIC) + 12 :], _aad(patient_id, str(row_uuid))
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable payload is reported, not raised
        logger.warning("dtc_genetics: unreadable payload (%s)", type(exc).__name__)
        return None


def export_row(row: dict, patient_id: str) -> dict:
    """One exported ``genetic_test_snapshots`` row (#856): the readable columns
    plus ``payload`` (the capture, decrypted and parsed back to JSON) and
    ``payload_unreadable`` when it cannot be opened. ``payload_enc`` and
    ``row_uuid`` are dropped."""
    out = {k: v for k, v in row.items() if k not in ("payload_enc", "row_uuid")}
    plain = open_payload(row.get("payload_enc") or b"", patient_id, row.get("row_uuid") or "")
    payload = None
    if plain is not None:
        try:
            payload = json.loads(plain)
        except ValueError:
            plain = None
    out["payload"] = payload
    if plain is None:
        out["payload_unreadable"] = True
    return out


# ── parse (pure, no I/O) ─────────────────────────────────────────────────


def parse_json_strict(raw: bytes):
    """``json.loads`` refusing duplicate keys and non-finite numbers (too deep
    nesting ends as ``RecursionError`` → ``invalid_json``)."""

    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise CaptureError("duplicate_key")
            out[key] = value
        return out

    def no_constant(_name):
        raise CaptureError("non_finite_number")

    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CaptureError("invalid_json") from exc
    try:
        return json.loads(text, object_pairs_hook=pairs, parse_constant=no_constant)
    except CaptureError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CaptureError("invalid_json") from exc


def fold(text: str) -> str:
    """Case-folded, without diacritics, separators as single spaces."""
    decomposed = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[-_]+", " ", plain).split())


def category_for(path: str | None) -> str:
    if not path:
        return "other"
    first = path.split("/", 1)[0]
    return CATEGORY_ALIASES.get(fold(first), "other")


def status_for(printed: str | None) -> str:
    if not printed:
        return "other"
    return _STATUS_TEXT.get(" ".join(printed.split()).casefold(), "other")


def _is_status_line(line: str) -> bool:
    return status_for(line) != "other"


@dataclass
class ListIndex:
    """The list page as stripped non-empty lines with their positions."""

    lines: list[str]
    positions: dict[str, list[int]] = field(default_factory=dict)

    @classmethod
    def build(cls, list_text: str) -> ListIndex:
        lines = [ln.strip() for ln in list_text.splitlines()]
        lines = [ln for ln in lines if ln]
        positions: dict[str, list[int]] = {}
        for i, ln in enumerate(lines):
            if len(ln) <= TITLE_MAX_CHARS:
                positions.setdefault(ln, []).append(i)
        return cls(lines, positions)

    def next_line(self, title: str) -> str | None:
        """The line printed right under ``title`` when the title is printed once."""
        found = self.positions.get(title) or []
        if len(found) != 1 or found[0] + 1 >= len(self.lines):
            return None
        return self.lines[found[0] + 1]

    def title_in(self, main: str) -> str | None:
        """The first line of the result page printed as a title on the list:
        preferably one with a known status under it, else any list line that
        is not itself a status."""
        candidates = []
        for ln in main.splitlines():
            ln = ln.strip()
            if ln and ln in self.positions and not _is_status_line(ln):
                candidates.append(ln)
        for ln in candidates:
            nxt = self.next_line(ln)
            if nxt is not None and _is_status_line(nxt):
                return ln
        return candidates[0] if candidates else None


@dataclass
class ParsedCapture:
    provider: str
    captured_at: str
    results: list[dict]
    counts: dict[str, int]


def _text(value, cap: int, code: str, *, required: bool = False) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise CaptureError(code)
    if len(value) > cap:
        raise CaptureError("string_too_long")
    return value


def _captured_at(value) -> str:
    if not isinstance(value, str) or len(value) > 40:
        raise CaptureError("bad_captured_at")
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise CaptureError("bad_captured_at") from exc
    if when.tzinfo is None:
        raise CaptureError("bad_captured_at")
    if when < CAPTURED_MIN or when > _now() + timedelta(days=1):
        raise CaptureError("bad_captured_at")
    return _iso(when)


def parse_capture(raw: bytes) -> ParsedCapture:
    """The capture's results, deterministic; raises ``CaptureError`` with a code."""
    if len(raw) > UPLOAD_MAX_BYTES:
        raise CaptureError("body_too_large")
    data = parse_json_strict(raw)
    if not isinstance(data, dict):
        raise CaptureError("not_an_object")
    if set(data) - _TOP_KEYS:
        raise CaptureError("unknown_field")
    if data.get("format") != FORMAT:
        raise CaptureError("unknown_format")
    provider = data.get("provider")
    if provider not in PROVIDERS:
        raise CaptureError("unknown_provider")
    captured_at = _captured_at(data.get("captured_at"))
    _text(data.get("source"), SOURCE_MAX_CHARS, "bad_source")
    list_text = _text(data.get("list_text"), LIST_TEXT_MAX_CHARS, "bad_list_text", required=True)
    links = data.get("result_links")
    if links is not None and (isinstance(links, bool) or not isinstance(links, int) or links < 0):
        raise CaptureError("bad_result_links")
    results = data.get("results")
    if not isinstance(results, dict) or not results:
        raise CaptureError("no_results")
    if len(results) > MAX_RESULTS:
        raise CaptureError("too_many_results")

    index = ListIndex.build(list_text)
    counts = {
        "results": len(results),
        "not_ok": 0,
        "without_title": 0,
        "without_status": 0,
        "status_other": 0,
    }
    out: list[dict] = []
    for code, item in results.items():
        if not _CODE_RE.fullmatch(code):
            raise CaptureError("bad_provider_code")
        if not isinstance(item, dict) or set(item) - _RESULT_KEYS:
            raise CaptureError("bad_result")
        path = _text(item.get("path_category"), PATH_MAX_CHARS, "bad_result")
        ok = item.get("ok")
        if ok is not None and not isinstance(ok, bool):
            raise CaptureError("bad_result")
        parts = item.get("parts") or {}
        if not isinstance(parts, dict) or len(parts) > MAX_PARTS_PER_RESULT:
            raise CaptureError("bad_result")
        for name, text in parts.items():
            if len(name) > PART_NAME_MAX_CHARS or not (name == "main" or name.startswith("tab:")):
                raise CaptureError("bad_part")
            _text(text, PART_MAX_CHARS, "bad_part", required=True)
        if ok is False:
            counts["not_ok"] += 1
        title = index.title_in(parts.get("main") or "")
        printed = index.next_line(title) if title else None
        status = status_for(printed)
        counts["without_title"] += title is None
        counts["without_status"] += printed is None
        counts["status_other"] += status == "other"
        out.append(
            {
                "provider_code": code,
                "category_path": path,
                "category": category_for(path),
                "title_printed": title,
                "status_printed": printed,
                "status": status,
            }
        )
    out.sort(key=lambda r: r["provider_code"])
    return ParsedCapture(provider, captured_at, out, counts)


# ── import + list ────────────────────────────────────────────────────────


async def import_capture(db, patient_id: str, raw: bytes, *, email: str | None = None) -> dict:
    """Parse (worker thread), then store one sealed snapshot + its diff.

    Returns ``{"ok": True, ...counts}``, ``{"ok": True, "code":
    "already_imported"}`` or ``{"ok": False, "code": <reason>}``."""
    if not enabled():
        return {"ok": False, "code": "dtc_genetics_unavailable"}
    sha = hashlib.sha256(raw).hexdigest()
    try:
        async with asyncio.timeout(PARSE_TIMEOUT_S):
            parsed = await asyncio.to_thread(parse_capture, raw)
    except CaptureError as exc:
        logger.info("dtc_genetics: capture refused code=%s", exc.code)
        return {"ok": False, "code": exc.code}
    except TimeoutError:
        return {"ok": False, "code": "parse_timeout"}
    if _import_lock.locked():
        return {"ok": False, "code": "busy"}
    async with _import_lock:
        known = await db.dtc_snapshot_by_sha(patient_id=patient_id, content_sha256=sha)
        if known:
            return {
                "ok": True,
                "code": "already_imported",
                "snapshot_id": known["id"],
                "captured_at": known["captured_at"],
            }
        latest = await db.dtc_latest_snapshot(patient_id=patient_id, provider=parsed.provider)
        if latest and parsed.captured_at < latest["captured_at"]:
            return {"ok": False, "code": "older_than_latest"}
        from oncofiles.secrets_keys import caller_email_hash

        row_uuid = str(uuid.uuid4())
        stored = await db.store_dtc_snapshot(
            patient_id=patient_id,
            provider=parsed.provider,
            captured_at=parsed.captured_at,
            imported_at=_iso(_now()),
            content_sha256=sha,
            row_uuid=row_uuid,
            payload_enc=seal_payload(raw, patient_id, row_uuid),
            results=parsed.results,
            created_by_hash=caller_email_hash(email or "") if email else None,
        )
    result = {
        "ok": True,
        "code": "imported",
        "captured_at": parsed.captured_at,
        "parse": parsed.counts,
        **stored,
    }
    logger.info(
        "dtc_genetics: imported results=%d new=%d changed=%d unchanged=%d missing=%d",
        parsed.counts["results"],
        stored["new"],
        stored["changed"],
        stored["unchanged"],
        stored["missing"],
    )
    await _audit(db, patient_id, email, {k: v for k, v in result.items() if k != "ok"})
    return result


async def _audit(db, patient_id: str, email: str | None, data: dict) -> None:
    from oncofiles.models import ActivityLogEntry
    from oncofiles.secrets_keys import caller_email_hash

    try:
        await db.insert_activity_log(
            ActivityLogEntry(
                patient_id=patient_id,
                session_id="dtc_genetics",
                agent_id="dashboard",
                tool_name="dtc_genetics_import",
                input_summary=json.dumps(
                    {"caller_email_hash": caller_email_hash(email or "")}, sort_keys=True
                ),
                output_summary=json.dumps(data, sort_keys=True),
                status="ok",
                tags=json.dumps(["dtc_genetics", "import"]),
            )
        )
    except Exception as exc:  # noqa: BLE001 - the import stands without the audit row
        logger.warning("dtc_genetics: audit write failed (%s)", type(exc).__name__)


async def overview(db, patient_id: str) -> dict:
    """Counts per category and status and the last snapshot (no title, no text)."""
    by_category: dict[str, dict[str, int]] = {}
    by_status = {s: 0 for s in STATUSES}
    total = 0
    for row in await db.dtc_counts(patient_id=patient_id):
        n = int(row["n"])
        total += n
        bucket = by_category.setdefault(row["category"], {s: 0 for s in STATUSES})
        bucket[row["status"]] = bucket.get(row["status"], 0) + n
        by_status[row["status"]] = by_status.get(row["status"], 0) + n
    latest = None
    for provider in PROVIDERS:
        snap = await db.dtc_latest_snapshot(patient_id=patient_id, provider=provider)
        if snap and (latest is None or snap["captured_at"] > latest["captured_at"]):
            latest = snap
    return {
        "results": total,
        "by_status": by_status,
        "by_category": by_category,
        "snapshots": await db.dtc_snapshot_count(patient_id=patient_id),
        "last_snapshot": (
            {
                "provider": latest["provider"],
                "captured_at": latest["captured_at"],
                "imported_at": latest["imported_at"],
                "result_count": latest["result_count"],
            }
            if latest
            else None
        ),
    }


# ── read side: the MCP tool and the dashboard card (#1458, #1459) ─────────

NOTE = "Consumer DNA test result: a predisposition, not a diagnosis. Discuss with a doctor."
NOTE_SK = "Výsledok spotrebiteľského DNA testu: predispozícia, nie diagnóza. Poraďte sa s lekárom."
QUERY_MAX_CHARS = 100
ITEM_KEYS = (
    "provider",
    "provider_code",
    "title_printed",
    "status",
    "status_printed",
    "status_label",
    "category",
    "first_seen",
    "last_seen",
    "new_since_last_import",
    "changed_since_last_import",
    "missing_in_last_import",
)


def filter_error(category: str | None, status: str | None, query: str | None) -> dict | None:
    """A refusal (code + param) for a filter value outside the vocabulary, else None."""
    if category is not None and category not in CATEGORIES:
        return {"error": "invalid_value", "param": "category", "allowed": list(CATEGORIES)}
    if status is not None and status not in STATUSES:
        return {"error": "invalid_value", "param": "status", "allowed": list(STATUSES)}
    if query is not None and len(query) > QUERY_MAX_CHARS:
        return {"error": "too_long", "param": "query"}
    return None


def _day(iso: str | None) -> str | None:
    return iso[:10] if iso else None


def _labels(domain: str, code: str) -> dict:
    from oncofiles import vocab

    return {lang: vocab.label(domain, code, lang) for lang in ("sk", "en")}


async def items(
    db,
    patient_id: str,
    *,
    category: str | None = None,
    status: str | None = None,
    query: str | None = None,
) -> dict:
    """THIS patient's results grouped by category (sequential reads).

    Printed fields and codes only: never the sealed payload, an rsID or a
    genotype. ``new_since_last_import`` / ``changed_since_last_import`` come
    from the history of the provider's newest snapshot and are set only when
    an earlier snapshot exists (a first import marks nothing as new);
    ``missing_in_last_import`` = the newest snapshot no longer lists it (the
    row stays, nothing is deleted). ``query`` matches ``title_printed``
    case-insensitively (folded, diacritics ignored)."""
    latest: dict[str, dict] = {}
    changes: dict[str, dict[int, str]] = {}
    earlier: dict[str, bool] = {}
    for provider in PROVIDERS:
        snap = await db.dtc_latest_snapshot(patient_id=patient_id, provider=provider)
        if not snap:
            continue
        latest[provider] = snap
        earlier[provider] = (
            await db.dtc_provider_snapshot_count(patient_id=patient_id, provider=provider) > 1
        )
        changes[provider] = await db.dtc_snapshot_changes(
            patient_id=patient_id, snapshot_id=int(snap["id"])
        )
    needle = fold(query) if query else ""
    out: list[dict] = []
    for row in await db.dtc_item_rows(patient_id=patient_id):
        if category is not None and row["category"] != category:
            continue
        if status is not None and row["status"] != status:
            continue
        if needle and needle not in fold(row["title_printed"] or ""):
            continue
        provider = row["provider"]
        snap = latest.get(provider)
        change = changes.get(provider, {}).get(int(row["id"]))
        has_earlier = earlier.get(provider, False)
        out.append(
            {
                "provider": provider,
                "provider_code": row["provider_code"],
                "title_printed": row["title_printed"],
                "status": row["status"],
                "status_printed": row["status_printed"],
                "status_label": _labels("dtc_status", row["status"]),
                "category": row["category"],
                "first_seen": _day(row["first_seen_at"]),
                "last_seen": _day(row["last_seen_at"]),
                "new_since_last_import": has_earlier and change == "new",
                "changed_since_last_import": has_earlier and change == "changed",
                "missing_in_last_import": bool(
                    snap and int(row["last_seen_snapshot_id"]) != int(snap["id"])
                ),
            }
        )
    order = {c: i for i, c in enumerate(CATEGORIES)}
    status_order = {s: i for i, s in enumerate(STATUSES)}
    groups: dict[str, list[dict]] = {}
    for item in out:
        groups.setdefault(item["category"], []).append(item)
    for group in groups.values():
        group.sort(
            key=lambda i: (
                status_order.get(i["status"], 99),
                fold(i["title_printed"] or ""),
                i["provider_code"],
            )
        )
    newest = max(latest.values(), key=lambda s: s["captured_at"]) if latest else None
    return {
        "note": NOTE,
        "note_sk": NOTE_SK,
        "filters": {"category": category, "status": status, "query": query},
        "count": len(out),
        "new_count": sum(1 for i in out if i["new_since_last_import"]),
        "changed_count": sum(1 for i in out if i["changed_since_last_import"]),
        "last_import": (
            {
                "provider": newest["provider"],
                "captured_at": newest["captured_at"],
                "imported_at": newest["imported_at"],
            }
            if newest
            else None
        ),
        "groups": [
            {"category": cat, "label": _labels("dtc_category", cat), "items": groups[cat]}
            for cat in sorted(groups, key=lambda c: order.get(c, 99))
        ],
    }


def card_payload(answer: dict) -> dict:
    """The dashboard card's part of ``GET /api/genetics`` (#1459): the tool's
    items as one flat list (the card groups them) plus the fixed note."""
    return {
        "items": [item for group in answer["groups"] for item in group["items"]],
        "note": answer["note"],
        "note_sk": answer["note_sk"],
        "new_count": answer["new_count"],
        "changed_count": answer["changed_count"],
    }
