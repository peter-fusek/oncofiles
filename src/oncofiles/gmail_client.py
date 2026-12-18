"""Gmail API client for reading medical emails."""

from __future__ import annotations

import base64
import contextlib
import functools
import logging
import ssl
import time
from typing import Any

from oncofiles.google_service import PerThreadServiceMixin, ThreadServices

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503}
_MAX_RETRIES = 3
_INITIAL_BACKOFF = 1.0
_CONNECTION_ERRORS = (ssl.SSLError, ConnectionError, OSError, BrokenPipeError, TimeoutError)

# Partial response of ``get_message_parts`` (#1316): ids, labels, the date, the
# top-level headers and the MIME tree down to MESSAGE_PART_DEPTH levels, with
# ``body(attachmentId,size)`` only: Gmail never sends the body text or an
# inline part's data, so the mail text is not even downloaded.
MESSAGE_PART_DEPTH = 5


def _parts_fields(depth: int = MESSAGE_PART_DEPTH) -> str:
    part = "mimeType,filename,body(attachmentId,size)"
    nested = part
    for _ in range(depth):
        nested = f"{part},parts({nested})"
    return f"id,threadId,labelIds,internalDate,payload(headers,{nested})"


MESSAGE_PARTS_FIELDS = _parts_fields()


def _is_connection_error(exc: Exception) -> bool:
    if isinstance(exc, _CONNECTION_ERRORS):
        return True
    msg = str(exc).lower()
    return any(
        s in msg for s in ("ssl", "record layer", "broken pipe", "connection reset", "eof occurred")
    )


def _retry_on_transient(func):
    """Retry decorator for transient Google API errors (429/5xx) and SSL errors."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        last_exc = None
        for attempt in range(_MAX_RETRIES):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                status = getattr(getattr(e, "resp", None), "status", None)
                is_http_transient = status in _RETRYABLE_STATUS_CODES
                is_conn_error = _is_connection_error(e)
                if not is_http_transient and not is_conn_error:
                    raise
                last_exc = e
                backoff = _INITIAL_BACKOFF * (2**attempt)
                # #1316: the exception class and HTTP status only, never the
                # message (a request URL carries message and label ids, a
                # query, an e-mail address)
                logger.warning(
                    "Gmail API %s failed (%s %s), retry %d/%d in %.1fs",
                    func.__name__,
                    type(e).__name__,
                    status if status is not None else "-",
                    attempt + 1,
                    _MAX_RETRIES,
                    backoff,
                )
                if is_conn_error and args and hasattr(args[0], "_rebuild_service"):
                    with contextlib.suppress(Exception):
                        args[0]._rebuild_service()
                time.sleep(backoff)
        raise last_exc

    return wrapper


class GmailClient(PerThreadServiceMixin):
    """Read-only Gmail API client for scanning medical emails."""

    # One service per thread (#579): see oncofiles.google_service.
    _API = ("gmail", "v1")

    def __init__(self, credentials: Any) -> None:
        self._creds = credentials
        self._services = ThreadServices(*self._API, credentials)
        self._services.get()

    @classmethod
    def from_oauth(
        cls,
        access_token: str,
        refresh_token: str,
        client_id: str,
        client_secret: str,
    ) -> GmailClient:
        """Create a GmailClient from OAuth 2.0 user credentials."""
        from google.oauth2.credentials import Credentials

        creds = Credentials(
            token=access_token,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
        )
        instance = cls.__new__(cls)
        instance._creds = creds
        instance._services = ThreadServices(*cls._API, creds)
        instance._services.get()
        return instance

    @_retry_on_transient
    def list_messages(
        self,
        query: str = "",
        max_results: int = 100,
        page_token: str | None = None,
        label_ids: list[str] | None = None,
    ) -> dict:
        """List messages matching Gmail search query (and every label in ``label_ids``)."""
        params: dict[str, Any] = {"userId": "me", "maxResults": max_results}
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token
        if label_ids:
            params["labelIds"] = list(label_ids)
        return self._service.users().messages().list(**params).execute()

    @_retry_on_transient
    def list_labels(self) -> list[dict]:
        """The account's labels (``users.labels.list``): id, name, type."""
        result = self._service.users().labels().list(userId="me").execute()
        return list(result.get("labels") or [])

    @_retry_on_transient
    def list_history(
        self,
        start_history_id: str,
        *,
        label_id: str,
        page_token: str | None = None,
        max_results: int = 100,
    ) -> dict:
        """Changes since ``start_history_id`` for messages with ``label_id`` (#1316).

        Only ``messageAdded`` and ``labelAdded`` records. An expired start id
        is answered with HTTP 404 by Gmail (the caller falls back to a listing).
        """
        params: dict[str, Any] = {
            "userId": "me",
            "startHistoryId": start_history_id,
            "labelId": label_id,
            "historyTypes": ["messageAdded", "labelAdded"],
            "maxResults": max_results,
        }
        if page_token:
            params["pageToken"] = page_token
        return self._service.users().history().list(**params).execute()

    @_retry_on_transient
    def get_message_parts(self, message_id: str) -> dict:
        """A message's labels, date, top-level headers and part STRUCTURE only (#1316).

        A partial response (``fields``): no body text, no inline part data, no
        snippet; attachment parts carry their ``attachmentId`` and size only.
        """
        return (
            self._service.users()
            .messages()
            .get(userId="me", id=message_id, format="full", fields=MESSAGE_PARTS_FIELDS)
            .execute()
        )

    @_retry_on_transient
    def get_message(self, message_id: str, format: str = "full") -> dict:
        """Get a full message by ID."""
        return (
            self._service.users()
            .messages()
            .get(userId="me", id=message_id, format=format)
            .execute()
        )

    @_retry_on_transient
    def get_attachment(self, message_id: str, attachment_id: str) -> bytes:
        """Download an attachment. Returns decoded bytes."""
        result = (
            self._service.users()
            .messages()
            .attachments()
            .get(userId="me", messageId=message_id, id=attachment_id)
            .execute()
        )
        return base64.urlsafe_b64decode(result["data"])

    @_retry_on_transient
    def get_profile(self) -> dict:
        """Get the user's Gmail profile (email address, etc.)."""
        return self._service.users().getProfile(userId="me").execute()
