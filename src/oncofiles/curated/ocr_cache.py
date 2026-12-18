"""Persistent OCR cache of the curated ingest: never read the same page twice (#1137).

Two sources of an earlier reading, both used by ``tools.curated.cached_extract``:

1. **The preview's reading.** A curated preview (dry run) OCRs every inbox page
   and the real run used to reuse it only through an in-memory dict, so a
   deploy or restart in between read every page again. Now each fresh VISION
   reading (the only kind that costs model work) is sealed into
   ``ocr_cache_entries`` (AES-GCM, ``secrets_keys.ocr_cache_key``, associated
   data ``ocr_cache|<patient_id>|<row_uuid>|<sha256>|<ocr key>``). Dry runs write
   nothing to Drive, so the inbox sidecar cannot carry it; the DB is the one
   place that survives a restart.
2. **The trial's holding reading (#950).** A document a welcome@ trial sent is
   read once by ``holding_extract`` into ``document_pages`` (model
   ``holding-local``). It records, next to the held file's sha256, its OCR key
   and its page metadata (``holding.ocr``); after the Drive move the curated
   run finds the same bytes in the inbox and reuses those pages.

Safety rules (both sources):

* Reused only for the SAME source bytes (SHA-256 of the downloaded content
  equals the stored one), the SAME OCR configuration (``ocr_key``: OCR_VERSION
  with its variant suffixes, the per-call OCR mode, the retry mode, the
  orientation mode, the model id, the canonical file extension, the mime type
  and the text-layer threshold) and the SAME patient (rows and holding
  documents are loaded for that patient only; the associated data binds the
  patient, so a row copied elsewhere never decrypts). A changed byte, a
  version bump, another mode or another patient is a miss.
* A hit is re-checked by the #815 name rule (``pre_extraction_exclusion``)
  before it is returned: a name that would refuse the file never gets a
  reading. A row that does not decrypt, or a holding text whose digest differs
  from the recorded one, is a miss (fail closed, never a guess).
* Only successful vision readings are stored; failures never are.
* No DB call in the worker thread: ``load`` runs on the event loop before the
  run, ``save`` after it; the worker only decrypts.

Retention (a reproducible technical cache, never the patient's documents;
RUNBOOK lifecycle; #734 SQL allowlist): after a successful REAL run the rows it
consumed are deleted (the transcription now lives in the Drive sidecar), and
after any run rows older than ``TTL_DAYS`` are deleted; older rows are never
read. Without ``HOLDING_STORE_SECRET`` nothing is stored or read from the
table (the holding reuse needs no key: its pages are already stored).

Telemetry, counts only: ``counters()`` (process totals, operator
``/readiness.ocr_cache``) and ``RunCache.counts`` (the run report's
``ocr_cache``): ``hits`` (a reading reused from memory or the table),
``misses`` (a fresh vision reading no cache could serve) and
``reused_holding``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

SCHEMA = "ocr-cache-v1"
TTL_DAYS = 3  # the preview is valid 24 h; a little slack for a paused loop
_MAGIC = b"OC1"
_EXT_CANON = {"jpeg": "jpg", "tiff": "tif"}

# Extraction fields kept next to the text (never the per-run telemetry:
# orientation calls and retried pages are zero for a reused reading).
META_FIELDS = (
    "method",
    "pages",
    "engine",
    "handwritten",
    "handwritten_pages",
    "rotation",
    "rotation_source",
    "chart_pages",
    "rotated_region_pages",
    "ocr_version",
    "rotated_stamp_pages",
    "handwritten_doubtful_pages",
    "text_layer_ignored",
    "turned_read_pages",
    "turned_tried_pages",
)

LIST_FIELDS = (
    "handwritten_pages",
    "rotation",
    "rotation_source",
    "chart_pages",
    "rotated_region_pages",
    "rotated_stamp_pages",
    "handwritten_doubtful_pages",
    "turned_read_pages",
    "turned_tried_pages",
)

_lock = threading.Lock()
_counts = {"hits": 0, "misses": 0, "reused_holding": 0}


def counters() -> dict:
    """Process totals since start (counts only)."""
    with _lock:
        return dict(_counts)


def reset_counters() -> None:
    with _lock:
        for k in _counts:
            _counts[k] = 0


def note(kind: str, run: RunCache | None = None) -> None:
    with _lock:
        _counts[kind] += 1
    if run is not None:
        run.counts[kind] += 1


def canonical_ext(name: str) -> str:
    from oncofiles.curated import extract as extract_mod

    ext = extract_mod._ext(name)
    return _EXT_CANON.get(ext, ext)


def ocr_key(name: str, mime_type: str, min_text_chars: int) -> str:
    """The OCR configuration a reading of ``name`` would be made with now."""
    from oncofiles.curated import extract as extract_mod

    parts = {
        "schema": SCHEMA,
        **extract_mod.ingest_config(),
        "ext": canonical_ext(name),
        "mime": (mime_type or "").lower(),
        "min_text_chars": int(min_text_chars),
    }
    blob = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def meta_of(ex) -> dict:
    return {f: getattr(ex, f) for f in META_FIELDS}


def text_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def from_cached(text: str, meta: dict):
    """An ``Extraction`` from a stored reading: the model asked nothing in this
    run (orientation calls zero, no retried page)."""
    from oncofiles.curated import extract as extract_mod
    from oncofiles.curated import orientation

    kw = {f: meta[f] for f in META_FIELDS if f in meta}
    for f in LIST_FIELDS:
        kw[f] = list(kw.get(f) or [])
    method = kw.pop("method")
    pages = int(kw.pop("pages"))
    engine = kw.pop("engine")
    return extract_mod.Extraction(
        text,
        method,
        pages,
        engine,
        orientation=orientation.tally(kw["rotation_source"], 0),
        **kw,
    )


def holding_text(pages: list[str]) -> str:
    """The reading's text as the extractor joined it (page markers)."""
    return "\n\n".join(f"<!-- page {i} -->\n{p.strip()}" for i, p in enumerate(pages, 1))


def holding_record(ex, *, name: str, mime_type: str, min_text_chars: int = 100) -> dict | None:
    """What ``holding_extract`` stores as ``holding.ocr`` for one successful
    single-batch vision reading (None otherwise: nothing to reuse)."""
    if ex is None or not ex.ok or ex.method != "vision":
        return None
    return {
        "key": ocr_key(name, mime_type, min_text_chars),
        "text_sha256": text_digest(ex.text),
        "meta": meta_of(ex),
    }


# ── sealing ─────────────────────────────────────────────────────────────


def _aad(patient_id: str, row_uuid: str, sha: str, key: str) -> bytes:
    return f"ocr_cache|{patient_id}|{row_uuid}|{sha}|{key}".encode()


def available() -> bool:
    from oncofiles import secrets_keys

    try:
        secrets_keys.ocr_cache_key()
    except Exception:  # noqa: BLE001 - unset secret = no persistent cache
        return False
    return True


def seal(patient_id: str, row_uuid: str, sha: str, key: str, text: str, meta: dict) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles import secrets_keys

    raw = json.dumps({"text": text, "meta": meta}, separators=(",", ":")).encode()
    nonce = os.urandom(12)
    aes = AESGCM(secrets_keys.ocr_cache_key())
    return _MAGIC + nonce + aes.encrypt(nonce, raw, _aad(patient_id, row_uuid, sha, key))


def unseal(patient_id: str, row_uuid: str, sha: str, key: str, blob: bytes) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles import secrets_keys

    if not blob or not bytes(blob).startswith(_MAGIC):
        raise ValueError("not an OCR cache entry")
    blob = bytes(blob)
    nonce = blob[len(_MAGIC) : len(_MAGIC) + 12]
    aes = AESGCM(secrets_keys.ocr_cache_key())
    raw = aes.decrypt(nonce, blob[len(_MAGIC) + 12 :], _aad(patient_id, row_uuid, sha, key))
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        raise ValueError("malformed OCR cache entry")
    return data


# ── one run ─────────────────────────────────────────────────────────────


@dataclass
class RunCache:
    """The cache of ONE patient for ONE curated run (built on the event loop
    by ``load``, used by the worker thread, written back by ``save``)."""

    patient_id: str
    persist: bool = False
    rows: dict = field(default_factory=dict)  # (sha, key) -> sealed row
    holding: dict = field(default_factory=dict)  # (sha, key) -> (text, meta)
    new: dict = field(default_factory=dict)  # (sha, key) -> (text, meta)
    consumed: set = field(default_factory=set)  # row ids hit in this run
    counts: dict = field(default_factory=lambda: {"hits": 0, "misses": 0, "reused_holding": 0})

    def lookup(self, name: str, mime_type: str, sha: str, key: str):
        """``(Extraction, origin)`` with origin ``table`` | ``holding``, or None."""
        from oncofiles.curated import llm_input

        if llm_input.pre_extraction_exclusion(name, mime_type):
            return None  # the extractor refuses this name; never hand it a reading
        row = self.rows.get((sha, key))
        if row is not None:
            try:
                data = unseal(self.patient_id, row["row_uuid"], sha, key, row["entry_enc"])
                ex = from_cached(data["text"], data["meta"])
            except Exception as exc:  # noqa: BLE001 - unreadable = miss, never a guess
                logger.info("ocr cache: row unreadable (%s)", type(exc).__name__)
            else:
                self.consumed.add(int(row["id"]))
                return ex, "table"
        found = self.holding.get((sha, key))
        if found is not None:
            text, meta = found
            try:
                return from_cached(text, meta), "holding"
            except Exception as exc:  # noqa: BLE001
                logger.info("ocr cache: holding reading unusable (%s)", type(exc).__name__)
        return None

    def touch(self, sha: str, key: str) -> None:
        """A reading served from memory: its persisted row is consumed too."""
        row = self.rows.get((sha, key))
        if row is not None:
            self.consumed.add(int(row["id"]))

    def record(self, sha: str, key: str, ex) -> None:
        if self.persist and ex.ok and ex.method == "vision":
            self.new[(sha, key)] = (ex.text, meta_of(ex))


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def _holding_entries(db, patient_id: str) -> dict:
    from oncofiles.holding_extract import HOLDING_MODEL

    out: dict = {}
    for row in await db.holding_ocr_sources(patient_id=patient_id):
        try:
            holding = (json.loads(row["structured_metadata"] or "{}") or {}).get("holding") or {}
            ocr = holding.get("ocr") or {}
            sha, key, meta = holding.get("sha256"), ocr.get("key"), ocr.get("meta")
            if not (isinstance(sha, str) and isinstance(key, str) and isinstance(meta, dict)):
                continue
            pages = await db.get_ocr_pages(int(row["id"]), patient_id=patient_id)
            if not pages or any(p.get("model") != HOLDING_MODEL for p in pages):
                continue
            texts = [p.get("extracted_text") or "" for p in pages]
            if len(texts) != int(meta.get("pages") or -1):
                continue
            text = holding_text(texts)
            if text_digest(text) != ocr.get("text_sha256"):
                continue  # the stored pages are not exactly that reading
            out[(sha, key)] = (text, meta)
        except Exception as exc:  # noqa: BLE001 - one bad row never stops the run
            logger.info("ocr cache: holding row skipped (%s)", type(exc).__name__)
    return out


async def load(db, patient_id: str, *, now: datetime | None = None) -> RunCache:
    """Before a curated run (event loop). Never raises."""
    cache = RunCache(patient_id=patient_id, persist=available())
    now = now or datetime.now(UTC)
    try:
        if cache.persist:
            since = _iso(now - timedelta(days=TTL_DAYS))
            for row in await db.ocr_cache_rows(patient_id=patient_id, since=since):
                cache.rows[(row["source_sha256"], row["ocr_key"])] = row
        cache.holding = await _holding_entries(db, patient_id)
    except Exception as exc:  # noqa: BLE001 - no cache, never a failed run
        logger.warning("ocr cache: load failed (%s)", type(exc).__name__)
    return cache


async def save(
    db, cache: RunCache | None, *, real_run: bool, ok: bool, now: datetime | None = None
) -> None:
    """After a curated run (event loop): new readings in, consumed rows of a
    successful real run and expired rows out. Never raises."""
    if cache is None or not cache.persist:
        return
    pid = cache.patient_id
    now = now or datetime.now(UTC)
    try:
        for (sha, key), (text, meta) in cache.new.items():
            row_uuid = str(uuid.uuid4())
            await db.put_ocr_cache_entry(
                patient_id=pid,
                source_sha256=sha,
                ocr_key=key,
                row_uuid=row_uuid,
                entry_enc=seal(pid, row_uuid, sha, key, text, meta),
            )
        deleted = 0
        if real_run and ok and cache.consumed:
            deleted += await db.delete_ocr_cache_entries(patient_id=pid, ids=sorted(cache.consumed))
        deleted += await db.delete_expired_ocr_cache(
            patient_id=pid, before=_iso(now - timedelta(days=TTL_DAYS))
        )
        logger.info(
            "ocr cache: patient %s stored=%d deleted=%d %s",
            pid[:4],
            len(cache.new),
            deleted,
            cache.counts,
        )
    except Exception as exc:  # noqa: BLE001 - the cache never fails a run
        logger.warning("ocr cache: save failed (%s)", type(exc).__name__)
