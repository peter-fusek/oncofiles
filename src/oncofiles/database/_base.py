"""Database connection, lifecycle, and migration logic."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)


MIGRATIONS_DIR = Path(__file__).parent.parent.parent.parent / "migrations"


# ── DatabaseBase ──────────────────────────────────────────────────────────────


# a migration that manages its own transaction (a table rebuild)
# (the BEGIN of a trigger body is followed by a statement, not by ";")
_OWN_TRANSACTION = re.compile(
    r"^\s*(?:BEGIN(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?(?:\s+TRANSACTION)?\s*;|COMMIT\b|PRAGMA\b)",
    re.I | re.M,
)


def _column_exists(exc: Exception) -> bool:
    return str(exc).startswith("duplicate column name")


def _statements(sql: str) -> list[str]:
    """The complete statements of a script (a trigger body stays whole)."""
    out, buf = [], ""
    for piece in re.split(r"(?<=;)", sql):
        buf += piece
        if sqlite3.complete_statement(buf):
            out.append(buf.strip())
            buf = ""
    return [*out, buf] if re.sub(r"--[^\n]*", "", buf).strip() else out


class DatabaseBase:
    """Connection, lifecycle, and migration management."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        self._db: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")
        await self._register_functions()

    async def connect_read_only(self) -> None:
        """Open the file strictly read-only (#1386 play cell), creating no file.

        ``mode=ro&immutable=1`` (no ``-shm`` / ``-wal`` side files, works on a
        read-only filesystem) plus ``PRAGMA query_only``, so every write
        statement fails. A database with a non-empty ``-wal`` file next to it is
        refused: ``immutable`` would ignore the pages still in the WAL (write
        the file with a checkpoint, e.g. ``sqlite3 <db> ".backup <copy>"``).
        Production never calls this; it keeps ``connect``."""
        from urllib.parse import quote

        p = Path(self.path).resolve()
        if not p.is_file():
            raise FileNotFoundError("no database file at the configured path")
        wal = p.with_name(p.name + "-wal")
        if wal.exists() and wal.stat().st_size > 0:
            raise RuntimeError("the database has an unchecked -wal file (code: wal_present)")
        self._db = await aiosqlite.connect(f"file:{quote(str(p))}?mode=ro&immutable=1", uri=True)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA query_only = 1")
        await self._register_functions()

    async def _register_functions(self) -> None:
        """SQL functions of our own statements (``query_db`` has its own connection)."""
        from oncofiles.search_match import has_word

        await self.db.create_function("has_word", 2, has_word, deterministic=True)

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    async def ping(self, timeout: float = 2.0) -> None:
        """Bounded ``SELECT 1`` against the local file. Raises on failure or timeout.

        Used by ``/readiness``. Never call from ``/health`` (liveness, no DB).
        """

        async def _probe() -> None:
            async with self.db.execute("SELECT 1") as cursor:
                await cursor.fetchone()

        await asyncio.wait_for(_probe(), timeout=timeout)

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Database not connected. Call connect() first.")
        return self._db

    async def _apply_migration(self, version: str, sql: str) -> None:
        """One migration and its ``schema_migrations`` row, all or nothing.

        Everything runs in one transaction; an error rolls it back and is
        raised, so the start fails and the version is never recorded. The one
        tolerated error is a column that already exists (a database whose
        tracking table is behind its schema): the migration then runs again
        statement by statement, still in one transaction, without that
        statement. A file with its own ``BEGIN`` / ``COMMIT`` / ``PRAGMA``
        lines is run as written, and any error of it is raised."""
        if not re.fullmatch(r"\w+", version):
            raise ValueError("migration file name is not a plain identifier")
        done = f"INSERT OR IGNORE INTO schema_migrations (version) VALUES ('{version}');"
        try:
            if _OWN_TRANSACTION.search(sql):
                await self.db.executescript(sql)
                await self.db.execute(done)
            else:
                try:
                    await self.db.executescript(f"BEGIN IMMEDIATE;\n{sql}\n;{done}\nCOMMIT;")
                except sqlite3.OperationalError as exc:
                    if not _column_exists(exc):
                        raise
                    await self.db.rollback()
                    await self._apply_without_existing_columns(version, sql)
                    await self.db.execute(done)
            await self.db.commit()
        except BaseException as exc:
            await self.db.rollback()
            logger.error("Migration %s failed and was rolled back: %s", version, type(exc).__name__)
            raise

    async def _apply_without_existing_columns(self, version: str, sql: str) -> None:
        await self.db.execute("BEGIN IMMEDIATE")
        for stmt in _statements(sql):
            try:
                await self.db.execute(stmt)
            except sqlite3.OperationalError as exc:
                if not _column_exists(exc):
                    raise
                logger.warning("Migration %s: a column exists already, statement skipped", version)

    async def migrate(self) -> None:
        """Run numbered SQL migration files from migrations/ directory.

        Pattern: migrations/001_description.sql, 002_description.sql, etc.
        Uses a schema_migrations table to track applied migrations and skip
        already-applied ones. Safe to call on already-migrated databases.
        """
        # Ensure tracking table exists (must run before checking applied)
        await self.db.executescript(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  version TEXT PRIMARY KEY,"
            "  applied_at TEXT NOT NULL DEFAULT (datetime('now'))"
            ");"
        )

        # Get already-applied migrations
        async with self.db.execute("SELECT version FROM schema_migrations") as cursor:
            rows = await cursor.fetchall()
        applied = {row["version"] if isinstance(row, dict) else row[0] for row in rows}

        # Run pending migrations in order
        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = sql_file.stem  # e.g. "001_initial_schema"
            if version in applied:
                continue
            await self._apply_migration(version, sql_file.read_text())
