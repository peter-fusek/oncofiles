"""The stored Google tokens (``oauth_tokens.access_token`` / ``refresh_token``), sealed.

A sealed value is ``gt1:`` + base64(nonce + AES-GCM) with a key derived from the
MANDATORY ``HOLDING_STORE_SECRET`` (``secrets_keys.google_token_key``). The
associated data names the patient, the provider and the column, so a value
copied to another row or column never opens.

Two steps, so that going back a version stays possible:

1. Reading always takes both forms (this module), whatever the switch says.
2. ``GOOGLE_TOKEN_SEALING=true`` (runtime env, default off) makes every write
   sealed. Turn it on only when the version that can read sealed values has
   been running; a version before this one would read a sealed value as a
   wrong token and lose the connection.

:func:`convert_all` (operator tool ``google_tokens_convert``) brings the rows
that exist already to the current setting, in BOTH directions: with the switch
off it opens them again, which is the way back before an older version is
deployed or before ``HOLDING_STORE_SECRET`` is replaced.

A value that cannot be opened (the secret is missing or another one) reads as
an empty token without an expiry: the connection and its folder stay, nothing
is overwritten, every refresh is refused before Google is asked
(``oauth.refresh_access_token``) and the count is on operator ``/readiness``.
Logs: counts and exception classes only.
"""

from __future__ import annotations

import base64
import logging
import os

logger = logging.getLogger(__name__)

PREFIX = "gt1:"
COLUMNS = ("access_token", "refresh_token")
_counts = {"unreadable": 0}


def enabled() -> bool:
    return os.environ.get("GOOGLE_TOKEN_SEALING", "").strip().lower() == "true"


def is_sealed(value: object) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def _aad(patient_id: str, provider: str, column: str) -> bytes:
    return f"google_token|{patient_id}|{provider}|{column}".encode()


def seal(value: str, *, patient_id: str, provider: str, column: str) -> str:
    """Raises without ``HOLDING_STORE_SECRET``: never stored in clear instead."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import google_token_key

    nonce = os.urandom(12)
    sealed = AESGCM(google_token_key()).encrypt(
        nonce, value.encode(), _aad(patient_id, provider, column)
    )
    return PREFIX + base64.b64encode(nonce + sealed).decode()


def for_store(value: str | None, *, patient_id: str, provider: str, column: str) -> str | None:
    """The value as it goes into the row under the current setting."""
    if not value or not enabled():
        return value
    return seal(value, patient_id=patient_id, provider=provider, column=column)


def unseal(value: str | None, *, patient_id: str, provider: str, column: str) -> str | None:
    """The token of a stored value: a plain one as it is, a sealed one opened,
    None when a sealed one cannot be opened (counted, never raised)."""
    if not is_sealed(value):
        return value or ""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from oncofiles.secrets_keys import google_token_key

    try:
        raw = base64.b64decode(value[len(PREFIX) :], validate=True)
        plain = AESGCM(google_token_key()).decrypt(
            raw[:12], raw[12:], _aad(patient_id, provider, column)
        )
        return plain.decode()
    except Exception as exc:  # noqa: BLE001 - the row stays, a person sees the count
        _counts["unreadable"] += 1
        logger.error("google token cannot be opened (%s)", type(exc).__name__)
        return None


def status() -> dict:
    """Operator ``/readiness.google_tokens``."""
    from oncofiles.secrets_keys import holding_store_secret_set

    return {
        "sealing": enabled(),
        "key_set": holding_store_secret_set(),
        "unreadable_since_start": _counts["unreadable"],
    }


async def convert_all(db, *, dry_run: bool = True) -> dict:
    """Seal every plain token (switch on) or open every sealed one (switch off).

    Each new value is opened again and compared before it is written, and a row
    a refresh changed in the meantime is left alone (``changed_meanwhile``: run
    it again). Counts only. Asking again changes nothing."""
    from oncofiles.secrets_keys import holding_store_secret_set

    to_sealed = enabled()
    out = {
        "dry_run": bool(dry_run),
        "target": "sealed" if to_sealed else "plain",
        "rows": 0,
        "already": 0,
        "to_convert": 0,
        "converted": 0,
        "changed_meanwhile": 0,
        "unreadable": 0,
    }
    if not holding_store_secret_set():
        return {**out, "error": "key_missing"}
    async with db.db.execute(
        "SELECT id, patient_id, provider, access_token, refresh_token FROM oauth_tokens ORDER BY id"
    ) as cursor:
        rows = [dict(r) for r in await cursor.fetchall()]
    out["rows"] = len(rows)
    work = []
    for row in rows:
        new: dict[str, str | None] = {}
        readable = True
        for column in COLUMNS:
            at = {"patient_id": row["patient_id"], "provider": row["provider"], "column": column}
            stored = row[column]
            plain = unseal(stored, **at)
            if plain is None:
                readable = False
                break
            if not stored or is_sealed(stored) == to_sealed:
                new[column] = stored
            elif to_sealed:
                new[column] = seal(plain, **at)
                if unseal(new[column], **at) != plain:
                    readable = False
                    break
            else:
                new[column] = plain
        if not readable:
            out["unreadable"] += 1
        elif all(new[c] == row[c] for c in COLUMNS):
            out["already"] += 1
        else:
            work.append((row, new))
    out["to_convert"] = len(work)
    if dry_run or not work:
        return out
    async with db.db.execute("PRAGMA secure_delete") as cursor:
        before = (await cursor.fetchone())[0]
    await db.db.execute("PRAGMA secure_delete = ON")  # the old value leaves the file too
    try:
        for row, new in work:
            async with db.db.execute(
                "UPDATE oauth_tokens SET access_token = ?, refresh_token = ? "
                "WHERE id = ? AND access_token IS ? AND refresh_token IS ?",
                (
                    new["access_token"],
                    new["refresh_token"],
                    row["id"],
                    row["access_token"],
                    row["refresh_token"],
                ),
            ) as cursor:
                out["converted" if cursor.rowcount else "changed_meanwhile"] += 1
            await db.db.commit()  # row by row: every row is valid in either form
    finally:
        await db.db.execute(f"PRAGMA secure_delete = {int(before)}")
    try:  # the write-ahead file holds the old values until it is emptied
        async with db.db.execute("PRAGMA wal_checkpoint(TRUNCATE)") as cursor:
            out["wal_emptied"] = (await cursor.fetchone())[0] == 0
    except Exception as exc:  # noqa: BLE001 - the conversion is committed
        logger.warning("google tokens: checkpoint failed (%s)", type(exc).__name__)
        out["wal_emptied"] = False
    logger.info("google tokens converted: target=%s rows=%d", out["target"], out["converted"])
    return out
