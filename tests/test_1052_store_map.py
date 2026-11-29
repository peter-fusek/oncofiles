"""#1052 store map: every DB table is classified (authoritative / read model / operational).

The lock the epic asked for: a new table must be classified in
``oncofiles.store_map`` (and in the #856 data rights registry) in the same PR.
"""

from __future__ import annotations

from pathlib import Path

from oncofiles import data_rights, store_map
from oncofiles.database import Database

DOC = Path(__file__).resolve().parents[1] / "docs" / "architecture" / "store_map.md"


async def _tables(db: Database) -> set[str]:
    async with db.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        return {r[0] for r in await cur.fetchall()}


async def test_every_table_of_the_migrated_schema_is_classified(db: Database):
    tables = await _tables(db)
    unclassified = tables - set(store_map.TABLES)
    assert not unclassified, (
        f"classify these tables in oncofiles/store_map.py (#1052): {sorted(unclassified)}"
    )
    stale = set(store_map.TABLES) - tables
    assert not stale, f"no longer in the schema, remove from store_map: {sorted(stale)}"


def test_every_entry_has_a_known_kind_and_a_note():
    for table, (kind, note) in store_map.TABLES.items():
        assert kind in store_map.KINDS, table
        assert note.strip(), table
    assert store_map.kind_of("documents") == store_map.READ_MODEL
    assert store_map.tables_of(store_map.OPERATIONAL) >= {"inbound_jobs", "activity_log"}


def test_store_map_covers_exactly_the_data_rights_classification():
    """Same table set as #856 (REGISTRY + NOT_PATIENT_DATA): the two lists answer
    different questions about the same schema and can never drift apart."""
    rights = {r.table for r in data_rights.REGISTRY} | set(data_rights.NOT_PATIENT_DATA)
    assert set(store_map.TABLES) == rights


def test_credentials_and_patient_records_are_never_called_a_read_model():
    """A table nothing else can rebuild must not be marked rebuildable."""
    for table in (
        "patients",
        "patient_consents",
        "oauth_tokens",
        "patient_tokens",
        "chat_messages",
        "conversation_entries",
        "clinical_record_audit",
        "inbound_quarantine",
        "trial_accounts",
        "signal_bindings",
    ):
        assert store_map.kind_of(table) == store_map.AUTHORITATIVE_DB, table


def test_fact_verification_is_marked_as_moving_to_drive():
    for table in ("clinical_records", "clinical_record_audit", "fact_rereads"):
        assert "#1052 option A" in store_map.TABLES[table][1], table


def test_the_document_mirrors_the_module():
    text = DOC.read_text(encoding="utf-8")
    assert "store_map.py" in text and "#1052 option A" in text
    for heading in ("authoritative_db", "read_model", "operational"):
        assert heading in text, heading
    # every authoritative table is named on the page
    for table in store_map.tables_of(store_map.AUTHORITATIVE_DB):
        assert f"`{table}`" in text, table
