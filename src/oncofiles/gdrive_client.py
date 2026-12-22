"""Google Drive client for downloading medical documents."""

from __future__ import annotations

import base64
import contextlib
import functools
import io
import json
import logging
import re
import ssl
import threading
import time

from oncofiles.config import GOOGLE_APPLICATION_CREDENTIALS, GOOGLE_CREDENTIALS_BASE64
from oncofiles.google_service import PerThreadServiceMixin, ThreadServices

logger = logging.getLogger(__name__)


def _name_len(name: str | None) -> str:
    """Log stand-in for a file or folder name (#1618): its length only."""
    from oncofiles.files_api import name_len  # imported on use: keeps this module light

    return name_len(name)


SCOPES = ["https://www.googleapis.com/auth/drive"]

# Retry status codes for transient GDrive API failures
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503}
_MAX_RETRIES = 3
_INITIAL_BACKOFF = 1.0  # seconds

# SSL/connection errors that indicate a stale connection pool
_CONNECTION_ERRORS = (ssl.SSLError, ConnectionError, OSError, BrokenPipeError, TimeoutError)


FOLDER_MIME = "application/vnd.google-apps.folder"

# Originals invariant (2026-11-14): the legacy client may overwrite the content
# of a text export only (manifest, timelines, OCR .txt), never a PDF, an image
# or a Google-native file; and it may trash only an EMPTY folder (trashing a
# folder cascades to everything in it).
TEXT_EXPORT_EXTS = (".md", ".txt", ".json", ".jsonl")


class DownloadTooLargeError(RuntimeError):
    """A capped download (``GDriveClient.download(max_bytes=…)``) met a file
    longer than its cap; nothing of it is returned."""


class DriveWriteRefusedError(RuntimeError):
    """A legacy write that would overwrite or trash an original. Never retried."""


# #948: a Drive thumbnailLink is fetched with the patient's credentials, so it
# (and any redirect from it) is followed only to Google's own https hosts.
_THUMBNAIL_HOST_SUFFIXES = (".googleusercontent.com", ".google.com", ".googleapis.com")
_THUMBNAIL_SIZE_RE = re.compile(r"=s\d+$")
_REDIRECT_CODES = (301, 302, 303, 307, 308)
_MAX_THUMBNAIL_REDIRECTS = 2


def _is_google_https(url: str) -> bool:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and host.endswith(_THUMBNAIL_HOST_SUFFIXES)


def _sized_thumbnail_url(link: str, size_px: int) -> str | None:
    """``link`` asking for ``size_px`` (Drive links end in ``=s<px>``), or None
    when it is not an https URL on a Google host."""
    if not _is_google_https(link):
        return None
    if _THUMBNAIL_SIZE_RE.search(link):
        return _THUMBNAIL_SIZE_RE.sub(f"=s{int(size_px)}", link)
    return link


def _is_text_export_mime(mime: str) -> bool:
    mime = (mime or "").split(";", 1)[0].strip().lower()
    return mime.startswith("text/") or mime == "application/json"


def _is_connection_error(exc: Exception) -> bool:
    """Check if an exception is a retryable SSL/connection error."""
    from oncofiles.curated_folder import DriveWriteBlockedError

    if isinstance(exc, DriveWriteBlockedError):  # a policy refusal, never transient (#562)
        return False
    if isinstance(exc, _CONNECTION_ERRORS):
        return True
    # httplib2 wraps SSL errors in ServerNotFoundError or similar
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
                # Check HTTP status code errors (429, 5xx)
                status = getattr(getattr(e, "resp", None), "status", None)
                is_http_transient = status in _RETRYABLE_STATUS_CODES
                is_conn_error = _is_connection_error(e)

                if not is_http_transient and not is_conn_error:
                    raise

                last_exc = e
                backoff = _INITIAL_BACKOFF * (2**attempt)
                error_type = f"HTTP {status}" if is_http_transient else "connection"
                logger.warning(
                    "GDrive API %s failed (%s: %s), retry %d/%d in %.1fs",
                    func.__name__,
                    error_type,
                    str(e)[:120],
                    attempt + 1,
                    _MAX_RETRIES,
                    backoff,
                )

                # Reset connection pool on SSL/connection errors
                if is_conn_error and args and hasattr(args[0], "_rebuild_service"):
                    try:
                        args[0]._rebuild_service()
                        logger.info("GDrive: rebuilt service after %s error", error_type)
                    except Exception:
                        logger.warning("GDrive: failed to rebuild service", exc_info=True)

                time.sleep(backoff)
        raise last_exc  # type: ignore[misc]

    return wrapper


class GDriveClient(PerThreadServiceMixin):
    """Download/upload files from Google Drive using service account or OAuth.

    Thread safety (#579): ``self._service`` is the CALLING THREAD's service
    (``google_service.PerThreadServiceMixin``), built on first use in that
    thread, so no ``httplib2.Http`` is ever shared between threads, however
    the client is passed around (client cache, ``asyncio.to_thread``,
    scheduler jobs). The write guard is per client and applies on every
    thread; ``contract_writes()`` lifts it for the calling thread only.
    """

    _API = ("drive", "v3")

    # Set by oncofiles.curated_folder.mark_if_curated — when a str, every write
    # method raises DriveWriteBlockedError (#562). Class attribute so from_oauth()
    # instances get the default too.
    write_block_reason: str | None = None

    def _contract_tls(self) -> threading.local:
        tls = self.__dict__.get("_contract_local")
        if tls is None:
            tls = self.__dict__.setdefault("_contract_local", threading.local())
        return tls

    def _guard_write(self, op: str) -> None:
        if self.write_block_reason and not getattr(self._contract_tls(), "depth", 0):
            from oncofiles.curated_folder import DriveWriteBlockedError

            raise DriveWriteBlockedError(f"{op} refused: {self.write_block_reason}")

    @contextlib.contextmanager
    def contract_writes(self):
        """Lift the curated-folder write block for the contract pipeline only (#562).

        Scoped to the **calling thread**: the client object is shared (patient
        client cache), so an instance-wide flag would open the folder to every
        other tool for the whole duration of a run.
        """
        tls = self._contract_tls()
        tls.depth = getattr(tls, "depth", 0) + 1
        try:
            yield self
        finally:
            tls.depth -= 1

    def __init__(
        self,
        credentials_base64: str = "",
        credentials_path: str = "",
        owner_email: str | None = None,
    ) -> None:
        from google.oauth2 import service_account

        if credentials_base64:
            info = json.loads(base64.b64decode(credentials_base64))
            creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        elif credentials_path:
            creds = service_account.Credentials.from_service_account_file(
                credentials_path, scopes=SCOPES
            )
        else:
            raise ValueError("Either credentials_base64 or credentials_path must be provided")

        self._creds = creds
        self._services = ThreadServices(*self._API, creds)
        self._services.get()  # fail at construction, as before, if the service cannot be built
        self.owner_email = owner_email

    def dedicated_copy(self) -> GDriveClient:
        """Same credentials and write guard, but its own HTTP connections.

        Since #579 every client already gives each thread its own connection,
        so a copy is no longer needed for thread safety. It still isolates a
        long job from the shared patient client: its own connection (not one
        an earlier request of this thread left idle), its own
        ``contract_writes()`` scope, and a ``close()`` that ends with the job.
        Its service is built lazily in the thread that first uses the copy,
        so a copy made in one thread and used in another is safe too. Call
        ``close()`` when done, from the thread that used it.

        History: 2026-11-08 a dashboard ``/api/reconciliation`` listing ran on
        the shared client while a curated run was moving a file; both requests
        died with ``SSLError: record layer failure`` and the run aborted
        mid-pair (#577).
        """
        import copy

        clone = copy.copy(self)
        clone.__dict__.pop("_contract_local", None)  # own write-bypass scope
        clone.__dict__["_services"] = ThreadServices(*self._API, self.__dict__.get("_creds"))
        return clone

    @classmethod
    def from_oauth(
        cls,
        access_token: str,
        refresh_token: str,
        client_id: str,
        client_secret: str,
        token_expiry: str | None = None,
        owner_email: str | None = None,
    ) -> GDriveClient:
        """Create a GDriveClient from OAuth 2.0 user credentials."""
        from google.oauth2.credentials import Credentials

        creds = Credentials(
            token=access_token,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=SCOPES,
        )
        instance = cls.__new__(cls)
        instance._creds = creds
        instance._services = ThreadServices(*cls._API, creds)
        instance._services.get()
        instance.owner_email = owner_email
        return instance

    def get_folder_owner(self, folder_id: str) -> str | None:
        """Get the email of the folder owner. Returns None if not detectable."""
        try:
            result = (
                self._service.files().get(fileId=folder_id, fields="owners(emailAddress)").execute()
            )
            owners = result.get("owners", [])
            if owners:
                return owners[0].get("emailAddress")
        except Exception as e:
            logger.warning("Could not detect folder owner: %s", e)
        return None

    def grant_access(self, file_id: str, email: str, role: str = "writer") -> None:
        """Grant access to a file or folder. Idempotent — skips if already shared."""
        self._guard_write("grant_access")
        try:
            self._service.permissions().create(
                fileId=file_id,
                body={"type": "user", "role": role, "emailAddress": email},
                sendNotificationEmail=False,
            ).execute()
            logger.debug("Granted %s access to %s on %s", role, email, file_id)
        except Exception as e:
            # 400 = already has access, skip silently
            if "already" in str(e).lower() or "400" in str(e):
                logger.debug("Already shared %s with %s", file_id, email)
            else:
                logger.warning("Failed to share %s with %s: %s", file_id, email, e)

    def _auto_share(self, file_id: str) -> None:
        """Share with owner_email if set (service account created files)."""
        if self.owner_email:
            self.grant_access(file_id, self.owner_email)

    def grant_access_recursive(
        self, folder_id: str, email: str, role: str = "writer", *, _depth: int = 0
    ) -> int:
        """Grant access to all files and subfolders recursively. Returns count."""
        if _depth > 10:
            logger.warning("grant_access_recursive: max depth exceeded at %s", folder_id)
            return 0
        count = 0
        page_token = None
        while True:
            response = (
                self._service.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields="nextPageToken, files(id, mimeType)",
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute()
            )
            for item in response.get("files", []):
                self.grant_access(item["id"], email, role)
                count += 1
                if item["mimeType"] == "application/vnd.google-apps.folder":
                    count += self.grant_access_recursive(item["id"], email, role, _depth=_depth + 1)
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        return count

    @_retry_on_transient
    def download(self, gdrive_id: str, *, max_bytes: int | None = None) -> bytes:
        """Download a file's content by its Google Drive file ID.

        With ``max_bytes`` the download stops as soon as more has arrived and
        raises ``DownloadTooLargeError`` (never retried), so memory is bounded
        whatever size the row or Drive reported."""
        from googleapiclient.http import MediaIoBaseDownload

        request = self._service.files().get_media(fileId=gdrive_id)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)

        done = False
        while not done:
            _, done = downloader.next_chunk()
            if max_bytes is not None and buf.tell() > max_bytes:
                raise DownloadTooLargeError(gdrive_id)

        return buf.getvalue()

    @_retry_on_transient
    def upload(
        self,
        filename: str,
        content_bytes: bytes,
        mime_type: str = "application/octet-stream",
        folder_id: str | None = None,
        app_properties: dict | None = None,
    ) -> dict:
        """Upload a file to Google Drive. Returns file metadata dict with id, modifiedTime."""
        self._guard_write("upload")
        from googleapiclient.http import MediaInMemoryUpload

        file_metadata: dict = {"name": filename}
        if folder_id:
            file_metadata["parents"] = [folder_id]
        if app_properties:
            file_metadata["appProperties"] = app_properties

        media = MediaInMemoryUpload(content_bytes, mimetype=mime_type)
        result = (
            self._service.files()
            .create(
                body=file_metadata,
                media_body=media,
                fields="id, name, modifiedTime, appProperties",
            )
            .execute()
        )
        logger.info("Uploaded %s to GDrive: %s", _name_len(filename), result.get("id"))
        self._auto_share(result["id"])
        return result

    @_retry_on_transient
    def update(self, gdrive_id: str, content_bytes: bytes, mime_type: str) -> dict:
        """Update an existing text export's content on Google Drive.

        Refuses (``DriveWriteRefusedError``, nothing written) unless the target
        is named ``*.md``/``.txt``/``.json``/``.jsonl`` and Drive reports a text
        or JSON mime type — never a Google-native file. The caller
        (``sync._upload_or_update_text``) matches by filename only.
        """
        self._guard_write("update")
        from googleapiclient.http import MediaInMemoryUpload

        meta = (
            self._service.files()
            .get(fileId=gdrive_id, fields="id,name,mimeType", supportsAllDrives=True)
            .execute()
        )
        name, mime = meta.get("name") or "", meta.get("mimeType") or ""
        if (
            not name.lower().endswith(TEXT_EXPORT_EXTS)
            or mime.startswith("application/vnd.google-apps.")
            or not _is_text_export_mime(mime)
            or not _is_text_export_mime(mime_type)
        ):
            raise DriveWriteRefusedError(
                f"update {gdrive_id} refused: {name!r} ({mime}) is not a text export"
            )

        media = MediaInMemoryUpload(content_bytes, mimetype=mime_type)
        result = (
            self._service.files()
            .update(
                fileId=gdrive_id,
                media_body=media,
                fields="id, name, modifiedTime",
            )
            .execute()
        )
        logger.info("Updated GDrive file %s", gdrive_id)
        return result

    @_retry_on_transient
    def has_changes_since(self, folder_id: str, since_iso: str) -> bool:
        """Quick check: are there any files modified since the given ISO timestamp?

        Only checks the root folder (non-recursive) for speed. Single API call.
        """
        try:
            response = (
                self._service.files()
                .list(
                    q=(
                        f"'{folder_id}' in parents and trashed = false"
                        f" and modifiedTime > '{since_iso}'"
                    ),
                    fields="files(id)",
                    pageSize=1,
                )
                .execute()
            )
            return len(response.get("files", [])) > 0
        except Exception:
            # On error, assume changes exist (fail open)
            return True

    def list_folder(self, folder_id: str, recursive: bool = True) -> list[dict]:
        """List all files in a Google Drive folder.

        Returns list of dicts with keys: id, name, mimeType, modifiedTime, appProperties, parents.
        """
        results: list[dict] = []
        self._list_folder_recursive(folder_id, results, recursive)
        return results

    def _list_folder_recursive(self, folder_id: str, results: list[dict], recursive: bool) -> None:
        page_token = None
        while True:
            response = (
                self._service.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields=(
                        "nextPageToken, files(id, name, mimeType,"
                        " modifiedTime, appProperties, parents,"
                        " md5Checksum, size)"
                    ),
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute()
            )
            for item in response.get("files", []):
                if item["mimeType"] == "application/vnd.google-apps.folder":
                    if recursive:
                        self._list_folder_recursive(item["id"], results, recursive)
                else:
                    results.append(item)

            page_token = response.get("nextPageToken")
            if not page_token:
                break

    @_retry_on_transient
    def list_folder_with_structure(self, folder_id: str) -> tuple[list[dict], dict[str, str]]:
        """List all files and build a folder_id → name map for category detection.

        Returns:
            (files, folder_map) where folder_map is {folder_id: folder_name}.
        """
        files: list[dict] = []
        folder_map: dict[str, str] = {}
        self._list_with_structure(folder_id, files, folder_map)
        return files, folder_map

    def _list_with_structure(
        self, folder_id: str, files: list[dict], folder_map: dict[str, str]
    ) -> None:
        page_token = None
        while True:
            response = (
                self._service.files()
                .list(
                    q=f"'{folder_id}' in parents and trashed = false",
                    fields=(
                        "nextPageToken, files(id, name, mimeType,"
                        " modifiedTime, appProperties, parents,"
                        " md5Checksum, size)"
                    ),
                    pageSize=100,
                    pageToken=page_token,
                )
                .execute()
            )
            for item in response.get("files", []):
                if item["mimeType"] == "application/vnd.google-apps.folder":
                    folder_map[item["id"]] = item["name"]
                    self._list_with_structure(item["id"], files, folder_map)
                else:
                    files.append(item)

            page_token = response.get("nextPageToken")
            if not page_token:
                break

    @_retry_on_transient
    def create_folder(self, name: str, parent_id: str) -> str:
        """Create a folder on Google Drive. Returns the folder ID."""
        self._guard_write("create_folder")
        file_metadata = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        result = self._service.files().create(body=file_metadata, fields="id").execute()
        logger.info("Created folder %s in %s: %s", _name_len(name), parent_id, result["id"])
        self._auto_share(result["id"])
        return result["id"]

    def list_root_folders(self) -> list[dict]:
        """List folders in My Drive root. Returns [{id, name}]."""
        return self.list_child_folders("root")

    @_retry_on_transient
    def list_child_folders(self, parent_id: str) -> list[dict]:
        """List the direct subfolders of ``parent_id`` ("root" = My Drive). Returns [{id, name}].

        ``parent_id`` must be a Drive id (validated by the caller) — it is
        interpolated into the Drive query string.
        """
        folders: list[dict] = []
        page_token = None
        while True:
            response = (
                self._service.files()
                .list(
                    q=(
                        f"'{parent_id}' in parents "
                        "and mimeType = 'application/vnd.google-apps.folder' "
                        "and trashed = false"
                    ),
                    fields="nextPageToken, files(id, name)",
                    pageSize=100,
                    pageToken=page_token,
                    orderBy="name",
                )
                .execute()
            )
            folders.extend(response.get("files", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        return folders

    @_retry_on_transient
    def find_folder(self, name: str, parent_id: str) -> str | None:
        """Find a folder by name under a parent. Returns folder ID or None."""
        safe_name = name.replace("\\", "\\\\").replace("'", "\\'")
        response = (
            self._service.files()
            .list(
                q=(
                    f"'{parent_id}' in parents and name = '{safe_name}' "
                    f"and mimeType = 'application/vnd.google-apps.folder' "
                    f"and trashed = false"
                ),
                fields="files(id)",
                pageSize=1,
            )
            .execute()
        )
        files = response.get("files", [])
        return files[0]["id"] if files else None

    @_retry_on_transient
    def find_all_folders(self, name: str, parent_id: str) -> list[str]:
        """Find ALL folders with given name under parent. Returns list of folder IDs."""
        safe_name = name.replace("\\", "\\\\").replace("'", "\\'")
        response = (
            self._service.files()
            .list(
                q=(
                    f"'{parent_id}' in parents and name = '{safe_name}' "
                    f"and mimeType = 'application/vnd.google-apps.folder' "
                    f"and trashed = false"
                ),
                fields="files(id, createdTime)",
                orderBy="createdTime",
                pageSize=10,
            )
            .execute()
        )
        return [f["id"] for f in response.get("files", [])]

    @_retry_on_transient
    def set_app_properties(self, file_id: str, properties: dict) -> None:
        """Set appProperties on a file for metadata tracking."""
        self._guard_write("set_app_properties")
        self._service.files().update(
            fileId=file_id,
            body={"appProperties": properties},
        ).execute()

    @_retry_on_transient
    def get_file_parents(self, file_id: str) -> list[str]:
        """Get the parent folder IDs of a file."""
        result = self._service.files().get(fileId=file_id, fields="parents").execute()
        return result.get("parents", [])

    @_retry_on_transient
    def get_file_metadata(self, file_id: str, fields: str = "id,name,parents,trashed") -> dict:
        """Fetch metadata for a single file. Used by sync's external-vs-deleted classifier.

        Raises ``FileNotFoundError`` (translated from googleapiclient 404) if the
        file has been permanently deleted. Other HTTP errors bubble up.
        """
        from googleapiclient.errors import HttpError

        try:
            return self._service.files().get(fileId=file_id, fields=fields).execute()
        except HttpError as exc:
            if getattr(exc, "status_code", None) == 404 or getattr(exc.resp, "status", 0) == 404:
                raise FileNotFoundError(f"GDrive file {file_id} not found") from exc
            raise

    @_retry_on_transient
    def create_shortcut(
        self,
        target_file_id: str,
        name: str,
        parent_folder_id: str,
        app_properties: dict | None = None,
    ) -> dict:
        """Create a Google Drive shortcut (application/vnd.google-apps.shortcut)
        pointing at ``target_file_id``, placed inside ``parent_folder_id``.

        Used by #460 multi-event cloning — a single source document (e.g. a
        lifetime vaccination log) can be referenced from every YYYY-MM folder
        where it records an event, without duplicating the file bytes.

        Returns the new shortcut's file metadata. Auto-shared via the same
        fallback used by copy_file.
        """
        self._guard_write("create_shortcut")
        body: dict = {
            "name": name,
            "mimeType": "application/vnd.google-apps.shortcut",
            "parents": [parent_folder_id],
            "shortcutDetails": {"targetId": target_file_id},
        }
        if app_properties:
            body["appProperties"] = app_properties
        result = (
            self._service.files()
            .create(
                body=body,
                fields="id, name, shortcutDetails, parents, appProperties",
            )
            .execute()
        )
        logger.info(
            "Created GDrive shortcut %s → %s (target=%s, parent=%s)",
            result.get("id"),
            _name_len(name),
            target_file_id,
            parent_folder_id,
        )
        self._auto_share(result["id"])
        return result

    @_retry_on_transient
    def copy_file(
        self,
        file_id: str,
        new_name: str,
        folder_id: str,
        app_properties: dict | None = None,
    ) -> dict:
        """Copy a file on Google Drive. Returns new file metadata dict."""
        self._guard_write("copy_file")
        body: dict = {"name": new_name, "parents": [folder_id]}
        if app_properties:
            body["appProperties"] = app_properties
        result = (
            self._service.files()
            .copy(
                fileId=file_id,
                body=body,
                fields="id, name, modifiedTime, md5Checksum, size, appProperties",
            )
            .execute()
        )
        logger.info(
            "Copied GDrive file %s → %s (%s)", file_id, result.get("id"), _name_len(new_name)
        )
        self._auto_share(result["id"])
        return result

    @_retry_on_transient
    def rename_file(self, file_id: str, new_name: str) -> None:
        """Rename a file or folder on Google Drive."""
        self._guard_write("rename_file")
        self._service.files().update(
            fileId=file_id,
            body={"name": new_name},
            fields="id, name",
        ).execute()
        logger.info("Renamed GDrive file %s → %s", file_id, _name_len(new_name))

    @_retry_on_transient
    def trash_file(self, file_id: str) -> None:
        """Move an EMPTY folder to trash on Google Drive (soft delete).

        Refuses (``DriveWriteRefusedError``, nothing trashed) a file that is not
        a folder, and a folder that still lists any child — trashing a folder
        cascades to its children. Callers move the children out first.
        """
        self._guard_write("trash_file")
        meta = (
            self._service.files()
            .get(fileId=file_id, fields="id,name,mimeType", supportsAllDrives=True)
            .execute()
        )
        if meta.get("mimeType") != FOLDER_MIME:
            raise DriveWriteRefusedError(f"trash {file_id} refused: not a folder")
        children = (
            self._service.files()
            .list(
                q=f"'{file_id}' in parents and trashed = false",
                fields="files(id)",
                pageSize=1,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        if children.get("files"):
            raise DriveWriteRefusedError(f"trash {file_id} refused: folder is not empty")
        self._service.files().update(
            fileId=file_id,
            body={"trashed": True},
            fields="id, name",
        ).execute()
        logger.info("Trashed GDrive file %s", file_id)

    @_retry_on_transient
    def move_file(self, file_id: str, new_parent_id: str) -> None:
        """Move a file to a new parent folder."""
        self._guard_write("move_file")
        # Get current parents
        file_info = self._service.files().get(fileId=file_id, fields="parents").execute()
        previous_parents = ",".join(file_info.get("parents", []))
        self._service.files().update(
            fileId=file_id,
            addParents=new_parent_id,
            removeParents=previous_parents,
            fields="id, parents",
        ).execute()

    @_retry_on_transient
    def export_google_doc(self, file_id: str, mime_type: str = "application/pdf") -> bytes:
        """Export a Google Docs/Sheets/Slides file to a downloadable format.

        Args:
            file_id: Google Drive file ID of the Google Docs file.
            mime_type: Target MIME type (default: application/pdf).

        Returns the exported file content as bytes.
        """
        request = self._service.files().export_media(fileId=file_id, mimeType=mime_type)
        buf = io.BytesIO()
        from googleapiclient.http import MediaIoBaseDownload

        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    # ── Previews (#948): read-only, one attempt, short timeout ──────────────

    def get_thumbnail(self, file_id: str, size_px: int, *, timeout: float, max_bytes: int) -> dict:
        """Drive's own thumbnail of ``file_id`` at about ``size_px``, as bytes.

        Read-only and deliberately NOT ``_retry_on_transient``: one metadata
        request and at most one thumbnail request, each on a fresh connection
        with ``timeout`` (``google_service.short_lived_http``); a 429 / HTTP
        error / timeout raises to the caller, which answers "no preview".
        ``thumbnailLink`` is short-lived and works as an access credential:
        it is fetched here with the client's credentials, only from a Google
        https host, and never returned, stored or logged.

        Returns ``{"mime", "size", "trashed", "has_thumbnail", "image",
        "image_state"}``: ``image`` is the thumbnail bytes or None;
        ``image_state`` is ``ok``, ``none`` (Drive has no thumbnail),
        ``bad_link``, ``http_<status>``, ``empty`` or ``too_large``.
        """
        from oncofiles import google_service

        with google_service.short_lived_http(self.__dict__.get("_creds"), timeout) as http:
            meta = (
                self._service.files()
                .get(
                    fileId=file_id,
                    fields="mimeType,size,trashed,hasThumbnail,thumbnailLink",
                    supportsAllDrives=True,
                )
                .execute(http=http, num_retries=0)
            )
            link = str(meta.get("thumbnailLink") or "")
            out = {
                "mime": str(meta.get("mimeType") or ""),
                "size": int(meta.get("size") or 0) or None,
                "trashed": bool(meta.get("trashed")),
                "has_thumbnail": bool(link) and not meta.get("trashed"),
                "image": None,
                "image_state": "none",
            }
            if not out["has_thumbnail"]:
                return out
            url = _sized_thumbnail_url(link, size_px)
            if url is None:
                out["image_state"] = "bad_link"
                return out
            # httplib2 would re-send the Authorization header to any Location;
            # follow a redirect ourselves, and only to a Google https host.
            http.follow_redirects = False
            for _hop in range(_MAX_THUMBNAIL_REDIRECTS + 1):
                resp, body = http.request(url, "GET")
                status = int(getattr(resp, "status", 0) or 0)
                location = resp.get("location") if hasattr(resp, "get") else None
                if status not in _REDIRECT_CODES or not location:
                    break
                from urllib.parse import urljoin

                url = urljoin(url, str(location))
                if not _is_google_https(url):
                    break
            status = int(getattr(resp, "status", 0) or 0)
            if status != 200:
                out["image_state"] = f"http_{status}"
            elif not body:
                out["image_state"] = "empty"
            elif len(body) > max_bytes:
                out["image_state"] = "too_large"
            else:
                out["image"], out["image_state"] = bytes(body), "ok"
            return out

    def download_capped(self, file_id: str, mime: str, *, timeout: float, max_bytes: int):
        """A file's bytes for a local preview render (#948), or None when bigger
        than ``max_bytes``. Read-only, one attempt, no retry, fresh connection
        with ``timeout``. A Google Doc / Sheet / Slides / Drawing is exported
        as PDF (Google caps an export at 10 MB). The caller checks Drive's
        reported ``size`` against the cap BEFORE calling, so a binary download
        is bounded by it; the length is checked again here."""
        from oncofiles import google_service

        with google_service.short_lived_http(self.__dict__.get("_creds"), timeout) as http:
            if mime.startswith("application/vnd.google-apps."):
                request = self._service.files().export_media(
                    fileId=file_id, mimeType="application/pdf"
                )
            else:
                request = self._service.files().get_media(fileId=file_id, supportsAllDrives=True)
            body = request.execute(http=http, num_retries=0)
        if not isinstance(body, bytes | bytearray) or not body or len(body) > max_bytes:
            return None
        return bytes(body)

    # ── Batch operations ───────────────────────────────────────────────────

    @_retry_on_transient
    def batch_get_parents(self, file_ids: list[str]) -> dict[str, list[str]]:
        """Get parent folder IDs for multiple files in batched requests.

        Returns {file_id: [parent_ids]} mapping.
        Uses batches of 100 (Google API limit).
        """
        results: dict[str, list[str]] = {}
        if not file_ids:
            return results

        for chunk_start in range(0, len(file_ids), 100):
            chunk = file_ids[chunk_start : chunk_start + 100]
            batch = self._service.new_batch_http_request()
            for fid in chunk:

                def _callback(request_id, response, exception, _fid=fid):
                    if exception:
                        logger.warning("batch_get_parents: error for %s: %s", _fid, exception)
                        results[_fid] = []
                    else:
                        results[_fid] = response.get("parents", [])

                batch.add(
                    self._service.files().get(fileId=fid, fields="parents"),
                    callback=_callback,
                )
            batch.execute()

        return results

    @_retry_on_transient
    def batch_rename(self, renames: dict[str, str]) -> dict[str, bool]:
        """Rename multiple files in batched requests.

        Args:
            renames: {file_id: new_name} mapping.

        Returns {file_id: success} mapping.
        """
        self._guard_write("batch_rename")
        results: dict[str, bool] = {}
        if not renames:
            return results

        items = list(renames.items())
        for chunk_start in range(0, len(items), 100):
            chunk = items[chunk_start : chunk_start + 100]
            batch = self._service.new_batch_http_request()
            for fid, new_name in chunk:

                def _callback(request_id, response, exception, _fid=fid):
                    if exception:
                        logger.warning("batch_rename: error for %s: %s", _fid, exception)
                        results[_fid] = False
                    else:
                        results[_fid] = True

                batch.add(
                    self._service.files().update(
                        fileId=fid, body={"name": new_name}, fields="id, name"
                    ),
                    callback=_callback,
                )
            batch.execute()

        return results

    @_retry_on_transient
    def batch_move(self, moves: dict[str, tuple[str, str]]) -> dict[str, bool]:
        """Move multiple files to new parent folders in batched requests.

        Args:
            moves: {file_id: (new_parent_id, old_parents_csv)} mapping.

        Returns {file_id: success} mapping.
        """
        self._guard_write("batch_move")
        results: dict[str, bool] = {}
        if not moves:
            return results

        items = list(moves.items())
        for chunk_start in range(0, len(items), 100):
            chunk = items[chunk_start : chunk_start + 100]
            batch = self._service.new_batch_http_request()
            for fid, (new_parent, old_parents) in chunk:

                def _callback(request_id, response, exception, _fid=fid):
                    if exception:
                        logger.warning("batch_move: error for %s: %s", _fid, exception)
                        results[_fid] = False
                    else:
                        results[_fid] = True

                batch.add(
                    self._service.files().update(
                        fileId=fid,
                        addParents=new_parent,
                        removeParents=old_parents,
                        fields="id, parents",
                    ),
                    callback=_callback,
                )
            batch.execute()

        return results


def create_gdrive_client(owner_email: str = "") -> GDriveClient | None:
    """Create a GDriveClient if credentials are available, else return None."""
    if GOOGLE_CREDENTIALS_BASE64:
        logger.info("Initializing GDrive client from base64 credentials")
        return GDriveClient(
            credentials_base64=GOOGLE_CREDENTIALS_BASE64,
            owner_email=owner_email or None,
        )
    if GOOGLE_APPLICATION_CREDENTIALS:
        logger.info("Initializing GDrive client from file: %s", GOOGLE_APPLICATION_CREDENTIALS)
        return GDriveClient(
            credentials_path=GOOGLE_APPLICATION_CREDENTIALS,
            owner_email=owner_email or None,
        )
    logger.info("No GDrive credentials found — GDrive fallback disabled")
    return None
