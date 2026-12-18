"""Artifact registry rules (#1408, epic #1386 stage 1, migration 133).

A *builder* makes a tool with AI: a Claude artifact that reads Oncofiles live,
a small app, a Claude Code script. The registry records such a tool per
patient: a title, an https link, which MCP client registered it (from the
verified token, never from the caller's words), the stable fact ids
(``clinical_records.fhir_id``) it shows, and append-only versions, each with
an optional source text sealed at rest.

* **Attribution, never access.** The ``artifact_id`` (the public uuid) an
  artifact passes along only says which registry row it claims to be. It
  never grants anything: access always comes from the caller's token or OAuth
  grant (``_resolve_patient_id``). An unknown or foreign id is ``not_found``.
* **Off by default.** ``ARTIFACT_REGISTRY_ENABLED`` (runtime env, only the
  exact value ``true``): while off the tools are hidden from ``tools/list``
  (``tool_surface.FEATURE_GATED_TOOLS``), refuse with ``feature_disabled``, and
  the dashboard list answers ``{"enabled": false}``.
* **Source sealed.** AES-GCM with ``secrets_keys.artifact_source_key()``
  (derived from the mandatory ``HOLDING_STORE_SECRET``), associated data
  ``artifact|<patient_id>|<row_uuid>``: a blob copied onto another row or
  patient never decrypts. Without the secret a source is refused
  (``source_key_missing``), never stored in clear. The source is never
  logged; it is exported decrypted and erased with the patient (#856).
* **Nothing deleted** (#734): archiving sets ``status = 'archived'``;
  versions are append-only.

Logs carry codes and counts only, never a title, a link, a source or an id
of the patient.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

ENABLED_ENV = "ARTIFACT_REGISTRY_ENABLED"

STATUSES = ("active", "archived")
# usage.CLIENT_KINDS (a test keeps them equal); anything unverified is 'other'
CLIENT_KINDS = ("claude", "chatgpt", "loopback", "bearer", "stdio", "other")

MAX_TITLE_CHARS = 120
MAX_URL_CHARS = 2048
MAX_NOTE_CHARS = 500
MAX_SOURCE_BYTES = 256 * 1024
MAX_FACT_IDS = 200
MAX_ARTIFACTS_PER_PATIENT = 200
MAX_VERSIONS_PER_ARTIFACT = 500
LIST_MAX = 200

_MAGIC = b"OAR1"
_FACT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOST_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$"
)


class ArtifactError(ValueError):
    """A refused input: a code and, where useful, the field name (never a value)."""

    def __init__(self, code: str, field: str | None = None, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.field = field
        self.detail = detail

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"error": self.code}
        if self.field:
            out["field"] = self.field
        if self.detail:
            out["detail"] = self.detail
        return out


def enabled() -> bool:
    return os.environ.get(ENABLED_ENV, "").strip() == "true"


# ── validation ─────────────────────────────────────────────────────────────


def _text(field: str, value: Any, max_chars: int, *, required: bool) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ArtifactError("missing_field", field)
        return None
    if not isinstance(value, str):
        raise ArtifactError("invalid_value", field, "text expected")
    value = " ".join(value.split())
    if len(value) > max_chars:
        raise ArtifactError("too_long", field, f"at most {max_chars} characters")
    return value


def title(value: Any) -> str:
    return _text("title", value, MAX_TITLE_CHARS, required=True)  # type: ignore[return-value]


def note(value: Any) -> str | None:
    return _text("note", value, MAX_NOTE_CHARS, required=False)


def url(value: Any) -> str | None:
    """An absolute https URL with a host name, no credentials, no whitespace or
    control characters, at most ``MAX_URL_CHARS``; None when not given."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str):
        raise ArtifactError("invalid_value", "url", "text expected")
    value = value.strip()
    if len(value) > MAX_URL_CHARS:
        raise ArtifactError("too_long", "url", f"at most {MAX_URL_CHARS} characters")
    if _CONTROL_RE.search(value) or any(c.isspace() for c in value) or "\\" in value:
        raise ArtifactError("invalid_url", "url")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise ArtifactError("invalid_url", "url") from exc
    if parts.scheme != "https" or not parts.hostname:
        raise ArtifactError("invalid_url", "url", "an https link is required")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ArtifactError("invalid_url", "url", "no credentials in the link")
    if not _HOST_RE.match(parts.hostname) or port == 0:
        raise ArtifactError("invalid_url", "url")
    return value


def fact_ids(value: Any) -> list[str] | None:
    """Stable fact ids (lower-case UUIDs), de-duplicated in order; None when
    not given. Ownership is checked against the DB by the caller."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [v for v in value.split(",") if v.strip()]
    if not isinstance(value, list):
        raise ArtifactError("invalid_value", "fact_ids", "a list of fact ids expected")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _FACT_ID_RE.match(item.strip().lower()):
            raise ArtifactError("invalid_value", "fact_ids", "stable fact ids (fhir_id) expected")
        fid = item.strip().lower()
        if fid not in out:
            out.append(fid)
    if len(out) > MAX_FACT_IDS:
        raise ArtifactError("too_many", "fact_ids", f"at most {MAX_FACT_IDS}")
    return out


def source(value: Any) -> str | None:
    if value is None or (isinstance(value, str) and value == ""):
        return None
    if not isinstance(value, str):
        raise ArtifactError("invalid_value", "source", "text expected")
    if len(value.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ArtifactError("too_long", "source", f"at most {MAX_SOURCE_BYTES} bytes")
    return value


def artifact_uuid(value: Any) -> str | None:
    """The canonical lower-case uuid, or None for anything else."""
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value.strip())
    except (ValueError, AttributeError):
        return None
    return str(parsed) if str(parsed) == value.strip().lower() else None


def client_kind() -> str:
    """The verified MCP client kind of this call; 'other' when unknown."""
    try:
        from oncofiles.persistent_oauth import caller_client_kind

        kind = caller_client_kind()
    except Exception:
        kind = ""
    return kind if kind in CLIENT_KINDS else "other"


# ── crypto ─────────────────────────────────────────────────────────────────


class SourceKeyMissingError(RuntimeError):
    """``HOLDING_STORE_SECRET`` is unset: no source can be sealed or opened."""


def _key() -> bytes:
    from oncofiles.secrets_keys import HoldingStoreSecretMissingError, artifact_source_key

    try:
        return artifact_source_key()
    except HoldingStoreSecretMissingError as exc:
        raise SourceKeyMissingError("source_key_missing") from exc


def source_available() -> bool:
    try:
        _key()
    except SourceKeyMissingError:
        return False
    return True


def _aad(patient_id: str, row_uuid: str) -> bytes:
    if not patient_id or not row_uuid:
        raise ValueError("patient and row required")
    return f"artifact|{patient_id}|{row_uuid}".encode()


def seal(text: str, patient_id: str, row_uuid: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    return (
        _MAGIC
        + nonce
        + AESGCM(_key()).encrypt(nonce, text.encode("utf-8"), _aad(patient_id, row_uuid))
    )


def unseal(blob: bytes, patient_id: str, row_uuid: str) -> str:
    """Decrypt one source; raises ``ValueError`` (malformed),
    ``SourceKeyMissingError`` or ``cryptography.exceptions.InvalidTag``."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    blob = bytes(blob)
    if not blob.startswith(_MAGIC) or len(blob) < len(_MAGIC) + 12 + 16:
        raise ValueError("malformed")
    nonce = blob[len(_MAGIC) : len(_MAGIC) + 12]
    raw = AESGCM(_key()).decrypt(nonce, blob[len(_MAGIC) + 12 :], _aad(patient_id, row_uuid))
    return raw.decode("utf-8")


def sealed_source(text: str | None, patient_id: str) -> dict:
    """Columns of a new version row: ``row_uuid`` and, with a source, the
    sealed blob, its sha256 and byte length. Raises ``SourceKeyMissingError``
    when a source is given without a key."""
    row_uuid = str(uuid.uuid4())
    out: dict[str, Any] = {
        "row_uuid": row_uuid,
        "source_enc": None,
        "source_sha256": None,
        "source_bytes": None,
    }
    if text is not None:
        raw = text.encode("utf-8")
        out["source_enc"] = seal(text, patient_id, row_uuid)
        out["source_sha256"] = hashlib.sha256(raw).hexdigest()
        out["source_bytes"] = len(raw)
    return out


def open_source(row: dict, patient_id: str) -> tuple[str | None, bool]:
    """``(text, unreadable)`` of a version row; never raises, never logs the text."""
    blob = row.get("source_enc")
    if blob is None:
        return None, False
    try:
        return unseal(blob, patient_id, row["row_uuid"]), False
    except Exception as exc:  # noqa: BLE001 - one bad row never breaks a read
        logger.warning("artifacts: source unreadable (%s)", type(exc).__name__)
        return None, True


# ── views ──────────────────────────────────────────────────────────────────


def _loads(value: Any) -> list:
    if not value:
        return []
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


def artifact_view(row: dict, *, last_version_at: str | None = None) -> dict:
    """What the tools and the dashboard return for one artifact (no hashes)."""
    return {
        "artifact_id": row["artifact_uuid"],
        "title": row["title"],
        "url": row.get("url"),
        "client_kind": row["client_kind"],
        "fact_ids": _loads(row.get("fact_ids_json")),
        "status": row["status"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row.get("archived_at"),
        "last_version_at": last_version_at,
    }


def version_view(row: dict, patient_id: str, *, with_source: bool) -> dict:
    out: dict[str, Any] = {
        "version": row["version"],
        "note": row.get("note"),
        "created_at": row["created_at"],
        "has_source": row.get("source_enc") is not None,
        "source_bytes": row.get("source_bytes"),
        "source_sha256": row.get("source_sha256"),
    }
    if with_source and out["has_source"]:
        text, unreadable = open_source(row, patient_id)
        out["source"] = text
        if unreadable:
            out["source_unreadable"] = True
    return out


def export_row(row: dict, patient_id: str) -> dict:
    """One exported ``artifact_versions`` row (#856): the readable columns plus
    ``source`` (decrypted) and ``source_unreadable`` when it cannot be opened.
    ``source_enc`` and ``row_uuid`` are dropped."""
    out = {k: v for k, v in row.items() if k not in ("source_enc", "row_uuid")}
    text, unreadable = open_source(row, patient_id)
    out["source"] = text
    if unreadable:
        out["source_unreadable"] = True
    return out
