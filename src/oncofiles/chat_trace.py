"""Encrypted per-turn chat trace, owner only, 7 days: the storage API (#1049).

The chat core (#1020) collects the steps of a turn (:mod:`oncofiles.chat.trace`)
and calls :func:`store` once per turn; the dashboard route
``GET /api/chat/trace`` calls :func:`read` after the chat ACL (caregiver only,
#867 helpers + ``_chat_caregiver_refusal``); the #856 export calls
:func:`export_row`. ``database._chat_trace`` only moves sealed rows.

* **Switch.** ``CHAT_TRACE_MODE`` (runtime env) = ``off`` (**default**, nothing
  collected or written) | ``owner`` (written, readable by the patient's
  caregiver only). Unknown → off + one warning. Infra turns it on for the
  maintainer first, like the chat itself.
* **Encryption.** AES-GCM with ``secrets_keys.chat_trace_key()`` (own purpose
  string, derived from the chat history key), associated data
  ``trace|<patient_id>|<trace_uuid>``: a payload copied onto any other row or
  patient never decrypts. No key → nothing stored (counter ``key_missing``).
* **Bounded.** At most ``trace.MAX_TRACE_BYTES`` of JSON per turn
  (``trace.bounded``); never a full prompt or a full tool result. The
  question and the answer stay in the chat history (#1022); the trace has only
  the ids.
* **Never logged.** Logs and counters carry codes and counts only; the trace
  is never in a server log, operator ``/readiness`` or the operator CLI.
* **Retention.** 7 days (maintainer decision 2026-11-29, /privacy): the
  ``chat_history_retention`` loop deletes older rows (``CHAT_RETENTION_MODE``,
  off until the infra check), and :func:`read` never returns an older trace.
* **Data rights.** Exported decrypted (:func:`export_row`) and erased with the
  patient (#856 registry).
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections import Counter
from datetime import UTC, datetime

from oncofiles.chat import trace as trace_mod
from oncofiles.chat_retention_sql import trace_cutoff

logger = logging.getLogger(__name__)

MODE_ENV = "CHAT_TRACE_MODE"
MODES = ("off", "owner")
DEFAULT_MODE = "off"
_MAGIC = b"OCT1"
_warned: set[str] = set()
_counters: Counter = Counter()


class ChatTraceUnavailableError(RuntimeError):
    """No key: nothing can be stored or read (``key_missing``)."""


def mode() -> str:
    """``CHAT_TRACE_MODE``; missing → off, unknown → off + one warning."""
    raw = os.environ.get(MODE_ENV, "").strip().lower()
    if not raw:
        return DEFAULT_MODE
    if raw not in MODES:
        if raw not in _warned:
            _warned.add(raw)
            logger.warning("%s: unknown value, treated as off", MODE_ENV)
        return DEFAULT_MODE
    return raw


def enabled() -> bool:
    return mode() == "owner"


def counters() -> dict[str, int]:
    return dict(sorted(_counters.items()))


def _reset_for_tests() -> None:
    _counters.clear()
    _warned.clear()


def canonical_trace_id(value) -> str | None:
    """The canonical lower-case UUID, or None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    return str(parsed) if str(parsed) == value else None


# ── crypto ──


def _key() -> bytes:
    from oncofiles.secrets_keys import ChatHistorySecretMissingError, chat_trace_key

    try:
        return chat_trace_key()
    except ChatHistorySecretMissingError as exc:
        raise ChatTraceUnavailableError("key_missing") from exc


def _aad(patient_id: str, trace_uuid: str) -> bytes:
    if not patient_id or not trace_uuid:
        raise ValueError("patient and trace required")
    return f"trace|{patient_id}|{trace_uuid}".encode()


def seal(trace: dict, patient_id: str, trace_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    raw = json.dumps(trace, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return _MAGIC + nonce + AESGCM(_key()).encrypt(nonce, raw, _aad(patient_id, trace_uuid))


def unseal(blob: bytes, patient_id: str, trace_uuid: str) -> dict:
    """Decrypt one trace; raises ``ValueError`` (malformed) or
    ``cryptography.exceptions.InvalidTag`` (wrong key / row / patient)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    blob = bytes(blob)
    if not blob.startswith(_MAGIC) or len(blob) < len(_MAGIC) + 12 + 16:
        raise ValueError("malformed")
    nonce = blob[len(_MAGIC) : len(_MAGIC) + 12]
    raw = AESGCM(_key()).decrypt(nonce, blob[len(_MAGIC) + 12 :], _aad(patient_id, trace_uuid))
    return json.loads(raw.decode("utf-8"))


def _open(row: dict, patient_id: str) -> dict | None:
    try:
        return unseal(row["trace_enc"], patient_id, row["trace_uuid"])
    except ChatTraceUnavailableError:
        _counters["read_key_missing"] += 1
        return None
    except Exception as exc:  # noqa: BLE001 - one bad row never breaks a read
        _counters["unreadable"] += 1
        logger.warning("chat_trace: unreadable row (%s)", type(exc).__name__)
        return None


# ── the storage API ──


async def store(db, *, patient_id: str, trace: dict) -> str | None:
    """Keep one turn's trace (bounded, sealed). Returns its trace id, or None
    when nothing was stored (off, no key, a failure). Never raises."""
    if not enabled():
        return None
    trace_uuid = canonical_trace_id(trace.get("trace_id"))
    if trace_uuid is None or not patient_id:
        _counters["invalid"] += 1
        return None
    try:
        body = seal(trace_mod.bounded(trace), patient_id, trace_uuid)
    except ChatTraceUnavailableError:
        _counters["key_missing"] += 1
        logger.warning("chat_trace: no key configured, trace not stored (key_missing)")
        return None
    try:
        await db.add_chat_trace(patient_id=patient_id, trace_uuid=trace_uuid, trace_enc=body)
    except Exception as exc:  # noqa: BLE001 - a trace never breaks the answer
        _counters["store_failed"] += 1
        logger.warning("chat_trace: store failed (%s)", type(exc).__name__)
        return None
    _counters["stored"] += 1
    return trace_uuid


async def read(db, *, patient_id: str, trace_id, now: datetime | None = None) -> dict | None:
    """The decrypted trace of one turn of THIS patient, written within the
    last 7 days; None for anything else (foreign, unknown, malformed, older,
    unreadable, tracing off)."""
    if not enabled():
        return None
    trace_uuid = canonical_trace_id(trace_id)
    if trace_uuid is None:
        return None
    row = await db.get_chat_trace(
        patient_id=patient_id,
        trace_uuid=trace_uuid,
        not_before=trace_cutoff(now or datetime.now(UTC)),
    )
    if row is None:
        return None
    data = _open(row, patient_id)
    if data is None:
        return None
    return {"trace_id": trace_uuid, "created_at": row["created_at"], "trace": data}


# ── data export (#856) ──

EXPORT_RAW_COLUMNS = ("trace_uuid", "trace_enc")


def export_row(row: dict, patient_id: str) -> dict:
    """One exported row: the readable columns plus ``trace`` (decrypted; None
    and ``trace_unreadable`` when it cannot be decrypted). ``trace_enc`` is
    dropped."""
    out = {k: v for k, v in row.items() if k != "trace_enc"}
    data = _open(row, patient_id) if row.get("trace_enc") is not None else None
    out["trace"] = data
    if data is None:
        out["trace_unreadable"] = True
    return out
