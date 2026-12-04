"""#1137: never read the same page twice.

(a) The curated preview's OCR reading survives a restart (encrypted
``ocr_cache_entries``), reused only for the same patient, bytes and OCR
configuration; (b) a trial's holding reading is reused after the Drive move.
Synthetic bytes and text only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from oncofiles import holding_extract, holding_store
from oncofiles.curated import extract as extract_mod
from oncofiles.curated import ocr_cache
from oncofiles.curated.extract import Extraction
from oncofiles.curated.orientation import tally
from oncofiles.tools import curated as tool
from tests.conftest import PRIMARY_TEST_UUID

PID = PRIMARY_TEST_UUID
OTHER_PID = "00000000-0000-4000-8000-000000001137"
SECRET = "synthetic-holding-secret-1137"
TEXT = "<!-- page 1 -->\nInvented result 2027-05-04\n\n<!-- page 2 -->\n[chart: invented]"
JPEG = b"\xff\xd8\xff" + bytes(40_000)


def _reading(text: str = TEXT) -> Extraction:
    return Extraction(
        text,
        "vision",
        2,
        "synthetic-local",
        rotation=[0, 90],
        rotation_source=["prefilter", "model"],
        chart_pages=[2],
        ocr_version=extract_mod.ocr_version(),
        orientation=tally(["prefilter", "model"], 1),
        retried_pages=[1],
    )


def _counts(**kw) -> dict:
    return {k: kw.get(k, 0) for k in ("hits", "misses", "reused_holding")}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOLDING_STORE_SECRET", SECRET)
    monkeypatch.setattr("oncofiles.config.DATA_DIR", tmp_path)
    monkeypatch.setattr("oncofiles.config.LOCAL_LLM_MODEL", "synthetic-model")
    tool._extract_cache.clear()
    ocr_cache.reset_counters()
    holding_extract.reset_state()
    holding_extract._drain_task = None
    yield
    tool._extract_cache.clear()
    ocr_cache.reset_counters()


@pytest.fixture
def model(monkeypatch):
    calls: list[str] = []

    def fake(name, content, mime_type="", *, min_text_chars=100):
        calls.append(name)
        return _reading()

    monkeypatch.setattr("oncofiles.curated.extract.extract", fake)
    monkeypatch.setattr("oncofiles.curated.llm.configured", lambda: True)
    return calls


@pytest.fixture
async def pdb(db):
    await db.db.execute(
        "INSERT INTO patients (patient_id, slug, display_name) VALUES (?, ?, ?)",
        (OTHER_PID, "synth1137-b", "Bea Synthetic"),
    )
    await db.db.commit()
    return db


async def _rows(db) -> list[dict]:
    async with db.db.execute("SELECT * FROM ocr_cache_entries ORDER BY id") as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _preview(db, content=b"%PDF synthetic scan", pid=PID, name="s.pdf"):
    store = await ocr_cache.load(db, pid)
    ex = tool.cached_extract(name, content, "application/pdf", patient_id=pid, store=store)
    await ocr_cache.save(db, store, real_run=False, ok=True)
    return ex, store


def _restart():
    tool._extract_cache.clear()  # the in-memory cache dies with the process


# ── (a) persistent cache ────────────────────────────────────────────────


async def test_hit_across_a_simulated_restart(pdb, model):
    await _preview(pdb)
    assert model == ["s.pdf"]
    [row] = await _rows(pdb)
    assert b"Invented" not in row["entry_enc"]  # encrypted at rest
    _restart()

    store = await ocr_cache.load(pdb, PID)
    ex = tool.cached_extract(
        "s.pdf", b"%PDF synthetic scan", "application/pdf", patient_id=PID, store=store
    )
    assert model == ["s.pdf"]  # no second model read
    assert ex.text == TEXT
    assert (ex.rotation, ex.rotation_source, ex.chart_pages) == (
        [0, 90],
        ["prefilter", "model"],
        [2],
    )
    assert ex.review_notes() == _reading().review_notes()  # same review signals
    assert ex.orientation["model_calls"] == 0 and ex.retried_pages == []
    assert store.counts == _counts(hits=1)
    # a successful real run consumed it: the transcription is in the sidecar now
    await ocr_cache.save(pdb, store, real_run=True, ok=True)
    assert await _rows(pdb) == []
    assert ocr_cache.counters() == _counts(hits=1, misses=1)


async def test_a_dry_run_or_failed_real_run_keeps_the_entry(pdb, model):
    await _preview(pdb)
    for real, ok in ((False, True), (True, False)):
        _restart()
        store = await ocr_cache.load(pdb, PID)
        tool.cached_extract(
            "s.pdf", b"%PDF synthetic scan", "application/pdf", patient_id=PID, store=store
        )
        await ocr_cache.save(pdb, store, real_run=real, ok=ok)
        assert len(await _rows(pdb)) == 1
    assert model == ["s.pdf"]


async def test_a_changed_byte_is_a_miss(pdb, model):
    await _preview(pdb)
    _restart()
    await _preview(pdb, content=b"%PDF synthetic scaN")
    assert model == ["s.pdf", "s.pdf"]


async def test_a_version_bump_is_a_miss(pdb, model, monkeypatch):
    await _preview(pdb)
    _restart()
    monkeypatch.setattr(extract_mod, "OCR_VERSION", "ocr-v99-synthetic")
    await _preview(pdb)
    assert model == ["s.pdf", "s.pdf"]


async def test_another_mode_or_model_is_a_miss(pdb, model, monkeypatch):
    await _preview(pdb)
    _restart()
    monkeypatch.setattr("oncofiles.config.OCR_REASONING_MARKER", False)
    await _preview(pdb)
    _restart()
    monkeypatch.setattr("oncofiles.config.LOCAL_LLM_MODEL", "another-synthetic-model")
    await _preview(pdb)
    assert model == ["s.pdf"] * 3


async def test_another_patient_is_a_miss(pdb, model):
    await _preview(pdb)
    _restart()
    await _preview(pdb, pid=OTHER_PID)
    assert model == ["s.pdf", "s.pdf"]


async def test_a_row_moved_to_another_patient_never_decrypts(pdb, model):
    await _preview(pdb)
    await pdb.db.execute("UPDATE ocr_cache_entries SET patient_id = ?", (OTHER_PID,))
    await pdb.db.commit()
    _restart()
    await _preview(pdb, pid=OTHER_PID)
    assert model == ["s.pdf", "s.pdf"]  # unreadable = miss, never a guess


async def test_the_memory_cache_is_per_patient(pdb, model):
    tool.cached_extract("s.pdf", b"same bytes", "application/pdf", patient_id=PID)
    tool.cached_extract("s.pdf", b"same bytes", "application/pdf", patient_id=OTHER_PID)
    assert model == ["s.pdf", "s.pdf"]


async def test_an_expired_entry_is_never_read_and_is_deleted(pdb, model):
    await _preview(pdb)
    old = (datetime.now(UTC) - timedelta(days=ocr_cache.TTL_DAYS + 1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    await pdb.db.execute("UPDATE ocr_cache_entries SET created_at = ?", (old,))
    await pdb.db.commit()
    _restart()
    await _preview(pdb)
    assert model == ["s.pdf", "s.pdf"]
    rows = await _rows(pdb)
    assert len(rows) == 1 and rows[0]["created_at"] != old  # the old one was purged


async def test_without_the_secret_nothing_is_stored(pdb, model, monkeypatch):
    monkeypatch.delenv("HOLDING_STORE_SECRET")
    await _preview(pdb)
    assert await _rows(pdb) == []


async def test_a_name_the_exclusion_refuses_never_gets_a_reading(pdb, model):
    await _preview(pdb)
    _restart()
    store = await ocr_cache.load(pdb, PID)
    sha, key = next(iter(store.rows))
    assert store.lookup("s.pdf", "application/pdf", sha, key) is not None
    assert store.lookup("genome_raw_data.pdf", "application/pdf", sha, key) is None


# ── (b) holding reading reused after the Drive move ─────────────────────


async def _trial(db):
    future = (datetime.now(UTC) + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await db.db.execute(
        "INSERT INTO trial_accounts (patient_id, sender_hash, source, trial_ends_at) "
        "VALUES (?, 'synthetic-hash-1137', 'welcome_email', ?)",
        (PID, future),
    )
    await db.db.commit()


async def _held(db, model):
    await _trial(db)
    doc_id = await holding_store.store_document(db, PID, "S.jpg", JPEG, "image/jpeg")
    assert await holding_extract.run_pending(db) == {"done": 1}
    assert model == ["holding.jpg"]
    return doc_id


async def test_the_drive_move_reuses_the_holding_reading(pdb, model):
    await _held(pdb, model)
    store = await ocr_cache.load(pdb, PID)
    ex = tool.cached_extract("Photo2027.jpeg", JPEG, "image/jpeg", patient_id=PID, store=store)
    assert model == ["holding.jpg"]  # the inbox copy is not read again
    assert ex.text == TEXT and ex.chart_pages == [2]
    assert store.counts == _counts(reused_holding=1)
    await ocr_cache.save(pdb, store, real_run=True, ok=True)
    assert await _rows(pdb) == []  # nothing new stored, the held pages stay


async def test_holding_reuse_checks_bytes_version_patient_and_pages(pdb, model, monkeypatch):
    doc_id = await _held(pdb, model)
    store = await ocr_cache.load(pdb, OTHER_PID)  # another patient
    tool.cached_extract("P.jpg", JPEG, "image/jpeg", patient_id=OTHER_PID, store=store)
    store = await ocr_cache.load(pdb, PID)  # other bytes
    tool.cached_extract("P.jpg", JPEG + b"\x00", "image/jpeg", patient_id=PID, store=store)
    assert model == ["holding.jpg", "P.jpg", "P.jpg"]
    # a page changed after the reading: not exactly that reading any more
    await pdb.save_ocr_page(doc_id, 1, "Edited synthetic page", holding_extract.HOLDING_MODEL)
    _restart()
    store = await ocr_cache.load(pdb, PID)
    tool.cached_extract("P.jpg", JPEG, "image/jpeg", patient_id=PID, store=store)
    assert model[-1] == "P.jpg" and len(model) == 4
    # a version bump: the held reading was made under another configuration
    await pdb.save_ocr_page(doc_id, 1, "Invented result 2027-05-04", holding_extract.HOLDING_MODEL)
    _restart()
    monkeypatch.setattr(extract_mod, "OCR_VERSION", "ocr-v99-synthetic")
    store = await ocr_cache.load(pdb, PID)
    tool.cached_extract("P.jpg", JPEG, "image/jpeg", patient_id=PID, store=store)
    assert len(model) == 5
    monkeypatch.undo()


async def test_holding_records_only_the_key_and_metadata(pdb, model):
    import json

    doc_id = await _held(pdb, model)
    async with pdb.db.execute(
        "SELECT structured_metadata FROM documents WHERE id = ?", (doc_id,)
    ) as cur:
        meta = json.loads((await cur.fetchone())[0])
    ocr = meta["holding"]["ocr"]
    assert set(ocr) == {"key", "text_sha256", "meta"}
    assert "Invented" not in json.dumps(ocr)  # never the text itself
