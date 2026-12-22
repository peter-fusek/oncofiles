"""Verified Drive operations for the curated pipeline (#562).

Contract rules enforced here, at the lowest layer:

* every write goes through ``gdrive._guard_write`` — it only succeeds inside
  ``gdrive.contract_writes()``, never from legacy code;
* every write is **verified by reading it back** (name, parent, bytes);
  a mismatch raises ``WriteVerificationError`` and the run aborts;
* **no retries** — unlike ``GDriveClient``'s methods these calls are not
  wrapped in the transient-retry decorator (Drive allows same-name siblings,
  and retried writes forked the tree in Aug 2026);
* nothing is ever deleted; the only trash call is for the run's own canary;
* same-name collisions are checked against a fresh listing before each write.

**Originals invariant** (maintainer rule, 2026-11-14): an original source file
(PDF, image, any non-text file) in a curated folder is never deleted, trashed
or overwritten. It may only be moved or renamed within the curated tree, and
every such move carries an undo record in the run journal. The helpers below
enforce this themselves instead of relying on where they are called from:

* ``update_text`` reads the target first and only overwrites a text state
  file (``TEXT_STATE_EXTS`` + ``TEXT_STATE_MIMES``);
* ``trash_canary`` trashes only a file named ``CANARY_NAME``;
* ``upload_original`` (#921) only creates a NEW file in the inbox folder and
  never overwrites, never forms or adopts a sidecar pair;
* ``move_rename`` keeps the file's extension and never leaves the curated
  tree: ``DriveOps.move_rename`` requires ``allowed_parents`` and refuses
  ``None`` (#811); an AST lock checks that every curated call passes it.

Lock test: ``tests/test_curated_originals_invariant.py``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

FOLDER_MIME = "application/vnd.google-apps.folder"
_FIELDS = "id,name,mimeType,parents,size,md5Checksum,sha256Checksum,modifiedTime,webViewLink"


# The run's own canary / write-ahead journal (``runner.CANARY`` is this name).
CANARY_NAME = "_healthcheck.tmp"

# ── read limits ──────────────────────────────────────────────────────────
# A curated folder is the user's own Drive: every file in it, also one named
# like a sidecar or a state file, is theirs to make as large as they like, and
# the app is one process. So every read names how many bytes it will take
# (``download_capped``) and every listing how many items (``list_children``).
# The limits are far above what the pipeline itself writes; a file over its
# limit is never read, it ends as a per-item outcome with a code.

# A sidecar is one document's page text plus front matter. The pipeline's own
# largest are a few hundred KiB (hundreds of OCR'd pages); every one is parsed
# whole and stored as page text. The same limit holds for a filed text note
# read as its own text when its name is checked (exported logs of a few MiB
# exist), and for a re-OCR backup or candidate in the logs folder.
MAX_SIDECAR_BYTES = 8 * 1024 * 1024
# The README contract: a folder table and vocabulary lines, tens of KiB.
MAX_README_BYTES = 1024 * 1024
# ``_actions.jsonl``, ``_changelog.md`` and a day's report grow by appending
# (Drive has no append: the file is read, extended and written back), a few
# hundred bytes per action. 16 MiB is years of daily runs; over it the run
# stops before its first write so a person can archive the file.
MAX_STATE_LOG_BYTES = 16 * 1024 * 1024
# The canary is one run's journal: one line per action of a bounded run.
MAX_CANARY_BYTES = 4 * 1024 * 1024
# A text file compared or indexed as its own text keeps its existing limits
# (``indexer.MAX_TEXT_SOURCE_BYTES``, ``text_twin.MAX_BYTES``), an original
# read for OCR ``extract.MAX_FILE_BYTES``, a video ``video.max_bytes()``.

# One folder: a DocumentType folder holds at most the document cap times two
# (source + sidecar); the logs folder gains a few files a day.
MAX_FOLDER_ITEMS = 5000
# One walk of a tree: its items in all, and how many folders it lists (each is
# one Drive request; the contract's tree has a few dozen folders, a chapter
# subfolder here and there).
MAX_TREE_ITEMS = 20000
MAX_TREE_FOLDERS = 1000
# Folders directly under a curated root (README §2 fixes about two dozen);
# every probe lists each of them.
MAX_ROOT_FOLDERS = 200

CODE_FILE_TOO_LARGE = "file_too_large"
CODE_LISTING_TOO_LARGE = "drive_listing_too_large"

# ``update_text`` may only overwrite files with one of these extensions…
# sidecars and README/CHANGELOG (.md), ``_index.json``, ``_actions.jsonl``,
# plain-text notes (.txt) and the canary (.tmp).
TEXT_STATE_EXTS = (".md", ".json", ".jsonl", ".txt", ".tmp")
# …and only while Drive reports one of these mime types. Drive stores what the
# upload declared (``text/markdown``, ``text/plain``, ``application/json``,
# ``application/x-ndjson``); files that arrived through the Drive for Desktop
# mount can show as ``application/octet-stream``.
TEXT_STATE_MIMES = ("application/json", "application/x-ndjson", "application/octet-stream")
_GOOGLE_NATIVE_PREFIX = "application/vnd.google-apps."


class WriteVerificationError(RuntimeError):
    """A write could not be confirmed by reading it back — abort the run.

    Also raised, before anything is written, when a write would break the
    originals invariant (see the module docstring)."""


def is_text_state_mime(mime: str) -> bool:
    mime = (mime or "").split(";", 1)[0].strip().lower()
    return mime.startswith("text/") or mime in TEXT_STATE_MIMES


def _ext(name: str) -> str:
    """The extension the runner keeps when it renames (``naming.build_filename``)."""
    return name.rsplit(".", 1)[1].lower() if "." in name else ""


def check_extension_kept(current_name: str, new_name: str, mime: str) -> None:
    """Raise unless a rename keeps the file's extension.

    An original keeps its extension (``X.pdf`` → ``Y.pdf``; case may change, the
    runner lowercases it); a sidecar keeps ``.md`` (``X.pdf.md`` → ``Y.pdf.md``).
    Exceptions that mirror the runner: an extensionless file is filed as
    ``….bin``, and a Google-native file (no content bytes, the title carries no
    real extension) is not checked.
    """
    if (mime or "").startswith(_GOOGLE_NATIVE_PREFIX):
        return
    old, new = _ext(current_name), _ext(new_name)
    if old == new or (old == "" and new == "bin"):
        return
    raise WriteVerificationError(
        f"refusing to rename {current_name!r} → {new_name!r}: extension change ({old!r} → {new!r})"
    )


@dataclass(frozen=True)
class Item:
    id: str
    name: str
    mime: str
    parent: str
    size: int = 0
    sha256: str = ""
    md5: str = ""
    modified: str = ""
    link: str = ""

    @property
    def is_folder(self) -> bool:
        return self.mime == FOLDER_MIME


_READ_ATTEMPTS = 3
STALE_AFTER_S = 60.0


def _read(gdrive, fn):
    """Run a Drive READ, retrying on connection errors with a fresh connection.

    Reads are idempotent, so retrying is safe — unlike writes, which are never
    retried (README §1b). 2026-11-07: after ~7 min of local-LLM work the
    httplib2 HTTPS connection was stale and the next download failed (SSLError).
    """
    from oncofiles.gdrive_client import _is_connection_error

    for attempt in range(_READ_ATTEMPTS):
        try:
            return fn()
        except Exception as exc:
            if attempt == _READ_ATTEMPTS - 1 or not _is_connection_error(exc):
                raise
            logger.warning("curated: Drive read failed (%s), fresh connection", type(exc).__name__)
            gdrive._rebuild_service()
            time.sleep(1 + attempt)
    raise RuntimeError("unreachable")


def _item(f: dict, parent: str) -> Item:
    return Item(
        id=f["id"],
        name=f.get("name", ""),
        mime=f.get("mimeType", ""),
        parent=parent,
        size=int(f.get("size") or 0),
        sha256=f.get("sha256Checksum", "") or "",
        md5=f.get("md5Checksum", "") or "",
        modified=f.get("modifiedTime", "") or "",
        link=f.get("webViewLink", "") or "",
    )


class ListingTooLargeError(RuntimeError):
    """A folder or a tree holds more items than the limit (listing stopped)."""

    code = CODE_LISTING_TOO_LARGE


class TreeBudget:
    """Counts the folder listings and the items of one tree walk; over a limit
    the walk stops with ``ListingTooLargeError``."""

    def __init__(self) -> None:
        self.items = 0
        self.listings = 0

    def listed(self, count: int) -> None:
        """One folder listing returned ``count`` items."""
        self.listings += 1
        self.items += count
        if count > MAX_FOLDER_ITEMS:
            raise ListingTooLargeError(f"folder over {MAX_FOLDER_ITEMS} items")
        if self.items > MAX_TREE_ITEMS:
            raise ListingTooLargeError(f"tree over {MAX_TREE_ITEMS} items")
        if self.listings > MAX_TREE_FOLDERS:
            raise ListingTooLargeError(f"tree over {MAX_TREE_FOLDERS} folders")


def list_children(
    gdrive, folder_id: str, *, max_items: int = 0, folders_only: bool = False
) -> list[Item]:
    """Every live child of a folder. Stops with ``ListingTooLargeError`` once
    more than ``max_items`` (default ``MAX_FOLDER_ITEMS``) arrived: the rest is
    never asked for. ``folders_only`` lists child folders only."""
    max_items = max_items or MAX_FOLDER_ITEMS
    query = f"'{folder_id}' in parents and trashed = false"
    if folders_only:
        query += f" and mimeType = '{FOLDER_MIME}'"
    items: list[Item] = []
    page_token = None
    while True:
        resp = _read(
            gdrive,
            lambda page_token=page_token: (
                gdrive._service.files()
                .list(
                    q=query,
                    fields=f"nextPageToken, files({_FIELDS})",
                    pageSize=1000,
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            ),
        )
        items.extend(_item(f, folder_id) for f in resp.get("files", []))
        if len(items) > max_items:
            raise ListingTooLargeError(f"folder over {max_items} items")
        page_token = resp.get("nextPageToken")
        if not page_token:
            return items


def get(gdrive, file_id: str) -> dict:
    return _read(
        gdrive,
        lambda: (
            gdrive._service.files()
            .get(fileId=file_id, fields=_FIELDS + ",trashed", supportsAllDrives=True)
            .execute()
        ),
    )


class DownloadTooLargeError(RuntimeError):
    """A file is larger than the caller's byte limit (nothing is kept)."""

    code = CODE_FILE_TOO_LARGE


DOWNLOAD_CHUNK = 8 << 20  # bytes per ranged request of a streamed download


def check_listed_size(listed_size, max_bytes: int) -> None:
    """Refuse by the size Drive's listing gave, before any byte is asked for.
    A missing or zero size passes here (Google-native files have none, and a
    listing can be stale): the streamed read enforces the limit itself."""
    if int(listed_size or 0) > max_bytes:
        raise DownloadTooLargeError(f"listed size over {max_bytes} bytes")


def _stream_capped(gdrive, request, max_bytes: int) -> bytes:
    """Read a media request in ranged chunks, never more than one chunk past
    ``max_bytes`` in memory; a connection error restarts on a fresh connection."""
    from googleapiclient.http import MediaIoBaseDownload

    chunk = min(DOWNLOAD_CHUNK, max_bytes + 1)

    def _once() -> bytes:
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request(), chunksize=chunk)
        done = False
        while not done:
            _, done = downloader.next_chunk()
            if buf.tell() > max_bytes:
                raise DownloadTooLargeError(f"download over {max_bytes} bytes")
        return buf.getvalue()

    return _read(gdrive, _once)


def download_capped(gdrive, file_id: str, *, max_bytes: int, listed_size=0) -> bytes:
    """A file's content, at most ``max_bytes`` of it: THE read of curated code.

    Refused by ``listed_size`` (the listing's ``size``) before any request when
    that is already over the limit, and stopped while streaming as soon as more
    than ``max_bytes`` arrived (a listed size can be missing or wrong). Either
    way ``DownloadTooLargeError`` and nothing is kept."""
    check_listed_size(listed_size, max_bytes)
    return _stream_capped(
        gdrive, lambda: gdrive._service.files().get_media(fileId=file_id), max_bytes
    )


def download_to(gdrive, file_id: str, fh, *, max_bytes: int) -> int:
    """Stream a file's content into the open binary file ``fh`` (never into
    memory as a whole), returning the byte count. Raises
    ``DownloadTooLargeError`` as soon as more than ``max_bytes`` arrived. A
    read: a connection error restarts the download from the start of ``fh``."""
    from googleapiclient.http import MediaIoBaseDownload

    def _once() -> int:
        fh.seek(0)
        fh.truncate()
        request = gdrive._service.files().get_media(fileId=file_id)
        downloader = MediaIoBaseDownload(fh, request, chunksize=DOWNLOAD_CHUNK)
        done = False
        while not done:
            _, done = downloader.next_chunk()
            if fh.tell() > max_bytes:
                raise DownloadTooLargeError(f"download over {max_bytes} bytes")
        return fh.tell()

    return _read(gdrive, _once)


def export_capped(gdrive, file_id: str, mime_type: str, *, max_bytes: int) -> bytes:
    """Drive's export of a Google-native file (Docs → text), at most
    ``max_bytes``. A read: no write guard. Such a file has no listed size, so
    the limit is enforced while the export arrives (Drive itself refuses an
    export above its own limit)."""
    return _stream_capped(
        gdrive,
        lambda: gdrive._service.files().export_media(fileId=file_id, mimeType=mime_type),
        max_bytes,
    )


def _nfc(value: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", value or "")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_back(gdrive, file_id: str, expected: int) -> bytes | None:
    """The content just written, or None when Drive holds more than was written
    (a mismatch for the caller; never read further than the expected length)."""
    try:
        return download_capped(gdrive, file_id, max_bytes=expected)
    except DownloadTooLargeError:
        return None


def _names_in(gdrive, folder_id: str) -> set[str]:
    return {i.name for i in list_children(gdrive, folder_id)}


def create_text(gdrive, folder_id: str, name: str, text: str, mime: str = "text/markdown") -> str:
    """Create a new text file and verify name, parent and exact bytes. Returns its id."""
    from googleapiclient.http import MediaIoBaseUpload

    gdrive._guard_write("curated.create_text")
    if name in _names_in(gdrive, folder_id):
        raise WriteVerificationError(f"refusing to create {name!r}: name already exists")
    data = text.encode("utf-8")
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)
    created = (
        gdrive._service.files()
        .create(
            body={"name": name, "parents": [folder_id]},
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    fid = created["id"]
    meta = get(gdrive, fid)
    if meta.get("name") != name or folder_id not in (meta.get("parents") or []):
        raise WriteVerificationError(f"create {name!r}: metadata read-back mismatch")
    if _read_back(gdrive, fid, len(data)) != data:
        raise WriteVerificationError(f"create {name!r}: content read-back mismatch")
    return fid


# ``upload_original`` (#921): the dashboard's "Add documents" puts a caregiver's
# file into the curated inbox, unchanged. Limits mirror the route's own checks.
UPLOAD_MAX_BYTES = 25 * 1024 * 1024
_RESUMABLE_OVER = 5 * 1024 * 1024  # Drive's multipart upload is meant for ≤ 5 MB


def _refuse_upload(reason: str) -> None:
    raise WriteVerificationError(f"refusing to upload into the inbox: {reason}")


def upload_original(gdrive, root_id: str, inbox_id: str, name: str, data: bytes, mime: str) -> str:
    """Create ONE new original file in the curated inbox and verify it. Returns its id.

    Only ``curated/inbox_upload.py`` (the dashboard upload, #921) calls this,
    inside ``gdrive.contract_writes()``. Create-only, and it enforces itself:

    * the target must be a live folder whose name starts with the inbox prefix
      (``00-inbox``) AND whose parent is ``root_id``, the patient's curated root
      (a metadata read; infra review of #921) — nothing outside that one inbox
      is ever written, not even an inbox-named folder of another tree;
    * the name must be new in the inbox (a fresh listing, NFC-compared): an
      existing file is never overwritten (the caller picks a ``-2`` suffix);
    * the name can neither become a sidecar of an existing file (``X.md`` next
      to ``X``) nor adopt an orphan sidecar (``X`` next to ``X.md``), and never
      uses a pipeline state name (README/index/changelog/journal/canary) or a
      leading ``_`` / ``.``;
    * no Google-native or folder mime type, no empty file, at most
      ``UPLOAD_MAX_BYTES``;
    * read back by name, parent, size and md5; never retried (a retried create
      forks the tree); nothing is deleted on a mismatch, it is reported.
    """
    from googleapiclient.http import MediaIoBaseUpload

    from oncofiles.curated.contract import INBOX_PREFIX, ROOT_STATE_FILES

    gdrive._guard_write("curated.upload_original")
    n = _nfc(name)
    if not n or n != n.strip() or "/" in n or "\\" in n or n.startswith((".", "_")):
        _refuse_upload("not a plain file name")
    if n in ROOT_STATE_FILES or n == CANARY_NAME:
        _refuse_upload("a pipeline state name")
    if not data:
        _refuse_upload("empty file")
    if len(data) > UPLOAD_MAX_BYTES:
        _refuse_upload("file too large")
    clean_mime = (mime or "").split(";", 1)[0].strip().lower()
    if not clean_mime or clean_mime.startswith(_GOOGLE_NATIVE_PREFIX):
        _refuse_upload(f"mime {clean_mime!r}")
    folder = get(gdrive, inbox_id)
    if (
        folder.get("mimeType") != FOLDER_MIME
        or folder.get("trashed")
        or not _nfc(folder.get("name") or "").startswith(INBOX_PREFIX)
        or not root_id
        or root_id not in (folder.get("parents") or [])
    ):
        _refuse_upload(f"target {inbox_id} is not the inbox folder")
    names = {_nfc(x) for x in _names_in(gdrive, inbox_id)}
    if n in names:
        _refuse_upload("name already exists")
    if f"{n}.md" in names or (n.lower().endswith(".md") and n[:-3] in names):
        _refuse_upload("name collides with a sidecar pair")
    media = MediaIoBaseUpload(
        io.BytesIO(data), mimetype=clean_mime, resumable=len(data) > _RESUMABLE_OVER
    )
    created = (
        gdrive._service.files()
        .create(
            body={"name": name, "parents": [inbox_id]},
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    fid = created["id"]
    meta = get(gdrive, fid)
    if (
        meta.get("name") != name
        or inbox_id not in (meta.get("parents") or [])
        or meta.get("trashed")
        or int(meta.get("size") or -1) != len(data)
        or (meta.get("md5Checksum") or "") != hashlib.md5(data, usedforsecurity=False).hexdigest()
    ):
        raise WriteVerificationError(f"upload {fid}: read-back mismatch (left in place)")
    return fid


def create_folder(gdrive, parent_id: str, name: str) -> str:
    """Create one folder and verify name, parent and type. Returns its id.

    Only the contract bootstrap (``curated/bootstrap.py``, #853) calls this:
    the pipeline itself never creates folders (README §2 fixes the set). Same
    rules as every write here: guarded, a same-name sibling refuses before
    anything is written, read back, never retried.
    """
    gdrive._guard_write("curated.create_folder")
    if _nfc(name) in {_nfc(n) for n in _names_in(gdrive, parent_id)}:
        raise WriteVerificationError(f"refusing to create folder {name!r}: name already exists")
    created = (
        gdrive._service.files()
        .create(
            body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    fid = created["id"]
    meta = get(gdrive, fid)
    if (
        meta.get("name") != name
        or parent_id not in (meta.get("parents") or [])
        or meta.get("mimeType") != FOLDER_MIME
        or meta.get("trashed")
    ):
        raise WriteVerificationError(f"create folder {name!r}: read-back mismatch")
    return fid


def update_text(gdrive, file_id: str, text: str, mime: str = "text/markdown") -> None:
    """Replace a text state file's content and verify the bytes.

    Refuses (nothing written) unless the target's current name ends with one of
    ``TEXT_STATE_EXTS`` and its current mime type is text — an original is
    never overwritten.
    """
    from googleapiclient.http import MediaIoBaseUpload

    gdrive._guard_write("curated.update_text")
    meta = get(gdrive, file_id)
    name = meta.get("name") or ""
    if not name.lower().endswith(TEXT_STATE_EXTS):
        raise WriteVerificationError(
            f"refusing to update {file_id}: {name!r} is not a text state file"
        )
    if not is_text_state_mime(meta.get("mimeType", "")):
        raise WriteVerificationError(
            f"refusing to update {file_id}: mime {meta.get('mimeType')!r} is not text"
        )
    if not is_text_state_mime(mime):
        raise WriteVerificationError(f"refusing to update {file_id}: upload mime {mime!r}")
    data = text.encode("utf-8")
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime, resumable=False)
    gdrive._service.files().update(
        fileId=file_id, media_body=media, fields="id", supportsAllDrives=True
    ).execute()
    if _read_back(gdrive, file_id, len(data)) != data:
        raise WriteVerificationError(f"update {file_id}: content read-back mismatch")


def move_rename(
    gdrive,
    file_id: str,
    new_name: str,
    from_parent: str,
    to_parent: str,
    *,
    allowed_parents: set[str] | frozenset[str] | None = None,
) -> None:
    """Rename and/or move in one atomic update, then verify name + parents.

    ``allowed_parents``: the curated tree's folder ids; when given, both ends
    of the move must be inside it. This lower-level helper accepts ``None``;
    curated code calls it only through ``DriveOps.move_rename``, which
    requires the set (#811). The extension is always kept
    (``check_extension_kept``). A refusal writes nothing.
    """
    gdrive._guard_write("curated.move_rename")
    check_parents(file_id, from_parent, to_parent, allowed_parents)
    current = get(gdrive, file_id)
    check_extension_kept(current.get("name") or "", new_name, current.get("mimeType", ""))
    renaming = current.get("name") != new_name
    if (renaming or from_parent != to_parent) and _nfc(new_name) in {
        _nfc(n) for n in _names_in(gdrive, to_parent)
    }:
        raise WriteVerificationError(f"refusing to move to {new_name!r}: name exists in target")
    kwargs = {
        "fileId": file_id,
        "body": {"name": new_name},
        "fields": "id",
        "supportsAllDrives": True,
    }
    if from_parent != to_parent:
        kwargs["addParents"] = to_parent
        kwargs["removeParents"] = from_parent
    gdrive._service.files().update(**kwargs).execute()
    meta = get(gdrive, file_id)
    parents = meta.get("parents") or []
    if (
        meta.get("name") != new_name
        or to_parent not in parents
        or (from_parent != to_parent and from_parent in parents)
    ):
        raise WriteVerificationError(f"move {file_id} → {new_name!r}: read-back mismatch")


def check_parents(file_id: str, from_parent: str, to_parent: str, allowed_parents) -> None:
    if allowed_parents is None:
        return
    for end, parent in (("target", to_parent), ("source", from_parent)):
        if parent not in allowed_parents:
            raise WriteVerificationError(
                f"refusing to move {file_id}: {end} folder {parent} is outside the curated tree"
            )


def trash_canary(gdrive, file_id: str) -> None:
    """Trash the run's own canary file (soft delete, 30 days) and verify.

    Refuses (nothing trashed) unless the file is named ``CANARY_NAME``.
    """
    gdrive._guard_write("curated.trash_canary")
    name = get(gdrive, file_id).get("name")
    if name != CANARY_NAME:
        raise WriteVerificationError(f"refusing to trash {file_id}: {name!r} is not the canary")
    gdrive._service.files().update(
        fileId=file_id, body={"trashed": True}, fields="id", supportsAllDrives=True
    ).execute()
    if not get(gdrive, file_id).get("trashed"):
        raise WriteVerificationError("canary was not trashed")


class DriveOps:
    """The runner's Drive interface — bound to one client. Tests substitute a fake.

    Renews the HTTPS connection before any call that follows a long pause
    (local-LLM work between Drive calls takes minutes), so writes — which are
    never retried — do not hit a stale connection.
    """

    def __init__(self, gdrive):
        self.gdrive = gdrive
        self._last = time.monotonic()

    def _fresh(self) -> None:
        now = time.monotonic()
        if now - self._last > STALE_AFTER_S:
            self.gdrive._rebuild_service()
        self._last = now

    def list_children(self, folder_id: str) -> list[Item]:
        self._fresh()
        return list_children(self.gdrive, folder_id)

    def list_my_drive_root(self) -> list[Item]:
        """The FOLDERS at the top of My Drive (the only thing its one caller,
        the preflight, looks at; a person's loose files there are not listed)."""
        self._fresh()
        return list_children(self.gdrive, "root", folders_only=True)

    def download_capped(self, file_id: str, *, max_bytes: int, listed_size=0) -> bytes:
        self._fresh()
        return download_capped(self.gdrive, file_id, max_bytes=max_bytes, listed_size=listed_size)

    def download_to(self, file_id: str, fh, *, max_bytes: int) -> int:
        self._fresh()
        return download_to(self.gdrive, file_id, fh, max_bytes=max_bytes)

    def export_capped(self, file_id: str, mime_type: str, *, max_bytes: int) -> bytes:
        self._fresh()
        return export_capped(self.gdrive, file_id, mime_type, max_bytes=max_bytes)

    def create_text(self, folder_id: str, name: str, text: str, mime: str = "text/markdown") -> str:
        self._fresh()
        return create_text(self.gdrive, folder_id, name, text, mime)

    def update_text(self, file_id: str, text: str, mime: str = "text/markdown") -> None:
        if not is_text_state_mime(mime):  # name + current mime are checked by update_text
            raise WriteVerificationError(f"refusing to update {file_id}: upload mime {mime!r}")
        self._fresh()
        update_text(self.gdrive, file_id, text, mime)

    def move_rename(
        self,
        file_id: str,
        new_name: str,
        from_parent: str,
        to_parent: str,
        *,
        allowed_parents: set[str] | frozenset[str] | None,
    ) -> None:
        # #811: the curated tree is mandatory here — a forgotten set must not
        # silently skip the parent check. Refused before anything is written.
        if allowed_parents is None:
            raise WriteVerificationError(
                f"refusing to move {file_id}: allowed_parents is required (curated tree ids)"
            )
        # Same checks as the function (it re-checks after the fresh-connection step).
        check_parents(file_id, from_parent, to_parent, allowed_parents)
        self._fresh()
        move_rename(
            self.gdrive, file_id, new_name, from_parent, to_parent, allowed_parents=allowed_parents
        )

    def trash_canary(self, file_id: str) -> None:
        self._fresh()
        trash_canary(self.gdrive, file_id)
