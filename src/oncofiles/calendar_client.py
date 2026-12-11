"""Google Calendar API client (read only).

``calendar_import`` (#1317) uses ``list_calendars`` (the caregiver picks the
calendars to read) and ``list_event_changes`` (a windowed full listing, or the
changes since a ``syncToken``). Every method reads ``self._service`` in place,
in the thread that executes the request (#579).
"""

from __future__ import annotations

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
                # class + status only: an HttpError text carries the request
                # URL, and a calendar id there can be an e-mail address (#1317)
                logger.warning(
                    "Calendar API %s failed (%s %s), retry %d/%d in %.1fs",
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


class CalendarClient(PerThreadServiceMixin):
    """Read-only Google Calendar API client for scanning medical appointments."""

    # One service per thread (#579): see oncofiles.google_service.
    _API = ("calendar", "v3")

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
    ) -> CalendarClient:
        """Create a CalendarClient from OAuth 2.0 user credentials."""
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
    def list_events(
        self,
        time_min: str | None = None,
        time_max: str | None = None,
        query: str | None = None,
        max_results: int = 250,
        page_token: str | None = None,
        calendar_id: str = "primary",
    ) -> dict:
        """List calendar events. time_min/max are RFC3339 strings."""
        params: dict[str, Any] = {
            "calendarId": calendar_id,
            "maxResults": max_results,
            "singleEvents": True,
            "orderBy": "startTime",
        }
        if time_min:
            params["timeMin"] = time_min
        if time_max:
            params["timeMax"] = time_max
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token
        return self._service.events().list(**params).execute()

    @_retry_on_transient
    def list_calendars(self, page_token: str | None = None) -> dict:
        """One page of the account's calendar list (``calendarList.list``)."""
        params: dict[str, Any] = {"maxResults": 250}
        if page_token:
            params["pageToken"] = page_token
        return self._service.calendarList().list(**params).execute()

    @_retry_on_transient
    def list_event_changes(
        self,
        calendar_id: str,
        *,
        sync_token: str | None = None,
        time_min: str | None = None,
        time_max: str | None = None,
        page_token: str | None = None,
        max_results: int = 250,
    ) -> dict:
        """One page of ``events.list`` for a sync: with ``sync_token`` only the
        changes since it (deleted events included, Google's rule); without it
        the window ``time_min`` .. ``time_max`` (RFC3339). Recurring events come
        as single instances, cancelled ones too (``showDeleted``), so the last
        page's ``nextSyncToken`` sees every later change. A ``410`` answer
        (``HttpError``) means the token is no longer valid: list again."""
        params: dict[str, Any] = {
            "calendarId": calendar_id,
            "maxResults": max_results,
            "singleEvents": True,
            "showDeleted": True,
        }
        if sync_token:
            params["syncToken"] = sync_token
        else:
            if time_min:
                params["timeMin"] = time_min
            if time_max:
                params["timeMax"] = time_max
        if page_token:
            params["pageToken"] = page_token
        return self._service.events().list(**params).execute()

    @_retry_on_transient
    def has_changes_since(
        self,
        updated_min: str,
        calendar_id: str = "primary",
    ) -> bool:
        """Check if any events were updated since the given RFC3339 timestamp.

        Uses maxResults=1 to minimize data transfer — we only care whether
        at least one event changed, not how many.
        """
        result = (
            self._service.events()
            .list(
                calendarId=calendar_id,
                updatedMin=updated_min,
                maxResults=1,
                singleEvents=False,
                showDeleted=True,
            )
            .execute()
        )
        return len(result.get("items", [])) > 0

    @_retry_on_transient
    def get_event(self, event_id: str, calendar_id: str = "primary") -> dict:
        """Get a calendar event by ID."""
        return self._service.events().get(calendarId=calendar_id, eventId=event_id).execute()
