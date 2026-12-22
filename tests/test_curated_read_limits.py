"""Curated Drive reads have size and count limits (``drive_ops`` read limits).

A file over its limit is never read whole and ends as a per-item outcome with
a code; a folder or tree over a listing limit ends the run / probe / index of
that patient with a code. Synthetic data only; the Drive is a fake.
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httplib2
import pytest

from oncofiles.curated import drive_ops, indexer
from oncofiles.curated import runner as runner_mod
from oncofiles.curated.drive_ops import (
    CODE_FILE_TOO_LARGE,
    CODE_LISTING_TOO_LARGE,
    DownloadTooLargeError,
    DriveOps,
    ListingTooLargeError,
)
from oncofiles.curated.runner import CANARY, RunOptions, probe, run_curated
from oncofiles.tools import curated as tool
from tests.helpers import PRIMARY_TEST_UUID, TEST_PATIENT_UUID
from tests.test_curated_runner import GOOD, INBOX, LABS, FakeDrive, _old, fake_extract

SRC = Path(__file__).parent.parent / "src" / "oncofiles"
NOW = datetime(2027, 11, 7, 6, 30, tzinfo=UTC)
DOC, DOC_B = b"NALEZ 14.09.2027", b"NALEZ 15.09.2027"  # invented


def run(d, **opts):
    return run_curated(
        d,
        d.root,
        RunOptions(now=NOW, run_id="test-run", **opts),
        extract_fn=fake_extract,
        propose_fn=lambda contract, text: {**GOOD, "doc_date": "2027-09-14"},
    )


HUGE = 3 * 1024**3  # a listed size no test ever allocates


class SizedDrive(FakeDrive):
    """FakeDrive whose listing can report another size than the content has
    (``listed``: file id -> size; zero = no size in the listing), recording
    every file it was asked to read."""

    def __init__(self):
        self.listed: dict[str, int] = {}
        self.reads: list[str] = []
        super().__init__()

    def _item(self, fid):
        item = super()._item(fid)
        if fid in self.listed:
            item = type(item)(
                item.id, item.name, item.mime, item.parent, self.listed[fid],
                item.sha256, item.md5, item.modified,
            )  # fmt: skip
        return item

    def download(self, fid):
        self.reads.append(fid)
        return super().download(fid)


@pytest.fixture
def small_limits(monkeypatch):
    """Limits small enough for in-memory test files."""
    monkeypatch.setattr(drive_ops, "MAX_SIDECAR_BYTES", 2000)
    monkeypatch.setattr(drive_ops, "MAX_README_BYTES", 200_000)
    monkeypatch.setattr(drive_ops, "MAX_STATE_LOG_BYTES", 5000)
    monkeypatch.setattr(drive_ops, "MAX_CANARY_BYTES", 5000)


# ── the helper itself (a fake Drive HTTP service) ────────────────────────


class _MediaHttp:
    """Answers ranged media requests for a file of ``total`` bytes without
    ever holding it; counts what was served."""

    def __init__(self, total: int):
        self.total, self.served, self.calls = total, 0, 0

    def request(self, uri, method="GET", body=None, headers=None, **kw):
        self.calls += 1
        first, last = map(int, re.match(r"bytes=(\d+)-(\d+)", headers["range"]).groups())
        last = min(last, self.total - 1)
        data = b"x" * (last - first + 1)
        self.served += len(data)
        head = {"status": "206", "content-range": f"bytes {first}-{last}/{self.total}",
                "content-length": str(len(data))}  # fmt: skip
        return httplib2.Response(head), data


class _Request:
    def __init__(self, http):
        self.http, self.uri, self.headers = http, "https://drive.invalid/media", {}


def _gdrive(http, calls: list | None = None):
    files = MagicMock()

    def _media(**kw):
        if calls is not None:
            calls.append(kw)
        return _Request(http)

    files.get_media.side_effect = _media
    files.export_media.side_effect = lambda **kw: _Request(http)
    gdrive = MagicMock()
    gdrive._service.files.return_value = files
    return gdrive


def test_a_listed_size_over_the_limit_is_refused_before_any_request():
    http, calls = _MediaHttp(HUGE), []
    with pytest.raises(DownloadTooLargeError) as err:
        drive_ops.download_capped(_gdrive(http, calls), "f1", max_bytes=1000, listed_size=HUGE)
    assert err.value.code == CODE_FILE_TOO_LARGE
    assert calls == [] and http.calls == 0


def test_a_file_without_a_listed_size_is_stopped_while_it_arrives():
    http = _MediaHttp(HUGE)
    with pytest.raises(DownloadTooLargeError):
        drive_ops.download_capped(_gdrive(http), "f1", max_bytes=1000, listed_size=0)
    # one ranged request, one byte past the limit: never the file
    assert http.calls == 1 and http.served == 1001


def test_a_large_limit_is_read_in_bounded_chunks(monkeypatch):
    monkeypatch.setattr(drive_ops, "DOWNLOAD_CHUNK", 4096)
    http = _MediaHttp(HUGE)
    with pytest.raises(DownloadTooLargeError):
        drive_ops.download_capped(_gdrive(http), "f1", max_bytes=10_000)
    assert http.served <= 10_000 + 4096


def test_a_file_within_the_limit_is_returned_whole():
    http = _MediaHttp(1000)
    assert drive_ops.download_capped(_gdrive(http), "f1", max_bytes=1000) == b"x" * 1000


def test_an_export_is_stopped_at_the_limit():
    http = _MediaHttp(HUGE)
    with pytest.raises(DownloadTooLargeError):
        drive_ops.export_capped(_gdrive(http), "f1", "text/plain", max_bytes=500)
    assert http.served == 501


def test_a_read_back_never_reads_past_what_was_written():
    http = _MediaHttp(HUGE)
    assert drive_ops._read_back(_gdrive(http), "f1", 300) is None
    assert http.served == 301


def _listing_gdrive(pages_asked: list):
    def _list(**kw):
        pages_asked.append(kw)
        base = len(pages_asked) * 1000
        files = [{"id": f"i{base + n}", "name": f"n{n}", "mimeType": "x/y"} for n in range(1000)]
        return MagicMock(execute=lambda: {"files": files, "nextPageToken": "more"})

    gdrive = MagicMock()
    gdrive._service.files.return_value.list.side_effect = _list
    return gdrive


def test_a_folder_listing_stops_at_the_item_limit():
    asked: list = []
    with pytest.raises(ListingTooLargeError) as err:
        drive_ops.list_children(_listing_gdrive(asked), "folder1")
    assert err.value.code == CODE_LISTING_TOO_LARGE
    # the page that crossed the limit is the last one asked for (endless listing)
    assert len(asked) == drive_ops.MAX_FOLDER_ITEMS // 1000 + 1


def test_the_my_drive_root_listing_asks_for_folders_only():
    asked: list = []
    gdrive = MagicMock()
    gdrive._service.files.return_value.list.side_effect = lambda **kw: (
        asked.append(kw) or MagicMock(execute=lambda: {"files": []})
    )
    ops = DriveOps(gdrive)
    assert ops.list_my_drive_root() == []
    assert drive_ops.FOLDER_MIME in asked[0]["q"]


def test_the_runner_interface_has_no_unlimited_read():
    assert not hasattr(DriveOps, "download") and not hasattr(DriveOps, "export")
    assert not hasattr(drive_ops, "download") and not hasattr(drive_ops, "export")


# ── AST lock ─────────────────────────────────────────────────────────────

# Curated code: the package and its tool module. A legitimate exception goes
# here with its reason; today there is none.
UNLIMITED_READ_ALLOWLIST: dict[str, str] = {}
_UNLIMITED = {"download", "export", "get_media", "export_media"}


def _curated_sources():
    yield from sorted((SRC / "curated").rglob("*.py"))
    yield SRC / "tools" / "curated.py"


def test_curated_code_reads_drive_only_through_the_limited_helpers():
    offenders = []
    for path in _curated_sources():
        rel = str(path.relative_to(SRC))
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                name = node.func.attr
                if name in _UNLIMITED and rel != "curated/drive_ops.py":
                    offenders.append(f"{rel}:{node.lineno} .{name}(")
                stated = any(k.arg == "max_bytes" for k in node.keywords)
                if name == "download_capped" and rel != "curated/drive_ops.py" and not stated:
                    offenders.append(f"{rel}:{node.lineno} download_capped without a limit")
            if isinstance(node, ast.Name | ast.Attribute):
                ident = node.id if isinstance(node, ast.Name) else node.attr
                if ident == "MediaIoBaseDownload" and rel != "curated/drive_ops.py":
                    offenders.append(f"{rel}:{node.lineno} MediaIoBaseDownload")
    offenders = [o for o in offenders if o.split(" ")[0] not in UNLIMITED_READ_ALLOWLIST]
    assert offenders == []


def test_every_media_read_in_drive_ops_is_limited():
    """Inside the helper module a media request is built only by the three
    limited readers, and each streamed loop checks its limit."""
    tree = ast.parse((SRC / "curated" / "drive_ops.py").read_text())
    builders = {}
    for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("get_media", "export_media")
            ):
                builders.setdefault(fn.name, set()).add(node.func.attr)
    assert builders == {
        "download_capped": {"get_media"},
        "download_to": {"get_media"},
        "export_capped": {"export_media"},
    }
    for name in ("_stream_capped", "download_to"):
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
        assert "DownloadTooLargeError" in ast.unparse(fn) and "max_bytes" in ast.unparse(fn)


# ── the run ──────────────────────────────────────────────────────────────


def _inbox_pair(d, name, text, sidecar: bytes, listed: int | None = None):
    src = d.add(name, d.folder[INBOX], text)
    side = d.add(name + ".md", d.folder[INBOX], sidecar)
    if listed is not None:
        d.listed[side] = listed
    return src, side


def _held_and_filed(d, side):
    r = run(d, dry_run=False)
    assert r.status == "ok", r.message
    assert side not in d.reads  # never read
    assert r.over_limit == [{"source": f"{INBOX}/big.pdf", "code": runner_mod.SIDECAR_TOO_LARGE}]
    assert f"{INBOX}/big.pdf" in r.awaiting_review
    results = {doc["source"]: doc["result"] for doc in r.documents}
    assert results.get("scan_001.pdf") == "filed" and "big.pdf" not in results
    assert "big.pdf" in d.names(d.folder[INBOX])  # untouched, with its sidecar
    return r


def test_an_oversize_inbox_sidecar_holds_its_document_and_the_run_goes_on(small_limits):
    d = SizedDrive()
    _, side = _inbox_pair(d, "big.pdf", DOC_B, b"x", listed=HUGE)
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    _held_and_filed(d, side)


def test_a_sidecar_without_a_listed_size_is_held_once_it_passes_the_limit(small_limits):
    d = SizedDrive()
    _, side = _inbox_pair(d, "big.pdf", DOC_B, b"y" * 2001, listed=0)
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    d.download_capped = _streaming(d)  # stops at the limit like the real reader
    _held_and_filed(d, side)


def _streaming(d):
    """A limited read that, like the real one, never holds more than the limit."""

    def read(fid, *, max_bytes, listed_size=0):
        drive_ops.check_listed_size(listed_size, max_bytes)
        if len(d.items[fid]["content"]) > max_bytes:
            raise DownloadTooLargeError(f"download over {max_bytes} bytes")
        return d.items[fid]["content"]

    return read


def test_the_probe_counts_an_oversize_sidecar_as_held(small_limits):
    d = SizedDrive()
    src, side = _inbox_pair(d, "big.pdf", DOC_B, b"x", listed=HUGE)
    other = d.add("scan_001.pdf", d.folder[INBOX], DOC)
    p = probe(d, d.root, now=NOW)
    assert side not in d.reads and p.over_limit == 1
    assert src not in p.pending and other in p.pending
    entry = next(e for e in p.inbox if e.id == src)
    assert entry.review is True


def _readme_id(d):
    return d.find(d.root, "README.md")


def test_an_oversize_readme_stops_the_run_for_a_person(small_limits):
    d = SizedDrive()
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    d.listed[_readme_id(d)] = HUGE
    r = run(d, dry_run=False)
    assert r.status == "aborted" and r.code == "readme_too_large"
    assert r.message.startswith("contract:")
    assert d.reads == [] and d.writes == []
    with pytest.raises(runner_mod.ReadmeTooLargeError):
        probe(d, d.root, now=NOW)
    with pytest.raises(runner_mod.ReadmeTooLargeError):
        indexer.scan(d, d.root)
    assert d.reads == []


@pytest.mark.parametrize("name", ["_actions.jsonl", "_changelog.md"])
def test_an_oversize_state_file_stops_the_run_before_its_first_write(small_limits, name):
    d = SizedDrive()
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    state = d.find(d.root, name)
    d.listed[state] = HUGE
    r = run(d, dry_run=False)
    assert r.status == "aborted" and r.code == runner_mod.STATE_FILE_TOO_LARGE
    assert name in r.message
    assert state not in d.reads and d.writes == []  # no canary, nothing moved


def test_a_state_file_that_outgrows_its_listed_size_is_not_read_whole(small_limits):
    d = SizedDrive()
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    state = d.find(d.root, "_actions.jsonl")
    d.items[state]["content"] = b"z" * 5001
    d.listed[state] = 0  # the listing gave no size
    d.download_capped = _streaming(d)
    r = run(d, dry_run=False)
    # reported, the canary stays for a person (the #581 rule for an unwritten log)
    assert r.status == "aborted" and "state files not written (DownloadTooLargeError)" in r.message
    assert d.items[state]["content"] == b"z" * 5001


def test_an_oversize_canary_is_never_read_and_stops_the_run(small_limits):
    d = SizedDrive()
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    canary = d.add(CANARY, d.root, b"dead-run journal-v1\n", modified=_old(30))
    d.listed[canary] = HUGE
    r = run(d, dry_run=False)
    assert r.status == "aborted" and "canary" in r.message and "size limit" in r.message
    assert canary not in d.reads
    assert not [w for w in d.writes if w[0] in ("move", "create", "trash")]


def test_a_folder_over_the_item_limit_ends_the_run_and_the_probe_with_a_code(monkeypatch):
    monkeypatch.setattr(drive_ops, "MAX_FOLDER_ITEMS", 5)
    d = SizedDrive()
    for n in range(6):
        d.add(f"scan_{n:03}.pdf", d.folder[INBOX], DOC)
    r = run(d, dry_run=False)
    assert r.status == "aborted" and r.code == CODE_LISTING_TOO_LARGE
    assert d.reads == [] and d.writes == []
    with pytest.raises(ListingTooLargeError):
        probe(d, d.root, now=NOW)
    with pytest.raises(ListingTooLargeError):
        indexer.scan(d, d.root)


def test_a_tree_over_its_limits_is_not_walked_to_the_end(monkeypatch):
    d = SizedDrive()
    monkeypatch.setattr(drive_ops, "MAX_TREE_ITEMS", 12)  # the fake tree holds 11 at the top
    d.add("a.pdf", d.folder[LABS], b"A")
    d.add("b.pdf", d.folder[LABS], b"B")
    with pytest.raises(ListingTooLargeError):
        runner_mod.walk(d, d.root)
    monkeypatch.setattr(drive_ops, "MAX_TREE_ITEMS", 20000)
    monkeypatch.setattr(drive_ops, "MAX_ROOT_FOLDERS", 3)
    with pytest.raises(ListingTooLargeError):
        runner_mod.walk(d, d.root)


def test_a_deep_tree_over_the_folder_limit_leaves_the_index_file_as_it_was(monkeypatch):
    d = SizedDrive()
    d.add("scan_001.pdf", d.folder[INBOX], DOC)
    parent = d.folder[LABS]
    for n in range(6):  # a chain of nested folders below a DocumentType folder
        parent = d.add(f"deep{n}", parent, folder=True)
    monkeypatch.setattr(drive_ops, "MAX_TREE_FOLDERS", 10)
    r = run(d, dry_run=False)
    # the run did its work and wrote its logs; only the index rewrite is skipped
    assert r.code == CODE_LISTING_TOO_LARGE
    assert any("_index.json not rewritten" in f for f in r.flags)
    assert ("update", "_index.json") not in d.writes
    assert ("update", "_actions.jsonl") in d.writes and ("trash", CANARY) in d.writes


# ── the index ────────────────────────────────────────────────────────────

FILED = "20270914-JanaNovakova-NOU-Labs-Kovacova-OKB.pdf"
OTHER_FILED = "20270915-JanaNovakova-NOU-Labs-Kovacova-OKB.pdf"
SIDECAR = '---\ndoc_date: "2027-09-15"\ndoc_type: Labs\n---\n\n<!-- page 1 -->\nSynteticky riadok\n'


def _filed_drive():
    d = SizedDrive()
    src = d.add(FILED, d.folder[LABS], b"%PDF one")
    side = d.add(FILED + ".md", d.folder[LABS], b"x")
    d.listed[side] = HUGE
    other = d.add(OTHER_FILED, d.folder[LABS], b"%PDF two")
    d.add(OTHER_FILED + ".md", d.folder[LABS], SIDECAR.encode())
    return d, src, side, other


def test_the_index_holds_a_document_with_an_oversize_sidecar_and_goes_on(small_limits):
    d, src, side, other = _filed_drive()
    s = indexer.scan(d, d.root)
    assert side not in d.reads and s.oversize_sidecars == 1
    by_id = {r.gdrive_id: r for r in s.records}
    held = by_id[src]
    assert held.pages == [] and held.sidecar_id == side
    assert held.metadata == {"review_needed": True, indexer.SIDECAR_TOO_LARGE_KEY: True}
    assert held.review_reasons == ["other"]
    assert by_id[other].pages == ["Synteticky riadok"]
    # unchanged at the next index: not looked at again until the file changes
    again = indexer.scan(d, d.root, known={src: held.sidecar_modified})
    assert by_id[src].gdrive_id == src and again.oversize_sidecars == 0
    assert next(r for r in again.records if r.gdrive_id == src).unchanged


def _index_env(d):
    gdrive = MagicMock()
    gdrive.dedicated_copy.return_value = MagicMock()
    return (
        patch(
            "oncofiles.server._create_patient_clients",
            AsyncMock(return_value=(gdrive, None, None, d.root)),
        ),
        patch("oncofiles.curated.drive_ops.DriveOps", lambda _own: d),
    )


async def test_index_patient_reports_the_held_document(db, small_limits):
    d, src, side, other = _filed_drive()
    clients, ops = _index_env(d)
    with clients, ops:
        stats = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert stats["oversize_sidecars"] == 1
    assert stats["errors"] == 0
    assert stats["created"] == len(d.names(d.folder[LABS])) // 2
    assert side not in d.reads
    doc = await db.get_document_by_gdrive_id(src, patient_id=PRIMARY_TEST_UUID)
    assert doc is not None and await db.get_ocr_pages(doc.id) == []


async def test_index_patient_ends_with_a_code_for_a_folder_over_the_limit(db, monkeypatch):
    monkeypatch.setattr(drive_ops, "MAX_FOLDER_ITEMS", 5)
    d = SizedDrive()
    for n in range(6):
        d.add(f"scan_{n:03}.pdf", d.folder[INBOX], b"x")
    clients, ops = _index_env(d)
    with clients, ops:
        out = await tool.index_patient(db, PRIMARY_TEST_UUID)
    assert out == {
        "status": "skipped",
        "reason": CODE_LISTING_TOO_LARGE,
        "code": CODE_LISTING_TOO_LARGE,
    }


# ── the loop: one patient over a limit never stops the others ────────────


async def test_a_round_goes_on_after_one_patient_hits_a_read_limit(db, monkeypatch, caplog):
    from oncofiles.curated.runner import Probe

    seen: list[str] = []

    async def fake_probe(_db, pid, _sig):
        seen.append(pid)
        if pid == PRIMARY_TEST_UUID:
            raise ListingTooLargeError("folder over 5 items")
        return Probe(signature="sig")

    monkeypatch.setattr(tool, "probe_patient", fake_probe)
    monkeypatch.setattr(tool, "_note_onboarding", AsyncMock())
    with caplog.at_level("WARNING"):
        for _ in range(2):
            await tool.continuous_round(
                db, [PRIMARY_TEST_UUID, TEST_PATIENT_UUID], settle_s=0, chunk=1
            )
    assert seen == [PRIMARY_TEST_UUID, TEST_PATIENT_UUID] * 2
    stats = tool.probe_stats()
    assert stats[PRIMARY_TEST_UUID]["probes_skipped"] == {CODE_LISTING_TOO_LARGE: 2}
    assert stats[TEST_PATIENT_UUID]["probes_total"] == 2
    # one line for the patient over the limit (a code, no id), no traceback storm
    lines = [r for r in caplog.records if "read limit" in r.getMessage()]
    assert len(lines) == 1 and PRIMARY_TEST_UUID not in lines[0].getMessage()
    assert not [r for r in caplog.records if r.exc_info]


@pytest.mark.parametrize(
    "exc, code",
    [
        (DownloadTooLargeError("x"), CODE_FILE_TOO_LARGE),
        (ListingTooLargeError("x"), CODE_LISTING_TOO_LARGE),
        (runner_mod.ReadmeTooLargeError("x"), "readme_too_large"),
        (RuntimeError("x"), None),
    ],
)
def test_read_limit_codes(exc, code):
    assert tool._read_limit_code(exc) == code


# ── sidecar edits and re-reads refuse an oversize file with a code ───────


def test_sidecar_edit_paths_refuse_an_oversize_sidecar():
    from datetime import date

    from oncofiles.curated import confirm_review, fact_review_journal, video_audio

    d = SizedDrive()
    side = d.add("x.pdf.md", d.folder[LABS], b"s" * (drive_ops.MAX_SIDECAR_BYTES + 1))
    d.download_capped = _streaming(d)
    with pytest.raises(confirm_review.ConfirmRefusedError, match="sidecar_unreadable"):
        confirm_review.confirm(d, side, date(2027, 1, 5))
    with pytest.raises(fact_review_journal.JournalRefusedError, match="sidecar_unreadable"):
        fact_review_journal.write(d, side, [])
    with pytest.raises(video_audio.AudioRefusedError, match="sidecar_unreadable"):
        video_audio.write(d, side, "before", None)
    assert d.writes == []


def test_a_restore_refuses_an_oversize_backup(small_limits):
    from oncofiles.curated import reocr
    from tests.test_curated_runner import LOGS

    d = SizedDrive()
    side = d.add(FILED + ".md", d.folder[LABS], SIDECAR.encode())
    backup = d.add(f"_reocr-backup-20270105-{FILED}.md", d.folder[LOGS], b"x")
    d.listed[backup] = HUGE
    doc = {"document_id": 7, "filename": FILED, "sidecar_id": side}
    with pytest.raises(reocr.RestoreRefusedError, match=CODE_FILE_TOO_LARGE):
        reocr.restore_sidecar(d, d.root, doc, backup, dry_run=True, now=NOW)
    assert backup not in d.reads and d.writes == []
