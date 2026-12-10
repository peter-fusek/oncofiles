"""Gmail as a document source: one chosen label per patient, local only (#1316).

Maintainer decision 2026-12-10 (epic #1315): the caregiver picks ONE Gmail
label (e.g. "Zdravie"; a Gmail filter can apply it automatically) and only
messages carrying that label are read. The whole mailbox is never listed, the
mail text is never downloaded and nothing goes to a cloud model.

**Inert while ``GMAIL_CALENDAR_ENABLED`` is off** (the default): a pass reads
nothing (code ``gmail_disabled``), the dashboard routes answer the app's
unknown-path 404 (``server._gmail_hidden``) and ``oauth.allowed_scopes``
keeps the Gmail scope out of every consent URL. ``GOOGLE_INTEGRATION_ENABLED``
off (the #552 kill switch) stops it too.

**Selection.** ``GET /api/gmail/labels`` lists the account's USER labels
(``users.labels.list``; system labels such as INBOX are never offered, so a
choice can never mean "the whole inbox"); ``POST /api/gmail/label`` stores one
(checked against that list again) or clears it, in ``gmail_import_settings``
(migration 125: the label id only, never its name). No label = nothing read.

**Incremental sync** (``import_patient``), per patient with a chosen label and
a Gmail grant:

* listing mode (the first run, or after the history expired): the historyId of
  the profile is taken FIRST (``listing_checkpoint``), then the label's
  messages ``after:`` the window (``GMAIL_IMPORT_DAYS``, default
  ``DEFAULT_IMPORT_DAYS``, at most ``MAX_IMPORT_DAYS``; after an expired
  history the window starts ``RELIST_MARGIN_DAYS`` before the last good run)
  are listed (``labelIds`` filter, at most ``MAX_LIST_PAGES`` pages, newest
  first; more is counted ``list_truncated`` and left out). Once every listed
  message is handled the checkpoint becomes ``history_checkpoint``;
* history mode: ``users.history.list`` from ``history_checkpoint`` with the
  ``labelId`` filter (``messageAdded`` + ``labelAdded``, at most
  ``MAX_HISTORY_PAGES`` pages); the checkpoint advances to the answer's
  ``historyId`` only when every message it named is handled. An expired id
  (HTTP 404) or a history longer than the page bound falls back to the
  bounded re-list above (``history_expired`` / ``history_too_long``).

Every message is fetched as a partial response (``GmailClient.
get_message_parts``: labels, date, top-level headers, the MIME tree with
attachment ids and sizes; never the body text) and handled only while it
STILL carries the label (and is not in TRASH / SPAM). Per run at most
``MAX_MESSAGES_PER_RUN`` messages and about ``MAX_FILES_PER_RUN`` files; per
patient and rolling day ``MAX_FILES_PER_DAY`` files (durable, from
``email_entries``); a patient at the document cap is skipped before any Gmail
call. A run that stops early keeps its checkpoint: the next run reads the
same changes again and skips what is recorded.

**Attachments** go through the #950 screens (``inbound_email.screen``:
archives, signature images, magic bytes, the #935 type allowlist and size cap,
the #815 raw-genotype exclusion), are de-duplicated (within the message, the
patient's document md5s, the curated inbox listing + curated mirror md5s via
``inbound_email._stored_md5s``, and by Gmail message id) and filed through the
#935 upload backend (``dashboard_upload.handle_upload``): the curated inbox
(``inbox_upload.upload_to_inbox``: create-only, read back, never retried) or,
for a non-curated patient, the #777 Drive-only path. Never the Files API,
never a cloud model. A temporary failure (Drive, no target, the document cap)
stops the patient's run without recording the message, so it is tried again;
a file an interrupted attempt already filed is then a ``duplicate``.

**Stored** (``email_entries``, migration 125): Gmail message and thread id,
the internal date, a keyed sender hash (``secrets_keys.gmail_sender_hash``),
attachment / filed counts, the skip codes, the filed Drive ids (curated inbox)
and document ids (Drive-only). Never the subject, an address or the body.

**Health.** A dead grant (``invalid_grant``) goes to the existing #415
``needs_reauth`` path (``server._handle_sync_exception``) and the patient is
skipped until the caregiver reconnects; a network / DNS failure is
``network_unavailable`` (#979), never a disconnect. Counts on operator
``/readiness.jobs.gmail_import`` (``oncofiles.interval_job``), never
``/health``. Logs: codes, counts and a patient id prefix only.

The loop is a lifespan ``IntervalJob`` (``gmail_import``, every
``INTERVAL_S`` after the startup grace, ``local_only_task``, each patient
under ``_sync_semaphore``): it replaces the retired APScheduler ``gmail_sync``
job and its cloud classification (``gmail_sync.py`` is gone).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parseaddr

from oncofiles.interval_job import IntervalJob
from oncofiles.network_errors import NETWORK_UNAVAILABLE, is_network_unavailable

logger = logging.getLogger(__name__)

JOB_ID = "gmail_import"
INTERVAL_S = 15 * 60

IMPORT_DAYS_ENV = "GMAIL_IMPORT_DAYS"
DEFAULT_IMPORT_DAYS = 365
MAX_IMPORT_DAYS = 730
RELIST_MARGIN_DAYS = 2

LIST_PAGE_SIZE = 100
MAX_LIST_PAGES = 10
HISTORY_PAGE_SIZE = 100
MAX_HISTORY_PAGES = 10
MAX_MESSAGES_PER_RUN = 20
MAX_FILES_PER_RUN = 20
MAX_FILES_PER_DAY = 100
PATIENT_TIMEOUT_S = 600
MAX_LABELS = 500
MAX_PART_DEPTH = 8

EXCLUDED_LABELS = frozenset({"TRASH", "SPAM"})
LABEL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_HISTORY_ID_RE = re.compile(r"^[0-9]{1,30}$")
_ATTACHMENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,2048}$")

# A filing refusal that is not the file's fault: the message is not recorded
# and the patient's run stops (tried again next run).
TEMPORARY_CODES = frozenset(
    {"store_failed", "no_drive", "folder_not_writable", "inbox_unavailable", "document_cap"}
)
# Budget stops: the run ends early on purpose; not an error.
BUDGET_CODES = frozenset({"message_budget", "run_file_budget", "daily_file_cap"})

# Dashboard route answers (code -> HTTP status).
STATUS_BY_CODE = {
    "bad_request": 400,
    "label_not_found": 400,
    "gmail_not_connected": 409,
    "needs_reauth": 409,
    "hard_auth": 409,
    "gmail_failed": 502,
    NETWORK_UNAVAILABLE: 503,
}


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def import_days() -> int:
    """``GMAIL_IMPORT_DAYS`` (read at call time): default 365, 1..MAX_IMPORT_DAYS."""
    raw = os.environ.get(IMPORT_DAYS_ENV, "").strip()
    try:
        days = int(raw) if raw else DEFAULT_IMPORT_DAYS
    except ValueError:
        days = DEFAULT_IMPORT_DAYS
    return max(1, min(days, MAX_IMPORT_DAYS))


def _http_status(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


# ── message structure ────────────────────────────────────────────────────


@dataclass(frozen=True)
class AttachmentPart:
    # no file name or Gmail id in a repr
    name: str = field(repr=False)
    mime: str
    attachment_id: str = field(repr=False)
    size: int
    inline: bool


def attachment_parts(payload: dict) -> list[AttachmentPart]:
    """The downloadable attachment parts of a message's MIME tree.

    A part with a file name and an ``attachmentId``, or a nameless non-text
    part with one (an inline image). A nameless ``text/*`` part is the mail
    body (Gmail hands a long body out by attachment id too): never taken.
    """
    out: list[AttachmentPart] = []

    def walk(part: dict, depth: int) -> None:
        if depth > MAX_PART_DEPTH or not isinstance(part, dict):
            return
        body = part.get("body") if isinstance(part.get("body"), dict) else {}
        att_id = body.get("attachmentId")
        mime = str(part.get("mimeType") or "application/octet-stream").lower()
        name = part.get("filename") if isinstance(part.get("filename"), str) else ""
        if (
            isinstance(att_id, str)
            and _ATTACHMENT_ID_RE.fullmatch(att_id)
            and not mime.startswith("multipart/")
            and (name.strip() or not mime.startswith("text/"))
        ):
            try:
                size = max(0, int(body.get("size") or 0))
            except (TypeError, ValueError):
                size = 0
            out.append(AttachmentPart(name.strip(), mime, att_id, size, not name.strip()))
        for child in part.get("parts") or []:
            walk(child, depth + 1)

    walk(payload or {}, 0)
    return out


def sender_hash(headers: list) -> str | None:
    """Keyed hash of the canonical From address, or None (no address stored)."""
    from oncofiles.email_identity import canonical_email
    from oncofiles.secrets_keys import gmail_sender_hash

    value = ""
    for h in headers or []:
        if isinstance(h, dict) and str(h.get("name", "")).lower() == "from":
            value = str(h.get("value") or "")
            break
    return gmail_sender_hash(canonical_email(parseaddr(value)[1]))


def _sent_at(msg: dict, now: datetime) -> str:
    try:
        return _iso(datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz=UTC))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return _iso(now)


def user_labels(raw: list) -> list[dict]:
    """``[{id, name}]`` of the USER labels, sorted by name (system labels never)."""
    seen: set[str] = set()
    out: list[dict] = []
    for label in raw or []:
        if not isinstance(label, dict) or label.get("type") != "user":
            continue
        lid, name = label.get("id"), label.get("name")
        if not isinstance(lid, str) or not LABEL_ID_RE.fullmatch(lid) or lid in seen:
            continue
        if not isinstance(name, str) or not name.strip():
            continue
        seen.add(lid)
        out.append({"id": lid, "name": name.strip()[:200]})
    out.sort(key=lambda lb: (lb["name"].casefold(), lb["id"]))
    return out[:MAX_LABELS]


# ── filing ───────────────────────────────────────────────────────────────


async def _file_one(db, patient_id: str, name: str, data: bytes) -> tuple[str, str | int | None]:
    """File ONE screened file through the #935 backend: ``(code, id)``.

    ``code`` is ``uploaded`` (``id`` = Drive id in the curated inbox, or the
    Drive-only document id) or a refusal code.
    """
    from oncofiles.dashboard_upload import handle_upload
    from oncofiles.inbound_email import _BytesUpload

    outcome = await handle_upload(
        db, patient_id, [_BytesUpload(name, data)], log_pid=patient_id[:8], keep_ids=True
    )
    if outcome.status != 200:
        return str(outcome.payload.get("error") or "store_failed"), None
    entry = (outcome.payload.get("files") or [{}])[0]
    if entry.get("status") == "uploaded":
        return "uploaded", entry.get("drive_id") or entry.get("document_id")
    if entry.get("status") == "refused" and entry.get("code"):
        return str(entry["code"]), None
    return "store_failed", None


class _Run:
    """One patient's run: its Gmail client, label, budgets and counters."""

    def __init__(self, db, patient_id: str, gmail, label_id: str, counts: Counter, now):
        self.db = db
        self.pid = patient_id
        self.gmail = gmail
        self.label = label_id
        self.counts = counts
        self.now = now
        self.messages = 0  # fetched this run
        self.recorded = 0  # recorded in email_entries this run
        self.files = 0  # filed this run
        self.files_today = 0  # filed in the last 24 h before this run
        self.stopped: str | None = None
        self._stored: set[str] | None = None

    # -- the work list ----------------------------------------------------

    async def history_ids(self, start: str) -> tuple[list[str], str | None, str | None]:
        """``(message ids, latest historyId, None)`` or ``([], None, fallback code)``."""
        ids: dict[str, None] = {}
        latest = start
        page: str | None = None
        for _ in range(MAX_HISTORY_PAGES):
            try:
                resp = await asyncio.to_thread(
                    self.gmail.list_history,
                    start,
                    label_id=self.label,
                    page_token=page,
                    max_results=HISTORY_PAGE_SIZE,
                )
            except Exception as exc:
                if _http_status(exc) == 404:
                    return [], None, "history_expired"
                raise
            for record in resp.get("history") or []:
                for added in record.get("messagesAdded") or []:
                    msg = added.get("message") or {}
                    if self.label in (msg.get("labelIds") or []):
                        self._add(ids, msg.get("id"))
                for added in record.get("labelsAdded") or []:
                    if self.label in (added.get("labelIds") or []):
                        self._add(ids, (added.get("message") or {}).get("id"))
            hid = str(resp.get("historyId") or "")
            if _HISTORY_ID_RE.fullmatch(hid):
                latest = hid
            page = resp.get("nextPageToken")
            if not page:
                return list(ids), latest, None
        return [], None, "history_too_long"

    async def listed_ids(self, after: date) -> tuple[list[str], bool]:
        """``(message ids newest first, truncated)`` of the label after ``after``."""
        ids: dict[str, None] = {}
        page: str | None = None
        query = f"after:{after:%Y/%m/%d}"
        for _ in range(MAX_LIST_PAGES):
            resp = await asyncio.to_thread(
                self.gmail.list_messages,
                query=query,
                max_results=LIST_PAGE_SIZE,
                page_token=page,
                label_ids=[self.label],
            )
            for msg in resp.get("messages") or []:
                self._add(ids, (msg or {}).get("id"))
            page = resp.get("nextPageToken")
            if not page:
                return list(ids), False
        return list(ids), True

    @staticmethod
    def _add(ids: dict, msg_id) -> None:
        if isinstance(msg_id, str) and _MESSAGE_ID_RE.fullmatch(msg_id):
            ids[msg_id] = None

    # -- processing -------------------------------------------------------

    async def process(self, ids: list[str]) -> bool:
        """Handle ``ids`` in order; True when every one is handled."""
        done = await self.db.gmail_imported_ids(ids, patient_id=self.pid)
        self.counts["already_imported"] += sum(1 for i in ids if i in done)
        for msg_id in ids:
            if msg_id in done:
                continue
            code = self._budget_stop()
            if code is None:
                self.messages += 1
                code = await self._message(msg_id)
            if code is not None:
                self.stopped = code
                self.counts[f"deferred_{code}"] += 1
                return False
        return True

    def _budget_stop(self) -> str | None:
        if self.messages >= MAX_MESSAGES_PER_RUN:
            return "message_budget"
        if self.files >= MAX_FILES_PER_RUN:
            return "run_file_budget"
        if self.files_today + self.files >= MAX_FILES_PER_DAY:
            return "daily_file_cap"
        return None

    async def _already_stored(self, md5: str) -> bool:
        if self._stored is None:
            from oncofiles.inbound_email import _stored_md5s

            # One read-only inbox listing per run (a failed listing raises:
            # the run stops rather than risking a second copy).
            self._stored = await _stored_md5s(self.db, self.pid)
        return md5 in self._stored or await self.db.document_md5_exists(md5, patient_id=self.pid)

    async def _message(self, msg_id: str) -> str | None:
        """Handle one message: None when done, else a temporary stop code."""
        from oncofiles.dashboard_upload import MAX_FILE_BYTES
        from oncofiles.inbound_email import (
            MAX_BYTES_PER_MAIL,
            MAX_FILES_PER_MAIL,
            InboundAttachment,
            screen,
        )

        try:
            msg = await asyncio.to_thread(self.gmail.get_message_parts, msg_id)
        except Exception as exc:
            if _http_status(exc) == 404:  # deleted since it was listed
                self.counts["message_gone"] += 1
                return None
            raise
        labels = msg.get("labelIds") or []
        if self.label not in labels or EXCLUDED_LABELS & set(labels):
            self.counts["not_labelled"] += 1  # not recorded: a later label brings it back
            return None
        payload = msg.get("payload") or {}
        parts = attachment_parts(payload)
        skipped: Counter = Counter()
        drive_ids: list[str] = []
        doc_ids: list[int] = []
        seen: set[str] = set()
        filed = 0
        total = 0
        for i, part in enumerate(parts):
            if i >= MAX_FILES_PER_MAIL:
                skipped["too_many_files"] += 1
                continue
            if part.size > MAX_FILE_BYTES:
                skipped["file_too_large"] += 1  # never downloaded
                continue
            if total + part.size > MAX_BYTES_PER_MAIL:
                skipped["mail_too_large"] += 1
                continue
            try:
                data = await asyncio.to_thread(
                    self.gmail.get_attachment, msg_id, part.attachment_id
                )
            except Exception as exc:
                if _http_status(exc) in (400, 404):
                    skipped["attachment_unavailable"] += 1
                    continue
                raise
            total += len(data)
            att = InboundAttachment(
                name=part.name, data=data, content_type=part.mime, inline=part.inline
            )
            checked = screen(att, i)
            if isinstance(checked, str):
                skipped[checked] += 1
                continue
            name, _mime = checked
            sha = hashlib.sha256(data).hexdigest()
            md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
            if sha in seen or await self._already_stored(md5):
                skipped["duplicate"] += 1
                continue
            seen.add(sha)
            code, ref = await _file_one(self.db, self.pid, name, data)
            data = b""  # release before the next part is downloaded
            if code == "uploaded":
                filed += 1
                self.files += 1
                self._stored.add(md5)
                if isinstance(ref, str):
                    drive_ids.append(ref)
                elif isinstance(ref, int):
                    doc_ids.append(ref)
                continue
            if code in TEMPORARY_CODES:
                self.counts["files_filed"] += filed
                return code  # not recorded: tried again (filed parts become duplicates)
            skipped[code] += 1
        await self.db.record_gmail_import(
            patient_id=self.pid,
            gmail_message_id=msg_id,
            thread_id=str(msg.get("threadId") or "")[:128],
            sent_at=_sent_at(msg, self.now),
            sender_hash=sender_hash(payload.get("headers") or []),
            attachment_count=len(parts),
            filed_count=filed,
            skipped=dict(skipped),
            filed_drive_ids=drive_ids,
            linked_document_ids=doc_ids,
        )
        self.recorded += 1
        self.counts["messages_imported"] += 1
        self.counts["files_filed"] += filed
        for code, n in skipped.items():
            self.counts[f"skipped_{code}"] += n
        return None


def _parse_day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _relist_after(settings: dict, now: datetime) -> str | None:
    """First day of the bounded re-list after an expired history (None = window)."""
    base = _parse_day(settings.get("last_ok_at")) or _parse_day(settings.get("initial_done_at"))
    if base is None:
        return None
    floor = now.date() - timedelta(days=import_days())
    return max(base - timedelta(days=RELIST_MARGIN_DAYS), floor).isoformat()


def _listing_after(settings: dict, now: datetime) -> date:
    floor = now.date() - timedelta(days=import_days())
    start = _parse_day(settings.get("relist_after_date")) or floor
    return max(start, floor) - timedelta(days=1)  # Gmail's after: is a day boundary


async def import_patient(db, patient_id: str, gmail, settings: dict, counts: Counter) -> None:
    """One run for one patient (see the module docstring). Raises on a Gmail
    or Drive failure (the caller classifies it); never on a refused file."""
    from oncofiles import config

    label = settings["gmail_label_id"]
    now = _utcnow()
    run = _Run(db, patient_id, gmail, label, counts, now)
    if not await db.update_gmail_import_state(
        patient_id=patient_id, label_id=label, last_run_at=_iso(now)
    ):
        counts["label_changed"] += 1  # changed since the pass read it: next pass
        return
    run.files_today = await db.gmail_files_filed_since(
        patient_id=patient_id, since=_iso(now - timedelta(days=1))
    )
    if run.files_today >= MAX_FILES_PER_DAY:
        counts["deferred_daily_file_cap"] += 1
        return
    cap = max(0, config.MAX_DOCUMENTS_PER_PATIENT)
    if cap and await db.count_documents(patient_id=patient_id) >= cap:
        counts["deferred_document_cap"] += 1
        return

    checkpoint = settings.get("history_checkpoint")
    if checkpoint:
        ids, latest, fallback = await run.history_ids(str(checkpoint))
        if fallback is None:
            complete = await run.process(ids)
            fields: dict = {}
            if complete and latest:
                fields["history_checkpoint"] = latest
            await _finish(db, run, fields)
            counts["history_runs"] += 1
            return
        counts[fallback] += 1
        logger.info("gmail import: patient %s %s, bounded re-list", patient_id[:8], fallback)
        relist = _relist_after(settings, now)
        await db.update_gmail_import_state(
            patient_id=patient_id,
            label_id=label,
            history_checkpoint=None,
            listing_checkpoint=None,
            relist_after_date=relist,
        )
        settings = {
            **settings,
            "history_checkpoint": None,
            "listing_checkpoint": None,
            "relist_after_date": relist,
        }

    listing_cp = settings.get("listing_checkpoint")
    if not listing_cp:
        profile = await asyncio.to_thread(gmail.get_profile)
        listing_cp = str((profile or {}).get("historyId") or "")
        if not _HISTORY_ID_RE.fullmatch(listing_cp):
            counts["no_history_id"] += 1
            return
        await db.update_gmail_import_state(
            patient_id=patient_id, label_id=label, listing_checkpoint=listing_cp
        )
    ids, truncated = await run.listed_ids(_listing_after(settings, now))
    if truncated:
        counts["list_truncated"] += 1
    complete = await run.process(ids)
    fields = {}
    if complete:
        fields = {
            "history_checkpoint": listing_cp,
            "listing_checkpoint": None,
            "relist_after_date": None,
        }
        if not settings.get("initial_done_at"):
            fields["initial_done_at"] = _iso(now)
        counts["listings_done"] += 1
    counts["listing_runs"] += 1
    await _finish(db, run, fields)


async def _finish(db, run: _Run, fields: dict) -> None:
    if run.stopped is None or run.stopped in BUDGET_CODES:
        fields["last_ok_at"] = _iso(run.now)
    await db.update_gmail_import_state(
        patient_id=run.pid,
        label_id=run.label,
        add_messages=run.recorded,
        add_files=run.files,
        **fields,
    )


# ── the patient's Gmail client ───────────────────────────────────────────


async def patient_gmail(db, patient_id: str):
    """``(client, None)`` or ``(None, code)``: ONLY this patient's own grant.

    Built by ``server._create_patient_clients`` (per patient, cached), never
    the lifespan client of another patient.
    """
    from oncofiles import server

    if (patient_id, "gmail") in server._invalid_grant_tokens:
        return None, "needs_reauth"
    clients = await server._create_patient_clients(db, patient_id)
    if not clients:
        if server.patient_client_unavailable_reason(patient_id) == NETWORK_UNAVAILABLE:
            return None, NETWORK_UNAVAILABLE
        return None, "gmail_not_connected"
    if clients[1] is None:
        return None, "gmail_not_connected"
    return clients[1], None


def failure_code(db, patient_id: str, exc: BaseException) -> str:
    """Classify a Gmail call failure: network (#979) / dead grant (#415) / other."""
    from oncofiles import server

    if is_network_unavailable(exc):
        return NETWORK_UNAVAILABLE
    if server._is_invalid_grant(exc):
        server._handle_sync_exception(patient_id, "gmail", exc, db=db)
        return "needs_reauth"
    if server._hard_auth_reason(exc):
        server._handle_sync_exception(patient_id, "gmail", exc, db=db)
        return "hard_auth"
    return "gmail_failed"


async def _run_patient(db, row: dict, counts: Counter) -> None:
    from oncofiles import server

    pid = row["patient_id"]
    deadline = asyncio.timeout(PATIENT_TIMEOUT_S)
    try:
        gmail, code = await patient_gmail(db, pid)
        if code is not None:
            counts["no_grant" if code == "gmail_not_connected" else code] += 1
            return
        async with deadline:
            await import_patient(db, pid, gmail, row, counts)
    except TimeoutError as exc:
        if deadline.expired():
            counts["timeout"] += 1
            logger.warning("gmail import: patient %s timed out", pid[:8])
            return
        _count_failure(db, pid, exc, counts)
        return
    except Exception as exc:
        _count_failure(db, pid, exc, counts)
        return
    server._record_service_sync(pid, "gmail")
    counts["patients_ok"] += 1


def _count_failure(db, pid: str, exc: BaseException, counts: Counter) -> None:
    code = failure_code(db, pid, exc)
    counts["error" if code == "gmail_failed" else code] += 1
    if code in (NETWORK_UNAVAILABLE, "gmail_failed"):
        # codes + the exception class only: a message can carry ids or addresses
        logger.warning("gmail import: patient %s %s (%s)", pid[:8], code, type(exc).__name__)


async def run_pass(db, semaphore: asyncio.Semaphore | None = None) -> Counter:
    """One pass over every patient with a chosen label (counts only)."""
    from oncofiles import config
    from oncofiles.memory import is_memory_pressure

    counts: Counter = Counter()
    if not config.gmail_calendar_enabled():
        counts["gmail_disabled"] = 1
        return counts
    if not config.GOOGLE_INTEGRATION_ENABLED:
        counts["google_disabled"] = 1
        return counts
    if is_memory_pressure("gmail import"):
        counts["memory_pressure"] = 1
        return counts
    async with semaphore or nullcontext():
        targets = await db.list_gmail_import_targets()
    counts["patients"] = len(targets)
    for row in targets:
        async with semaphore or nullcontext():
            await _run_patient(db, row, counts)
    if counts.get("messages_imported") or counts.get("files_filed"):
        logger.info(
            "gmail import: %d messages, %d files, %d patients",
            counts["messages_imported"],
            counts["files_filed"],
            counts["patients"],
        )
    return counts


# ── dashboard: list labels, choose one ───────────────────────────────────


async def account_labels(db, patient_id: str) -> tuple[list[dict] | None, str | None]:
    """The user labels of THIS patient's Gmail grant, or ``(None, code)``."""
    gmail, code = await patient_gmail(db, patient_id)
    if code is not None:
        return None, code
    try:
        raw = await asyncio.to_thread(gmail.list_labels)
    except Exception as exc:
        code = failure_code(db, patient_id, exc)
        logger.warning("gmail labels: patient %s %s (%s)", patient_id[:8], code, type(exc).__name__)
        return None, code
    return user_labels(raw), None


async def labels_payload(db, patient_id: str) -> tuple[int, dict]:
    """``GET /api/gmail/labels``: the user labels, the chosen one and counts."""
    labels, code = await account_labels(db, patient_id)
    if code is not None:
        return STATUS_BY_CODE[code], {"error": code}
    settings = await db.get_gmail_import_settings(patient_id=patient_id) or {}
    selected = settings.get("gmail_label_id")
    return 200, {
        "labels": labels,
        "selected": selected,
        "selected_missing": bool(selected) and selected not in {lb["id"] for lb in labels},
        "import": {
            "initial_done_at": settings.get("initial_done_at"),
            "last_ok_at": settings.get("last_ok_at"),
            "messages_imported": int(settings.get("messages_imported") or 0),
            "files_filed": int(settings.get("files_filed") or 0),
        },
    }


async def set_label(db, patient_id: str, label_id, *, caller_hash: str | None) -> tuple[int, dict]:
    """``POST /api/gmail/label``: store one user label of the account, or clear it."""
    if label_id is None or label_id == "":
        changed = await db.set_gmail_import_label(
            patient_id=patient_id, label_id=None, updated_by_hash=caller_hash
        )
        logger.info("gmail import: patient %s label cleared changed=%s", patient_id[:8], changed)
        return 200, {"ok": True, "label_id": None, "changed": changed}
    if not isinstance(label_id, str) or not LABEL_ID_RE.fullmatch(label_id):
        return 400, {"error": "bad_request"}
    labels, code = await account_labels(db, patient_id)
    if code is not None:
        return STATUS_BY_CODE[code], {"error": code}
    match = next((lb for lb in labels if lb["id"] == label_id), None)
    if match is None:
        return 400, {"error": "label_not_found"}
    changed = await db.set_gmail_import_label(
        patient_id=patient_id, label_id=label_id, updated_by_hash=caller_hash
    )
    logger.info("gmail import: patient %s label set changed=%s", patient_id[:8], changed)
    return 200, {"ok": True, "label_id": label_id, "label_name": match["name"], "changed": changed}


# ── the lifespan loop ────────────────────────────────────────────────────


def summarize(c: dict[str, int]) -> dict[str, int]:
    """Named totals of one pass (counts only)."""
    return {
        "patients": c.get("patients", 0),
        "patients_ok": c.get("patients_ok", 0),
        "messages_imported": c.get("messages_imported", 0),
        "files_filed": c.get("files_filed", 0),
        "files_skipped": sum(v for k, v in c.items() if k.startswith("skipped_")),
        "deferred": sum(v for k, v in c.items() if k.startswith("deferred_")),
        "history_fallbacks": c.get("history_expired", 0) + c.get("history_too_long", 0),
        NETWORK_UNAVAILABLE: c.get(NETWORK_UNAVAILABLE, 0),
        "needs_reauth": c.get("needs_reauth", 0) + c.get("hard_auth", 0),
        "errors": c.get("error", 0) + c.get("timeout", 0),
    }


GMAIL_IMPORT = IntervalJob(JOB_ID, INTERVAL_S, summarize=summarize)
JOBS = {JOB_ID: GMAIL_IMPORT}


async def gmail_import_iteration(db, semaphore: asyncio.Semaphore):
    """One pass; each patient under ``semaphore`` (single DB connection)."""
    return await run_pass(db, semaphore)


async def gmail_import_loop(db, semaphore: asyncio.Semaphore, *, grace_s: float | None = None):
    await GMAIL_IMPORT.loop(lambda: gmail_import_iteration(db, semaphore), grace_s=grace_s)


def _reset_for_tests() -> None:
    GMAIL_IMPORT.reset()
