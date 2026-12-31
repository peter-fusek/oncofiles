"""A failed migration stops the start and leaves nothing behind."""

from __future__ import annotations

import sqlite3

import pytest

from oncofiles.database import Database, _base


@pytest.fixture
async def small(tmp_path, monkeypatch):
    """A database with two own migrations; ``add(name, sql)`` adds a file."""
    folder = tmp_path / "migrations"
    folder.mkdir()
    monkeypatch.setattr(_base, "MIGRATIONS_DIR", folder)

    def add(name, sql):
        (folder / f"{name}.sql").write_text(sql)

    add("001_first", "CREATE TABLE a (id INTEGER PRIMARY KEY);")
    db = Database(tmp_path / "small.db")
    await db.connect()
    await db.migrate()
    yield db, add
    await db.close()


async def _names(db, sql):
    async with db.db.execute(sql) as c:
        return {r[0] for r in await c.fetchall()}


async def applied(db):
    return await _names(db, "SELECT version FROM schema_migrations")


async def tables(db):
    return await _names(db, "SELECT name FROM sqlite_master WHERE type = 'table'")


@pytest.mark.parametrize(
    "bad",
    [
        "CREATE TABLE b (id INTEGER); INSERT INTO missing VALUES (1);",
        "CREATE TABLE b (id INTEGER); CREATE TABLE a (id INTEGER);",
        "CREATE TABLE b (id INTEGER); NOT SQL;",
        "CREATE TABLE b (id INTEGER);\nCREATE TRIGGER t AFTER INSERT ON a\nBEGIN\n"
        "  DELETE FROM b;\nEND;\nINSERT INTO missing VALUES (1);",
        "ALTER TABLE a ADD COLUMN x TEXT; ALTER TABLE a ADD COLUMN x TEXT; "
        "CREATE TABLE b (id INTEGER); INSERT INTO missing VALUES (1);",
    ],
)
async def test_an_error_rolls_everything_back_and_is_raised(small, bad):
    db, add = small
    add("002_bad", bad)
    add("003_later", "CREATE TABLE c (id INTEGER);")
    with pytest.raises(sqlite3.OperationalError):
        await db.migrate()
    assert await applied(db) == {"001_first"}
    assert not {"b", "c"} & await tables(db)
    assert not db.db.in_transaction
    # corrected, the same start goes on
    add("002_bad", "CREATE TABLE b (id INTEGER);")
    await db.migrate()
    assert await applied(db) == {"001_first", "002_bad", "003_later"}


async def test_a_column_that_exists_already_is_no_error(small):
    db, add = small
    await db.db.execute("ALTER TABLE a ADD COLUMN x TEXT")
    await db.db.commit()
    add("002_column", "ALTER TABLE a ADD COLUMN x TEXT; -- there already\n"
        "ALTER TABLE a ADD COLUMN y TEXT;\n"
        "CREATE TRIGGER t AFTER INSERT ON a BEGIN\n UPDATE a SET y = 'n';\n END;")  # fmt: skip
    await db.migrate()
    assert "002_column" in await applied(db)
    await db.db.execute("INSERT INTO a (x) VALUES ('m')")
    assert await _names(db, "SELECT y FROM a") == {"n"}


async def test_a_locked_database_stops_the_start(small, tmp_path):
    db, add = small
    await db.db.execute("PRAGMA busy_timeout = 0")
    other = sqlite3.connect(tmp_path / "small.db", isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    add("002_next", "CREATE TABLE b (id INTEGER);")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await db.migrate()
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert await applied(db) == {"001_first"}
    await db.migrate()
    assert "b" in await tables(db)


async def test_a_file_with_its_own_transaction_still_fails_closed(small):
    db, add = small
    add("002_rebuild", "PRAGMA foreign_keys = OFF;\nBEGIN;\nCREATE TABLE b (id INTEGER);\n"
        "INSERT INTO missing VALUES (1);\nCOMMIT;")  # fmt: skip
    with pytest.raises(sqlite3.OperationalError):
        await db.migrate()
    assert await applied(db) == {"001_first"} and "b" not in await tables(db)


def test_only_a_transaction_of_its_own_counts():
    own = _base._OWN_TRANSACTION.search
    for sql in ("BEGIN;", "begin immediate;", "BEGIN TRANSACTION;", "COMMIT;", "PRAGMA x = 1;"):
        assert own(f"SELECT 1;\n{sql}\n")
    assert not own("CREATE TRIGGER t AFTER INSERT ON a\nBEGIN\n  DELETE FROM b;\nEND;")
    files = {f.stem for f in _base.MIGRATIONS_DIR.glob("*.sql") if own(f.read_text())}
    assert files == {"035_uuid_pk_swap", "136_outreach_vocabulary"}
