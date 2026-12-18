"""#1316: Gmail as a document source — one chosen label per patient, local only.

Covers, against a fake Gmail API (googleapiclient's resource chain, no
network) behind the REAL ``GmailClient``:

* the label filter (listing ``labelIds``, history ``labelId``, and the
  per-message check that the label is still there);
* the first listing with its checkpoint taken first, history paging, the
  expired-history and too-long-history fallbacks to a bounded re-list;
* the #950 screens and the de-duplication (within a message, the patient's
  documents, the curated inbox listing, the Gmail message id);
* temporary failures (nothing recorded, the checkpoint kept), the budgets and
  the document cap (no Gmail call at all);
* isolation (each patient's own grant only), flag off = inert, the dashboard
  routes (ACL, read-only refusal, user labels only, hidden while off);
* ``invalid_grant`` → the #415 ``needs_reauth`` path, a network error →
  ``network_unavailable`` (#979);
* a lock that no cloud client is reachable, and the lifespan loop.

Synthetic only: invented addresses (example.test), label names, message ids,
bytes; dates in 2027.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import copy
import hashlib
import importlib.util
import json
import logging
import socket
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from oncofiles import dashboard_upload, gmail_import, scheduled_jobs, scheduler_singleton, server
from oncofiles.cloud_guard import local_only, local_only_job
from oncofiles.constants import NO_PATIENT_ACCESS_SENTINEL
from oncofiles.database import Database
from oncofiles.gmail_client import MESSAGE_PARTS_FIELDS, GmailClient
from oncofiles.network_errors import NETWORK_UNAVAILABLE
from oncofiles.secrets_keys import caller_email_hash, gmail_sender_hash
from tests.helpers import PRIMARY_TEST_UUID, make_doc
from tests.test_856_erase_retention_loop import lifespan_env  # noqa: F401 - fixture

SRC = Path(server.__file__).parent

PID = PRIMARY_TEST_UUID
OTHER_PID = "00000000-0000-4000-8000-000000001316"
THIRD_PID = "00000000-0000-4000-8000-000000001317"
SLUG = "synth1316-a"
OTHER_SLUG = "synth1316-b"
CARER = "carer1316@example.test"
OTHER_CARER = "other.carer1316@example.test"
SENDER = "lab.results1316@example.test"
LABEL = "Label_1316"
LABEL_NAME = "Zdravie Synteticke 2027"
OTHER_LABEL = "Label_9316"
OTHER_LABEL_NAME = "Nakupy Synteticke"
FIXED_NOW = datetime.fromisoformat("2027-03-10T08:00:00+00:00")
FIRST_MAIL = datetime.fromisoformat("2027-03-01T09:00:00+00:00")


# ── synthetic file bytes ─────────────────────────────────────────────────


def pdf(n: int = 0, size: int = 20_000) -> bytes:
    return b"%PDF-1.7\n%synthetic " + str(n).encode() + b"\n" + b"0" * size


def jpeg(n: int = 0, size: int = 20_000) -> bytes:
    return b"\xff\xd8\xff\xe0" + str(n).encode() + bytes(size)


PNG_SIG = b"\x89PNG\r\n\x1a\n"
IHDR_HEAD = bytes(3) + b"\rIHDR"
IHDR_TAIL = b"\x08\x02" + bytes(3)
WORD = 4  # bytes of a PNG dimension


def png(width: int, height: int, pad: int = 100) -> bytes:
    dims = width.to_bytes(WORD, "big") + height.to_bytes(WORD, "big")
    return PNG_SIG + IHDR_HEAD + dims + IHDR_TAIL + bytes(pad)


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": str(status)}), b"{}")


# ── the fake Gmail API (googleapiclient resource chain) ──────────────────


class _Exec:
    def __init__(self, fake, name, params, fn):
        self._fake, self._name, self._params, self._fn = fake, name, params, fn

    def execute(self, **_kw):
        self._fake.calls[self._name] += 1
        self._fake.params.append((self._name, dict(self._params)))
        if self._name in self._fake.fail:
            raise self._fake.fail[self._name]
        return self._fn()


class FakeGmail:
    """One invented mailbox: labels, messages with parts, a history log."""

    def __init__(self):
        self.labels = [
            {"id": LABEL, "name": LABEL_NAME, "type": "user"},
            {"id": OTHER_LABEL, "name": OTHER_LABEL_NAME, "type": "user"},
            {"id": "INBOX", "name": "INBOX", "type": "system"},
            {"id": "STARRED", "name": "STARRED", "type": "system"},
        ]
        self.messages: dict[str, dict] = {}
        self.blobs: dict[str, bytes] = {}
        self.history: list[dict] = []
        self.history_id = 1000
        self.history_floor = 0  # a start id below this answers 404 (expired)
        self.calls: Counter = Counter()
        self.params: list[tuple[str, dict]] = []
        self.fail: dict[str, BaseException] = {}
        self._att = 0

    # builders
    def part(self, name: str, data: bytes, mime: str, *, size: int | None = None) -> dict:
        self._att += 1
        att_id = f"att{self._att:04d}"
        self.blobs[att_id] = data
        return {
            "mimeType": mime,
            "filename": name,
            "body": {"attachmentId": att_id, "size": len(data) if size is None else size},
        }

    def add(self, mid: str, *, labels=(LABEL,), parts=(), history=True, day: int = 1) -> None:
        when = int((FIRST_MAIL + timedelta(days=day - 1)).timestamp() * 1000)
        self.messages[mid] = {
            "id": mid,
            "threadId": f"t{mid}",
            "labelIds": list(labels),
            "internalDate": str(when),
            "snippet": "Synthetic body text that must never be fetched",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": "From", "value": f"Lab Synteticke <{SENDER}>"},
                    {"name": "Subject", "value": "Vysledky Synteticke 2027"},
                ],
                "parts": [
                    {"mimeType": "text/plain", "filename": "", "body": {"size": 40}},
                    *parts,
                ],
            },
        }
        if history:
            self.history_id += 1
            self.history.append(
                {
                    "id": str(self.history_id),
                    "messagesAdded": [
                        {"message": {"id": mid, "threadId": f"t{mid}", "labelIds": list(labels)}}
                    ],
                }
            )

    def label_added(self, mid: str, label: str = LABEL) -> None:
        msg = self.messages[mid]
        msg["labelIds"] = [*msg["labelIds"], label]
        self.history_id += 1
        self.history.append(
            {
                "id": str(self.history_id),
                "labelsAdded": [
                    {"message": {"id": mid, "labelIds": list(msg["labelIds"])}, "labelIds": [label]}
                ],
            }
        )

    def params_of(self, name: str) -> list[dict]:
        return [p for n, p in self.params if n == name]

    def fetched(self) -> set[str]:
        return {p["id"] for p in self.params_of("messages.get")}

    # resource chain
    def users(self):
        return _Users(self)

    def _list_messages(self, p: dict) -> dict:
        wanted = set(p.get("labelIds") or [])
        ids = [
            m["id"]
            for m in sorted(self.messages.values(), key=lambda m: -int(m["internalDate"]))
            if wanted <= set(m["labelIds"])
        ]
        start = int(p.get("pageToken") or 0)
        size = int(p.get("maxResults") or 100)
        page = ids[start : start + size]
        out: dict = {"messages": [{"id": i, "threadId": f"t{i}"} for i in page]}
        if start + size < len(ids):
            out["nextPageToken"] = str(start + size)
        return out

    def _get_message(self, p: dict) -> dict:
        msg = self.messages.get(p["id"])
        if msg is None:
            raise http_error(404)
        out = copy.deepcopy(msg)
        out.pop("snippet", None)  # the fields selector never asks for it
        return out

    def _list_history(self, p: dict) -> dict:
        start = int(p["startHistoryId"])
        if start < self.history_floor:
            raise http_error(404)
        records = [r for r in self.history if int(r["id"]) > start]
        offset = int(p.get("pageToken") or 0)
        size = int(p.get("maxResults") or 100)
        out: dict = {"historyId": str(self.history_id)}
        if records:
            out["history"] = copy.deepcopy(records[offset : offset + size])
        if offset + size < len(records):
            out["nextPageToken"] = str(offset + size)
        return out


class _Users:
    def __init__(self, g):
        self.g = g

    def labels(self):
        return SimpleNamespace(
            list=lambda **p: _Exec(self.g, "labels.list", p, lambda: {"labels": self.g.labels})
        )

    def messages(self):
        g = self.g
        return SimpleNamespace(
            list=lambda **p: _Exec(g, "messages.list", p, lambda: g._list_messages(p)),
            get=lambda **p: _Exec(g, "messages.get", p, lambda: g._get_message(p)),
            attachments=lambda: SimpleNamespace(
                get=lambda **p: _Exec(
                    g,
                    "attachments.get",
                    p,
                    lambda: {"data": base64.urlsafe_b64encode(g.blobs[p["id"]]).decode()},
                )
            ),
        )

    def history(self):
        g = self.g
        return SimpleNamespace(
            list=lambda **p: _Exec(g, "history.list", p, lambda: g._list_history(p))
        )

    def getProfile(self, **p):  # noqa: N802 - the Gmail API's name
        g = self.g
        return _Exec(
            g, "getProfile", p, lambda: {"emailAddress": CARER, "historyId": str(g.history_id)}
        )


def gmail_client(fake: FakeGmail) -> GmailClient:
    client = object.__new__(GmailClient)
    client._service = fake  # the real client methods, the fake API under them
    return client


# ── fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _env(monkeypatch, gmail_calendar_on):
    monkeypatch.setattr("oncofiles.config.MCP_BEARER_TOKEN", "synthetic-bearer-1316")
    monkeypatch.setattr("oncofiles.config.GOOGLE_INTEGRATION_ENABLED", True)
    monkeypatch.delenv("AUDIT_EMAIL_HASH_SECRET", raising=False)
    monkeypatch.delenv(gmail_import.IMPORT_DAYS_ENV, raising=False)
    monkeypatch.setattr("oncofiles.memory.is_memory_pressure", lambda label: False)
    monkeypatch.setattr(server, "_invalid_grant_tokens", set())
    monkeypatch.setattr(server, "_hard_auth_failures", {})
    monkeypatch.setattr(server, "_client_unavailable", {})
    monkeypatch.setattr("oncofiles.gmail_client.time.sleep", lambda s: None)
    reauth: list = []
    monkeypatch.setattr(
        "oncofiles.lifecycle_mail.kick_reauth", lambda db, pid, reason: reauth.append(pid)
    )
    gmail_import._reset_for_tests()
    yield
    gmail_import._reset_for_tests()


@pytest.fixture
def fixed_now(monkeypatch):
    monkeypatch.setattr(gmail_import, "_utcnow", lambda: FIXED_NOW)
    return FIXED_NOW


@pytest.fixture
async def gdb(db: Database) -> Database:
    await db.db.execute(
        "UPDATE patients SET slug = ?, caregiver_email = ?, display_name = ? WHERE patient_id = ?",
        (SLUG, CARER, "Jana Synteticka", PID),
    )
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (OTHER_PID, OTHER_SLUG, "Bea Synteticka", OTHER_CARER),
    )
    await db.db.commit()
    return db


@pytest.fixture
def clients(monkeypatch):
    """``server._create_patient_clients`` per patient: pid -> Gmail client (or None)."""
    state = SimpleNamespace(table={}, built=[])

    async def _create(db, pid):
        state.built.append(pid)
        if pid not in state.table:
            return None
        return (object(), state.table[pid], None, "synthetic-root")

    monkeypatch.setattr(server, "_create_patient_clients", _create)
    return state


@pytest.fixture
def drive(monkeypatch):
    """Stub Drive under the real ``dashboard_upload.handle_upload``."""
    stub = SimpleNamespace(files=[], path="curated_inbox", fail=False, target_pids=[])

    async def _target(db, patient_id, log_pid=None):
        stub.target_pids.append(patient_id)
        return dashboard_upload._Target(stub.path, object(), "synthetic-root")

    def _upload(gdrive, root_id, files):
        out = []
        for f in files:
            if stub.fail:
                out.append({"status": "failed", "code": "HttpError"})
                continue
            stub.files.append((stub.target_pids[-1], f.name, f.data))
            out.append(
                {"status": "uploaded", "name": f.name, "id": f"idDrive{len(stub.files):04d}"}
            )
        return out

    def _inbox_md5s(gdrive, root_id):
        return {md5(d) for _, _, d in stub.files}

    async def _drive_only(db, data, name, mime, *, patient_id):
        stub.files.append((patient_id, name, data))
        return {"status": "uploaded", "name": name, "document_id": 4000 + len(stub.files)}

    monkeypatch.setattr(dashboard_upload, "_resolve_target", _target)
    monkeypatch.setattr("oncofiles.curated.inbox_upload.upload_to_inbox", _upload)
    monkeypatch.setattr("oncofiles.curated.inbox_upload.inbox_md5s", _inbox_md5s)
    monkeypatch.setattr("oncofiles.tools.documents.store_drive_only_upload", _drive_only)
    return stub


async def choose(db: Database, pid: str = PID, label: str = LABEL) -> None:
    await db.set_gmail_import_label(patient_id=pid, label_id=label, updated_by_hash=None)


async def settings(db: Database, pid: str = PID) -> dict:
    return await db.get_gmail_import_settings(patient_id=pid)


async def entries(db: Database, pid: str = PID) -> dict[str, dict]:
    async with db.db.execute(
        "SELECT * FROM email_entries WHERE patient_id = ? ORDER BY gmail_message_id", (pid,)
    ) as cur:
        return {r["gmail_message_id"]: dict(r) for r in await cur.fetchall()}


# ── units ────────────────────────────────────────────────────────────────


def test_import_days_default_cap_and_garbage(monkeypatch):
    env = gmail_import.IMPORT_DAYS_ENV
    assert gmail_import.import_days() == 365
    cases = (
        ("30", 30),
        ("99999", gmail_import.MAX_IMPORT_DAYS),
        ("abc", gmail_import.DEFAULT_IMPORT_DAYS),
        ("0", 1),
        ("-5", 1),
    )
    for raw, expected in cases:
        monkeypatch.setenv(env, raw)
        assert gmail_import.import_days() == expected


def test_attachment_parts_takes_files_and_inline_images_never_the_body():
    payload = {
        "mimeType": "multipart/mixed",
        "parts": [
            {
                "mimeType": "multipart/alternative",
                "parts": [
                    # a long text body is handed out by attachment id too: never taken
                    {"mimeType": "text/plain", "filename": "", "body": {"attachmentId": "b1"}},
                    {"mimeType": "text/html", "filename": "", "body": {"attachmentId": "b2"}},
                ],
            },
            {"mimeType": "image/png", "filename": "", "body": {"attachmentId": "i1", "size": 9}},
            {"mimeType": "application/pdf", "filename": " A.pdf ", "body": {"attachmentId": "a1"}},
            {"mimeType": "text/plain", "filename": "note.txt", "body": {"attachmentId": "a2"}},
            {
                "mimeType": "application/pdf",
                "filename": "x.pdf",
                "body": {"attachmentId": "bad id"},
            },
            {"mimeType": "application/pdf", "filename": "y.pdf", "body": {}},
        ],
    }
    parts = gmail_import.attachment_parts(payload)
    assert [(p.attachment_id, p.name, p.inline) for p in parts] == [
        ("i1", "", True),
        ("a1", "A.pdf", False),
        ("a2", "note.txt", False),
    ]
    shown = repr(parts[1])
    assert "A.pdf" not in shown and "a1" not in shown


def test_user_labels_never_offers_a_system_label():
    raw = [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "Label_2", "name": " zeta ", "type": "user"},
        {"id": "Label_1", "name": "Alpha", "type": "user"},
        {"id": "Label_1", "name": "Alpha again", "type": "user"},
        {"id": "bad id!", "name": "Bad", "type": "user"},
        {"id": "Label_3", "name": "", "type": "user"},
    ]
    assert gmail_import.user_labels(raw) == [
        {"id": "Label_1", "name": "Alpha"},
        {"id": "Label_2", "name": "zeta"},
    ]


def test_message_fields_never_ask_for_the_body():
    assert "attachmentId" in MESSAGE_PARTS_FIELDS and "payload(headers" in MESSAGE_PARTS_FIELDS
    assert "data" not in MESSAGE_PARTS_FIELDS and "snippet" not in MESSAGE_PARTS_FIELDS
    assert "raw" not in MESSAGE_PARTS_FIELDS


async def test_record_gmail_import_refuses_a_missing_or_default_patient(db: Database):
    for bad in ("", "   ", None, "default", NO_PATIENT_ACCESS_SENTINEL):
        with pytest.raises(ValueError):
            await db.record_gmail_import(
                patient_id=bad,
                gmail_message_id="m-2027",
                thread_id="t",
                sent_at="2027-03-01T09:00:00Z",
                sender_hash=None,
                attachment_count=0,
                filed_count=0,
                skipped={},
                filed_drive_ids=[],
                linked_document_ids=[],
            )
    async with db.db.execute("SELECT COUNT(*) FROM email_entries") as cur:
        assert (await cur.fetchone())[0] == 0


# ── flag off = inert ─────────────────────────────────────────────────────


async def test_flag_off_pass_reads_nothing(gdb, clients, monkeypatch):
    monkeypatch.setattr("oncofiles.config.GMAIL_CALENDAR_ENABLED", False)
    await choose(gdb)
    spy = AsyncMock(side_effect=AssertionError("no DB read while off"))
    monkeypatch.setattr(gdb, "list_gmail_import_targets", spy)
    counts = await gmail_import.run_pass(gdb)
    assert counts == Counter({"gmail_disabled": 1})
    assert clients.built == []


async def test_google_kill_switch_pass_reads_nothing(gdb, clients, monkeypatch):
    monkeypatch.setattr("oncofiles.config.GOOGLE_INTEGRATION_ENABLED", False)
    await choose(gdb)
    assert await gmail_import.run_pass(gdb) == Counter({"google_disabled": 1})
    assert clients.built == []


# ── first listing, label filter, what is stored ──────────────────────────


async def test_first_run_lists_only_the_label_and_files_its_attachments(gdb, clients, drive):
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthLabReport2027.pdf", pdf(1), "application/pdf")])
    fake.add("mB", labels=(OTHER_LABEL,), parts=[fake.part("Other2027.pdf", pdf(2), "x/y")])
    fake.add("mC", parts=[fake.part("SynthScan2027.jpg", jpeg(3), "image/jpeg")], day=2)
    fake.history.clear()  # these existed before the label was chosen
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)

    counts = await gmail_import.run_pass(gdb)

    assert counts["messages_imported"] == 2 and counts["files_filed"] == 2
    assert counts["listings_done"] == 1 and counts["patients_ok"] == 1
    assert sorted(name for _, name, _ in drive.files) == [
        "SynthLabReport2027.pdf",
        "SynthScan2027.jpg",
    ]
    # the label filter at the API, the window, and the checkpoint taken FIRST
    (listing,) = fake.params_of("messages.list")
    assert listing["labelIds"] == [LABEL] and listing["q"].startswith("after:")
    names = [n for n, _ in fake.params]
    assert names.index("getProfile") < names.index("messages.list")
    assert fake.fetched() == {"mA", "mC"}  # the other label's mail is never fetched
    assert {p["fields"] for p in fake.params_of("messages.get")} == {MESSAGE_PARTS_FIELDS}
    st = await settings(gdb)
    assert st["history_checkpoint"] == str(fake.history_id) and st["listing_checkpoint"] is None
    assert st["initial_done_at"] and st["last_ok_at"]
    assert (st["messages_imported"], st["files_filed"]) == (2, 2)
    rows = await entries(gdb)
    assert set(rows) == {"mA", "mC"}
    row = rows["mA"]
    assert (row["subject"], row["sender"], row["body_text"], row["body_snippet"]) == ("",) * 4
    assert row["recipients"] == "[]" and row["labels"] == "[]"
    assert row["sender_hash"] == gmail_sender_hash(SENDER) and SENDER not in json.dumps(row)
    assert (row["attachment_count"], row["filed_count"]) == (1, 1)
    assert json.loads(row["skipped_json"]) == {}
    (drive_id,) = json.loads(row["filed_drive_ids_json"])  # newest (mC) is filed first
    assert drive_id == "idDrive0002"
    assert row["thread_id"] == "tmA" and row["date"] == "2027-03-01T09:00:00Z"


async def test_drive_only_patient_records_the_document_ids(gdb, clients, drive):
    drive.path = "drive_only"
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthLabReport2027.pdf", pdf(1), "application/pdf")])
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    await gmail_import.run_pass(gdb)
    row = (await entries(gdb))["mA"]
    assert json.loads(row["linked_document_ids"]) == [4001]
    assert json.loads(row["filed_drive_ids_json"]) == []


# ── history: paging, label filter, fallbacks ─────────────────────────────


async def _after_first_run(db, clients, fake) -> None:
    fake.add("mA", parts=[fake.part("SynthLabReport2027.pdf", pdf(1), "application/pdf")])
    fake.history.clear()
    clients.table[PID] = gmail_client(fake)
    await choose(db)
    await gmail_import.run_pass(db)
    assert (await settings(db))["history_checkpoint"] == str(fake.history_id)
    fake.params.clear()


async def test_history_pages_and_only_this_labels_messages(gdb, clients, drive, monkeypatch):
    fake = FakeGmail()
    await _after_first_run(gdb, clients, fake)
    start = fake.history_id
    fake.add("mD", parts=[fake.part("SynthD.pdf", pdf(4), "application/pdf")])
    fake.add("mE", labels=(OTHER_LABEL,), parts=[fake.part("SynthE.pdf", pdf(5), "x/y")])
    fake.add("mF", labels=(), history=False, parts=[fake.part("SynthF.pdf", pdf(6), "x/y")])
    fake.label_added("mF")  # an older mail labelled later arrives as labelAdded
    fake.add("mG", parts=[fake.part("SynthG.pdf", pdf(7), "application/pdf")])
    monkeypatch.setattr(gmail_import, "HISTORY_PAGE_SIZE", 2)

    counts = await gmail_import.run_pass(gdb)

    pages = fake.params_of("history.list")
    assert len(pages) == 2
    assert all(p["startHistoryId"] == str(start) and p["labelId"] == LABEL for p in pages)
    assert all(p["historyTypes"] == ["messageAdded", "labelAdded"] for p in pages)
    assert pages[1]["pageToken"] == "2"
    assert fake.fetched() == {"mD", "mF", "mG"}
    assert counts["history_runs"] == 1 and counts["messages_imported"] == 3
    assert not fake.params_of("messages.list")  # no listing in history mode
    assert (await settings(gdb))["history_checkpoint"] == str(fake.history_id)


async def test_a_message_that_lost_the_label_is_not_recorded(gdb, clients, drive):
    fake = FakeGmail()
    await _after_first_run(gdb, clients, fake)
    fake.add("mH", labels=(), history=False, parts=[fake.part("SynthH.pdf", pdf(8), "x/y")])
    fake.label_added("mH")
    fake.messages["mH"]["labelIds"] = ["TRASH", LABEL]  # labelled, then thrown away
    counts = await gmail_import.run_pass(gdb)
    assert counts["not_labelled"] == 1 and "mH" not in await entries(gdb)
    assert len(drive.files) == 1  # only mA from the first run
    assert (await settings(gdb))["history_checkpoint"] == str(fake.history_id)


async def test_expired_history_falls_back_to_a_bounded_relist(gdb, clients, drive, fixed_now):
    fake = FakeGmail()
    await _after_first_run(gdb, clients, fake)
    fake.history_floor = 5000  # every older start id is expired (HTTP 404)
    fake.history_id = 6000
    fake.add("mI", parts=[fake.part("SynthI.pdf", pdf(9), "application/pdf")], history=False)

    counts = await gmail_import.run_pass(gdb)

    assert counts["history_expired"] == 1 and counts["listings_done"] == 1
    (listing,) = fake.params_of("messages.list")
    # last good run 2027-03-10, minus the margin (2 days) and Gmail's day boundary (1 day)
    assert listing["q"] == "after:2027/03/07" and listing["labelIds"] == [LABEL]
    assert fake.fetched() == {"mI"} and counts["already_imported"] == 1
    st = await settings(gdb)
    assert st["history_checkpoint"] == "6000"
    assert st["relist_after_date"] is None and st["listing_checkpoint"] is None


async def test_a_history_longer_than_the_bound_also_relists(gdb, clients, drive, monkeypatch):
    fake = FakeGmail()
    await _after_first_run(gdb, clients, fake)
    fake.add("mD", parts=[fake.part("SynthD.pdf", pdf(4), "application/pdf")])
    fake.add("mE", parts=[fake.part("SynthE.pdf", pdf(5), "application/pdf")])
    monkeypatch.setattr(gmail_import, "HISTORY_PAGE_SIZE", 1)
    monkeypatch.setattr(gmail_import, "MAX_HISTORY_PAGES", 1)
    counts = await gmail_import.run_pass(gdb)
    assert counts["history_too_long"] == 1 and counts["listings_done"] == 1
    assert fake.fetched() == {"mD", "mE"}
    assert (await settings(gdb))["history_checkpoint"] == str(fake.history_id)


async def test_a_message_is_never_fetched_twice(gdb, clients, drive):
    fake = FakeGmail()
    await _after_first_run(gdb, clients, fake)
    # a second listing of the same label (e.g. after a fallback)
    await gdb.update_gmail_import_state(patient_id=PID, label_id=LABEL, history_checkpoint=None)
    counts = await gmail_import.run_pass(gdb)
    assert counts["already_imported"] == 1 and fake.fetched() == set()
    assert len(drive.files) == 1
    # and a history pass without changes fetches nothing either
    fake.params.clear()
    await gmail_import.run_pass(gdb)
    assert fake.fetched() == set() and fake.params_of("history.list")


# ── screens and de-duplication ───────────────────────────────────────────


async def test_screens_and_dedupe(gdb, clients, drive):
    known = jpeg(77, 25_000)
    await gdb.insert_document(
        make_doc(file_id="gdrive:idKnown1316", gdrive_md5=md5(known)), patient_id=PID
    )
    fake = FakeGmail()
    oversize = fake.part(
        "SynthHuge2027.pdf", pdf(99), "application/pdf", size=dashboard_upload.MAX_FILE_BYTES + 1
    )
    fake.add(
        "mA",
        day=2,  # the newest: listed (and filed) first
        parts=[
            fake.part("SynthReport2027.pdf", pdf(1), "application/pdf"),
            fake.part("SynthReportCopy2027.pdf", pdf(1), "application/pdf"),
            fake.part("SynthArchive2027.zip", b"PK\x03\x04" + bytes(5000), "application/zip"),
            fake.part("logo.png", png(16, 16), "image/png"),
            fake.part("SynthGenome2027.vcf", b"##fileformat=VCFv4.2\n" * 50, "text/x-vcard"),
            fake.part("SynthOld2027.jpg", known, "image/jpeg"),
            fake.part("SynthTool2027.exe", b"MZ\x90\x00" + bytes(5000), "application/x-dosexec"),
            oversize,
        ],
    )
    fake.add("mB", parts=[fake.part("SameReportAgain2027.pdf", pdf(1), "application/pdf")])
    fake.history.clear()
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)

    counts = await gmail_import.run_pass(gdb)

    assert [name for _, name, _ in drive.files] == ["SynthReport2027.pdf"]
    rows = await entries(gdb)
    assert json.loads(rows["mA"]["skipped_json"]) == {
        "archive_refused": 1,
        "duplicate": 2,
        "file_too_large": 1,
        "raw_genotype_excluded": 1,
        "signature_image": 1,
        "type_not_allowed": 1,
    }
    assert (rows["mA"]["attachment_count"], rows["mA"]["filed_count"]) == (8, 1)
    # the same file in a later message: a duplicate of what sits in the inbox
    assert json.loads(rows["mB"]["skipped_json"]) == {"duplicate": 1}
    assert rows["mB"]["filed_count"] == 0
    # the oversize part and the body are never downloaded
    downloaded = {p["id"] for p in fake.params_of("attachments.get")}
    assert oversize["body"]["attachmentId"] not in downloaded
    assert len(downloaded) == 8  # every screened part of mA, plus the one of mB
    assert counts["skipped_duplicate"] == 3 and counts["files_filed"] == 1


# ── temporary failures, budgets, caps ────────────────────────────────────


async def test_a_drive_failure_records_nothing_and_keeps_the_checkpoint(gdb, clients, drive):
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthLabReport2027.pdf", pdf(1), "application/pdf")])
    fake.history.clear()
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    drive.fail = True

    counts = await gmail_import.run_pass(gdb)

    assert counts["deferred_store_failed"] == 1 and counts["messages_imported"] == 0
    assert await entries(gdb) == {}
    st = await settings(gdb)
    assert st["history_checkpoint"] is None and st["listing_checkpoint"] == str(fake.history_id)
    assert st["last_ok_at"] is None and st["last_run_at"]

    drive.fail = False
    counts = await gmail_import.run_pass(gdb)
    assert counts["messages_imported"] == 1 and set(await entries(gdb)) == {"mA"}
    assert (await settings(gdb))["history_checkpoint"] == str(fake.history_id)


async def test_the_message_budget_ends_a_run_early_without_an_error(
    gdb, clients, drive, monkeypatch
):
    monkeypatch.setattr(gmail_import, "MAX_MESSAGES_PER_RUN", 1)
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthA.pdf", pdf(1), "application/pdf")])
    fake.add("mB", parts=[fake.part("SynthB.pdf", pdf(2), "application/pdf")], day=2)
    fake.history.clear()
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    counts = await gmail_import.run_pass(gdb)
    assert counts["deferred_message_budget"] == 1 and counts["messages_imported"] == 1
    st = await settings(gdb)
    assert st["history_checkpoint"] is None and st["last_ok_at"]  # a budget is no error
    await gmail_import.run_pass(gdb)
    assert set(await entries(gdb)) == {"mA", "mB"}
    assert (await settings(gdb))["history_checkpoint"] == str(fake.history_id)


async def test_the_daily_file_cap_is_durable(gdb, clients, drive, monkeypatch):
    monkeypatch.setattr(gmail_import, "MAX_FILES_PER_DAY", 1)
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthA.pdf", pdf(1), "application/pdf")])
    fake.add("mB", parts=[fake.part("SynthB.pdf", pdf(2), "application/pdf")], day=2)
    fake.history.clear()
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    counts = await gmail_import.run_pass(gdb)
    assert counts["files_filed"] == 1 and counts["deferred_daily_file_cap"] == 1
    fake.params.clear()
    counts = await gmail_import.run_pass(gdb)  # the count comes from email_entries
    assert counts["deferred_daily_file_cap"] == 1 and fake.params == []


async def test_a_patient_at_the_document_cap_makes_no_gmail_call(gdb, clients, drive, monkeypatch):
    monkeypatch.setattr("oncofiles.config.MAX_DOCUMENTS_PER_PATIENT", 1)
    await gdb.insert_document(make_doc(file_id="gdrive:idCap1316"), patient_id=PID)
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthA.pdf", pdf(1), "application/pdf")])
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    counts = await gmail_import.run_pass(gdb)
    assert counts["deferred_document_cap"] == 1 and fake.params == []


# ── isolation ────────────────────────────────────────────────────────────


async def test_each_patient_is_read_only_with_its_own_grant(gdb, clients, drive):
    await gdb.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name, caregiver_email) VALUES (?,?,?,?)",
        (THIRD_PID, "synth1316-c", "Cyril Synteticky", "third1316@example.test"),
    )
    await gdb.db.commit()
    fake_a, fake_b = FakeGmail(), FakeGmail()
    fake_a.add("mOwnA", parts=[fake_a.part("SynthA2027.pdf", pdf(1), "application/pdf")])
    fake_b.add("mOwnB", parts=[fake_b.part("SynthB2027.pdf", pdf(2), "application/pdf")])
    clients.table[PID] = gmail_client(fake_a)
    clients.table[OTHER_PID] = gmail_client(fake_b)
    clients.table[THIRD_PID] = None  # a Drive grant without the Gmail scope
    for pid in (PID, OTHER_PID, THIRD_PID):
        await choose(gdb, pid)

    counts = await gmail_import.run_pass(gdb)

    assert counts["patients"] == 3
    assert counts["patients_ok"] == 2
    assert counts["no_grant"] == 1
    assert fake_a.fetched() == {"mOwnA"} and fake_b.fetched() == {"mOwnB"}
    assert sorted((pid, name) for pid, name, _ in drive.files) == sorted(
        [(PID, "SynthA2027.pdf"), (OTHER_PID, "SynthB2027.pdf")]
    )
    assert set(await entries(gdb, PID)) == {"mOwnA"}
    assert set(await entries(gdb, OTHER_PID)) == {"mOwnB"}
    assert await entries(gdb, THIRD_PID) == {}
    assert sorted(clients.built) == sorted([PID, OTHER_PID, THIRD_PID])


async def test_an_inactive_patient_or_no_label_is_never_read(gdb, clients, drive):
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthA.pdf", pdf(1), "application/pdf")])
    clients.table[PID] = gmail_client(fake)
    clients.table[OTHER_PID] = gmail_client(fake)
    await choose(gdb, PID)
    await gdb.set_gmail_import_label(patient_id=OTHER_PID, label_id=None, updated_by_hash=None)
    await gdb.db.execute("UPDATE patients SET is_active = 0 WHERE patient_id = ?", (PID,))
    await gdb.db.commit()
    counts = await gmail_import.run_pass(gdb)
    assert counts["patients"] == 0 and clients.built == [] and fake.params == []


# ── health: invalid_grant, network ───────────────────────────────────────


async def test_invalid_grant_goes_to_needs_reauth_and_the_patient_waits(gdb, clients, drive):
    fake = FakeGmail()
    fake.fail["getProfile"] = RefreshError("invalid_grant: Token has been expired or revoked.")
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)

    counts = await gmail_import.run_pass(gdb)

    assert counts["needs_reauth"] == 1
    assert (PID, "gmail") in server._invalid_grant_tokens
    assert server._hard_auth_failures == {}
    built = len(clients.built)
    fake.params.clear()
    counts = await gmail_import.run_pass(gdb)
    assert counts["needs_reauth"] == 1 and fake.params == []
    assert len(clients.built) == built  # not even a client is built until re-auth


async def test_a_network_error_is_network_unavailable_never_a_disconnect(
    gdb, clients, drive, caplog
):
    fake = FakeGmail()
    fake.fail["getProfile"] = socket.gaierror(8, "synthetic: nodename nor servname known")
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    caplog.set_level(logging.WARNING, logger="oncofiles.gmail_import")

    counts = await gmail_import.run_pass(gdb)

    assert counts[NETWORK_UNAVAILABLE] == 1 and counts["error"] == 0
    assert fake.calls["getProfile"] == 3  # the client's own transient retries
    assert server._invalid_grant_tokens == set() and server._hard_auth_failures == {}
    assert "network_unavailable (gaierror)" in caplog.text
    assert "nodename" not in caplog.text


async def test_a_failed_token_refresh_on_the_network_is_counted_as_such(
    gdb, clients, drive, monkeypatch
):
    await choose(gdb)  # clients.table has no entry: _create_patient_clients -> None
    monkeypatch.setattr(
        server, "patient_client_unavailable_reason", lambda pid: NETWORK_UNAVAILABLE
    )
    counts = await gmail_import.run_pass(gdb)
    assert counts[NETWORK_UNAVAILABLE] == 1 and counts["no_grant"] == 0
    assert server._invalid_grant_tokens == set()


async def test_an_unknown_failure_is_logged_by_class_only(gdb, clients, drive, caplog):
    fake = FakeGmail()
    fake.fail["getProfile"] = ValueError(f"synthetic detail {SENDER} {LABEL_NAME}")
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    caplog.set_level(logging.WARNING, logger="oncofiles.gmail_import")
    counts = await gmail_import.run_pass(gdb)
    assert counts["error"] == 1
    assert "gmail_failed (ValueError)" in caplog.text
    assert SENDER not in caplog.text and LABEL_NAME not in caplog.text


# ── no cloud, ever ───────────────────────────────────────────────────────


def test_no_cloud_client_is_reachable_from_the_import_module():
    tree = ast.parse((SRC / "gmail_import.py").read_text())
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    forbidden = (
        "anthropic",
        "oncofiles.enhance",
        "oncofiles.files_api",
        "oncofiles.doc_analysis",
        "oncofiles.prompt_logger",
        "oncofiles.ocr",
        "oncofiles.curated.llm",
        "oncofiles.cloud_guard.cloud_ai_enabled",
    )
    assert not [m for m in imported if m.startswith(forbidden)]
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"_get_client", "FilesClient", "messages_create"}
    # the cloud classification path is retired with its module
    assert not (SRC / "gmail_sync.py").exists()
    assert importlib.util.find_spec("oncofiles.gmail_sync") is None


async def test_a_whole_pass_never_touches_a_cloud_client(gdb, clients, drive):
    fake = FakeGmail()
    fake.add("mA", parts=[fake.part("SynthLabReport2027.pdf", pdf(1), "application/pdf")])
    clients.table[PID] = gmail_client(fake)
    await choose(gdb)
    with (
        patch("oncofiles.enhance._get_client", side_effect=AssertionError("cloud AI")),
        patch("oncofiles.files_api.FilesClient.upload", side_effect=AssertionError("Files API")),
        local_only("gmail_import"),
    ):
        counts = await gmail_import.run_pass(gdb)
    assert counts["files_filed"] == 1


# ── the dashboard routes ─────────────────────────────────────────────────


def _dash_request(db, patient_id=None, *, body=None, headers=None):
    request = MagicMock()
    request.query_params = {"patient_id": patient_id} if patient_id is not None else {}
    request.path_params = {}
    request.headers = {"authorization": "Bearer session:synthetic", **(headers or {})}
    request.cookies = {}
    request.app.state.fastmcp_server._lifespan_result = {"db": db}
    request.json = AsyncMock(return_value=body if body is not None else {})
    return request


async def _call(route, request, email, *, admin=False):
    unauthorized = JSONResponse({"error": "unauthorized"}, status_code=401)
    with (
        patch.object(server, "_get_dashboard_email", return_value=email),
        patch.object(server, "_check_bearer", return_value=unauthorized),
        patch.object(server, "_is_admin_email", return_value=admin),
    ):
        return await route(request)


def _post(db, label_id, patient=SLUG, **kw):
    return _dash_request(db, body={"patient_id": patient, "label_id": label_id}, **kw)


async def test_routes_are_hidden_while_the_flag_is_off(gdb, clients, monkeypatch):
    monkeypatch.setattr("oncofiles.config.GMAIL_CALENDAR_ENABLED", False)
    for route, request in (
        (server.api_gmail_labels, _dash_request(gdb, SLUG)),
        (server.api_gmail_label, _post(gdb, LABEL)),
    ):
        with pytest.raises(HTTPException) as err:
            await route(request)  # no auth patch: the flag answers before auth
        assert err.value.status_code == 404
    assert clients.built == []


async def test_labels_route_lists_user_labels_only(gdb, clients):
    fake = FakeGmail()
    clients.table[PID] = gmail_client(fake)
    resp = await _call(server.api_gmail_labels, _dash_request(gdb, SLUG), CARER)
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    data = json.loads(resp.body)
    assert data["labels"] == [
        {"id": OTHER_LABEL, "name": OTHER_LABEL_NAME},
        {"id": LABEL, "name": LABEL_NAME},
    ]
    assert data["selected"] is None and data["selected_missing"] is False
    assert data["import"]["messages_imported"] == 0


async def test_choose_change_and_clear_the_label(gdb, clients):
    fake = FakeGmail()
    clients.table[PID] = gmail_client(fake)

    resp = await _call(server.api_gmail_label, _post(gdb, LABEL), CARER)
    data = json.loads(resp.body)
    assert resp.status_code == 200 and data["label_name"] == LABEL_NAME and data["changed"]
    st = await settings(gdb)
    assert st["gmail_label_id"] == LABEL and st["updated_by_hash"] == caller_email_hash(CARER)

    await gdb.update_gmail_import_state(
        patient_id=PID, label_id=LABEL, history_checkpoint="1234", initial_done_at="2027-03-01"
    )
    same = await _call(server.api_gmail_label, _post(gdb, LABEL), CARER)
    assert json.loads(same.body)["changed"] is False
    assert (await settings(gdb))["history_checkpoint"] == "1234"  # kept

    other = await _call(server.api_gmail_label, _post(gdb, OTHER_LABEL), CARER)
    assert json.loads(other.body)["changed"] is True
    st = await settings(gdb)
    assert st["gmail_label_id"] == OTHER_LABEL
    assert (st["history_checkpoint"], st["initial_done_at"]) == (None, None)  # fresh listing

    got = json.loads((await _call(server.api_gmail_labels, _dash_request(gdb, SLUG), CARER)).body)
    assert got["selected"] == OTHER_LABEL

    cleared = await _call(server.api_gmail_label, _post(gdb, None), CARER)
    assert json.loads(cleared.body) == {"ok": True, "label_id": None, "changed": True}
    assert (await settings(gdb))["gmail_label_id"] is None


async def test_a_system_or_unknown_label_is_refused(gdb, clients):
    clients.table[PID] = gmail_client(FakeGmail())
    for label, code in (
        ("INBOX", "label_not_found"),
        ("Label_404", "label_not_found"),
        ("bad id!", "bad_request"),
        (123, "bad_request"),
    ):
        resp = await _call(server.api_gmail_label, _post(gdb, label), CARER)
        assert resp.status_code == 400 and json.loads(resp.body)["error"] == code
    assert await settings(gdb) is None
    # clearing needs an explicit null: a body without the key changes nothing
    await choose(gdb)
    missing = await _call(
        server.api_gmail_label, _dash_request(gdb, body={"patient_id": SLUG}), CARER
    )
    assert missing.status_code == 400
    assert (await settings(gdb))["gmail_label_id"] == LABEL


async def test_routes_refuse_foreign_unknown_and_read_only_callers(gdb, clients):
    clients.table[PID] = gmail_client(FakeGmail())
    clients.table[OTHER_PID] = gmail_client(FakeGmail())
    foreign = await _call(server.api_gmail_labels, _dash_request(gdb, OTHER_SLUG), CARER)
    unknown = await _call(server.api_gmail_labels, _dash_request(gdb, "synth1316-zz"), CARER)
    assert foreign.status_code == unknown.status_code == 404 and foreign.body == unknown.body
    post_foreign = await _call(server.api_gmail_label, _post(gdb, LABEL, OTHER_SLUG), CARER)
    post_unknown = await _call(server.api_gmail_label, _post(gdb, LABEL, "synth1316-zz"), CARER)
    assert post_foreign.status_code == post_unknown.status_code == 404
    assert post_foreign.body == post_unknown.body
    admin_get = await _call(
        server.api_gmail_labels,
        _dash_request(gdb, OTHER_SLUG),
        "admin1316@example.test",
        admin=True,
    )
    admin_post = await _call(
        server.api_gmail_label, _post(gdb, LABEL, OTHER_SLUG), "admin1316@example.test", admin=True
    )
    assert admin_get.status_code == admin_post.status_code == 403
    assert json.loads(admin_get.body)["error"] == "read_only"
    assert OTHER_PID not in clients.built  # the other patient's grant is never built
    assert await settings(gdb, OTHER_PID) is None


async def test_post_from_another_origin_is_refused(gdb, clients):
    clients.table[PID] = gmail_client(FakeGmail())
    resp = await _call(
        server.api_gmail_label,
        _post(gdb, LABEL, headers={"origin": "https://evil.example", "host": "oncofiles.com"}),
        CARER,
    )
    assert resp.status_code == 403 and clients.built == []


async def test_routes_name_the_connection_problem(gdb, clients, monkeypatch):
    # no Gmail grant
    resp = await _call(server.api_gmail_labels, _dash_request(gdb, SLUG), CARER)
    assert resp.status_code == 409 and json.loads(resp.body)["error"] == "gmail_not_connected"
    # the network is down while refreshing the token
    monkeypatch.setattr(
        server, "patient_client_unavailable_reason", lambda pid: NETWORK_UNAVAILABLE
    )
    resp = await _call(server.api_gmail_labels, _dash_request(gdb, SLUG), CARER)
    assert resp.status_code == 503 and json.loads(resp.body)["error"] == NETWORK_UNAVAILABLE
    # a dead grant
    fake = FakeGmail()
    fake.fail["labels.list"] = RefreshError("invalid_grant: synthetic")
    clients.table[PID] = gmail_client(fake)
    resp = await _call(server.api_gmail_labels, _dash_request(gdb, SLUG), CARER)
    assert resp.status_code == 409 and json.loads(resp.body)["error"] == "needs_reauth"
    assert (PID, "gmail") in server._invalid_grant_tokens


# ── logs ─────────────────────────────────────────────────────────────────


async def test_logs_carry_no_label_name_address_or_file_name(gdb, clients, drive, caplog):
    caplog.set_level(logging.DEBUG, logger="oncofiles")
    fake = FakeGmail()
    fake.add(
        "mA",
        parts=[
            fake.part("SynthLabReport2027.pdf", pdf(1), "application/pdf"),
            fake.part("SynthArchive2027.zip", b"PK\x03\x04" + bytes(5000), "application/zip"),
        ],
    )
    clients.table[PID] = gmail_client(fake)
    await _call(server.api_gmail_label, _post(gdb, LABEL), CARER)
    await gmail_import.run_pass(gdb)
    await _call(server.api_gmail_labels, _dash_request(gdb, SLUG), CARER)
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("oncofiles"))
    assert "gmail import: 1 messages, 1 files" in text
    for secret in (LABEL_NAME, OTHER_LABEL_NAME, SENDER, CARER, "SynthLabReport2027", "Archive"):
        assert secret not in text


# ── loop, telemetry, catalogue ───────────────────────────────────────────


def test_the_job_is_a_lifespan_loop_in_the_catalogue():
    assert gmail_import.JOB_ID == "gmail_import"
    assert scheduled_jobs.INTERVAL_LOOPS["gmail_import"] is gmail_import.GMAIL_IMPORT
    assert "gmail_import" in scheduled_jobs.BACKGROUND_LOOP_JOBS
    assert "gmail_import" in scheduled_jobs.CATALOGUE
    assert not {"gmail_sync", "gmail_startup_sync"} & set(scheduled_jobs.CATALOGUE)
    assert gmail_import.GMAIL_IMPORT.interval_s == 15 * 60


async def test_readiness_carries_counts_only(monkeypatch):
    from tests.test_one_scheduler_per_process import OPERATOR_TOKEN, _request

    monkeypatch.setattr(server, "MCP_BEARER_TOKEN", OPERATOR_TOKEN)

    async def one():
        return Counter(
            {
                "patients": 2,
                "patients_ok": 1,
                "messages_imported": 3,
                "files_filed": 4,
                "skipped_duplicate": 2,
                "deferred_store_failed": 1,
                "history_expired": 1,
                NETWORK_UNAVAILABLE: 1,
            }
        )

    await gmail_import.GMAIL_IMPORT.run_once(one)
    request, _ = _request(operator=True)
    body = json.loads((await server.readiness(request)).body)
    job = body["jobs"]["gmail_import"]
    assert job["schedule"] == "every 15 min" and job["runs"] == 1
    s = job["last_summary"]
    assert (s["patients"], s["patients_ok"], s["messages_imported"], s["files_filed"]) == (
        2,
        1,
        3,
        4,
    )
    assert s["files_skipped"] == 2
    assert s["deferred"] == s["history_fallbacks"] == 1
    assert s[NETWORK_UNAVAILABLE] == 1


async def test_loop_waits_the_grace_then_runs_every_interval(monkeypatch):
    sleeps: list[float] = []
    seen: list[int] = []

    async def fake_sleep(s):
        sleeps.append(s)
        if len(sleeps) > 2:
            raise asyncio.CancelledError

    async def one(db, semaphore):
        seen.append(1)
        return Counter({"gmail_disabled": 1})

    monkeypatch.setattr(gmail_import, "gmail_import_iteration", one)
    with pytest.raises(asyncio.CancelledError):
        await gmail_import.GMAIL_IMPORT.loop(
            lambda: gmail_import.gmail_import_iteration(None, None), grace_s=7, sleep=fake_sleep
        )
    assert sleeps[:2] == [7, gmail_import.INTERVAL_S]
    assert len(seen) == 2


async def test_lifespan_starts_the_loop_in_its_local_only_zone(
    monkeypatch,
    lifespan_env,  # noqa: F811
):
    srv = lifespan_env
    monkeypatch.setattr(srv, "SYNC_ENABLED", False)
    seen: dict = {}

    async def fake_loop(db, semaphore):
        seen["zone"] = (local_only_job(), semaphore)

    monkeypatch.setattr(gmail_import, "gmail_import_loop", fake_loop)
    async with srv.lifespan(MagicMock()):
        await asyncio.sleep(0)
    assert seen["zone"] == ("gmail_import", srv._sync_semaphore)


async def test_lifespan_loop_runs_with_sync_disabled_and_stops_with_it(
    monkeypatch,
    lifespan_env,  # noqa: F811
):
    srv = lifespan_env
    monkeypatch.setattr(srv, "SYNC_ENABLED", False)
    async with srv.lifespan(MagicMock()):
        assert scheduler_singleton.current_scheduler() is None
        assert scheduler_singleton.background_loop_running("gmail_import")
        task = scheduler_singleton._loops["gmail_import"]
    await asyncio.sleep(0)
    assert task.cancelled() or task.done()
    assert not scheduler_singleton.background_loop_running("gmail_import")


def test_settings_table_is_classified_for_data_rights_and_the_store_map():
    from oncofiles import data_rights, store_map

    assert "gmail_import_settings" in {r.table for r in data_rights.REGISTRY}
    assert store_map.TABLES["gmail_import_settings"][0] == store_map.OPERATIONAL


def test_relist_window_is_bounded(monkeypatch):
    now = FIXED_NOW
    assert gmail_import._relist_after({}, now) is None
    assert gmail_import._relist_after({"last_ok_at": "2027-03-09T10:00:00Z"}, now) == "2027-03-07"
    # never older than the GMAIL_IMPORT_DAYS window
    monkeypatch.setenv(gmail_import.IMPORT_DAYS_ENV, "3")
    assert gmail_import._relist_after({"last_ok_at": "2027-01-01"}, now) == "2027-03-07"
    assert gmail_import._listing_after({}, now) == date.fromisoformat("2027-03-06")
