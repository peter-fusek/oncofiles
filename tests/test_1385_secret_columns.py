"""#1385: ``data_rights.is_secret_column`` covers every hash / enc / token /
secret column of the migrated schema.

The column list is read from a fresh in-memory database with every migration
applied (the same schema ``tests/test_856_data_rights.py`` checks), so a new
column whose name says it holds a keyed hash, an encrypted blob, a token or a
secret fails here by ``table.column`` until the export rule covers it.
Read-only: nothing is written, the registry is not changed.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from oncofiles import data_rights
from oncofiles.database import Database

# Names that say "secret": keyed hashes, encrypted blobs, tokens, secrets.
_SECRET_NAME = re.compile(r"(_hash$|_enc$|token|secret)")

# Matches the name pattern on purpose but is no secret (data_rights._NOT_SECRET):
# the doctor's surname as used in filenames.
_DELIBERATELY_NOT_SECRET = {"surname_token"}


async def _schema_columns() -> list[tuple[str, str]]:
    db = Database(":memory:")
    await db.connect()
    try:
        await db.migrate()
        async with db.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
            tables = sorted(r[0] for r in await cur.fetchall())
        pairs: list[tuple[str, str]] = []
        for table in tables:
            async with db.db.execute(f'PRAGMA table_info("{table}")') as cur:
                pairs.extend((table, r[1]) for r in await cur.fetchall())
        return pairs
    finally:
        await db.close()


_ALL_COLUMNS = asyncio.run(_schema_columns())
_SECRET_LIKE = [(t, c) for t, c in _ALL_COLUMNS if _SECRET_NAME.search(c)]


def _param(table: str, column: str):
    return pytest.param(table, column, id=f"{table}.{column}")


def test_schema_has_secret_like_columns():
    # Guards the parametrisation below against silently collecting nothing.
    assert len(_SECRET_LIKE) > 20
    names = {c for _, c in _SECRET_LIKE}
    assert {"token_hash", "caller_email_hash", "body_enc", "refresh_token"} <= names


@pytest.mark.parametrize(
    ("table", "column"),
    [_param(t, c) for t, c in _SECRET_LIKE if c not in _DELIBERATELY_NOT_SECRET],
)
def test_secret_like_column_is_never_exported(table: str, column: str):
    assert data_rights.is_secret_column(column), f"{table}.{column} would be exported"


@pytest.mark.parametrize(
    ("table", "column"),
    [_param(t, c) for t, c in _SECRET_LIKE if c in _DELIBERATELY_NOT_SECRET],
)
def test_documented_exception_stays_exported(table: str, column: str):
    assert not data_rights.is_secret_column(column), f"{table}.{column}"


@pytest.mark.parametrize("column", ["created_at", "document_date", "patient_id"])
def test_ordinary_columns_are_not_secret(column: str):
    tables = {t for t, c in _ALL_COLUMNS if c == column}
    assert tables, f"{column} no longer in the schema"
    assert not data_rights.is_secret_column(column)
