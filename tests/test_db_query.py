"""Tests for direct DB query tool — integration-level (real DB round-trip).

The unit-level validator coverage lives in test_query_db_hardened.py.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from oncofiles.database import Database
from oncofiles.tools.db_query import query_db
from tests.helpers import PRIMARY_TEST_UUID, make_doc


def _mock_ctx(db: Database) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = {"db": db, "files": MagicMock()}
    return ctx


@pytest.fixture
def resolve_to_jana():
    """Resolve every query_db call in this file to PRIMARY_TEST_UUID by default."""
    with patch(
        "oncofiles.tools.db_query._resolve_patient_id",
        new=AsyncMock(return_value=PRIMARY_TEST_UUID),
    ) as mocked:
        yield mocked


async def test_select_query(db: Database, resolve_to_jana):
    await db.insert_document(make_doc(file_id="f1"), patient_id=PRIMARY_TEST_UUID)
    ctx = _mock_ctx(db)
    result = json.loads(
        await query_db(
            ctx, f"SELECT COUNT(*) as cnt FROM documents WHERE patient_id = '{PRIMARY_TEST_UUID}'"
        )
    )
    assert "error" not in result, result
    assert result["rows"][0]["cnt"] == 1


async def test_blocks_insert(db: Database, resolve_to_jana):
    ctx = _mock_ctx(db)
    result = json.loads(await query_db(ctx, "INSERT INTO documents (id) VALUES (999)"))
    assert "error" in result


async def test_blocks_delete(db: Database, resolve_to_jana):
    ctx = _mock_ctx(db)
    result = json.loads(await query_db(ctx, "DELETE FROM documents WHERE id = 1"))
    assert "error" in result


async def test_blocks_drop(db: Database, resolve_to_jana):
    ctx = _mock_ctx(db)
    result = json.loads(await query_db(ctx, "DROP TABLE documents"))
    assert "error" in result


async def test_blocks_update(db: Database, resolve_to_jana):
    ctx = _mock_ctx(db)
    result = json.loads(await query_db(ctx, "UPDATE documents SET filename = 'hack' WHERE id = 1"))
    assert "error" in result


async def test_limit_enforced(db: Database, resolve_to_jana):
    for i in range(5):
        await db.insert_document(make_doc(file_id=f"f{i}"), patient_id=PRIMARY_TEST_UUID)
    ctx = _mock_ctx(db)
    result = json.loads(
        await query_db(
            ctx, f"SELECT * FROM documents WHERE patient_id = '{PRIMARY_TEST_UUID}'", limit=3
        )
    )
    assert result["row_count"] == 3


async def test_unknown_table_rejected_by_allowlist(db: Database, resolve_to_jana):
    """Nonexistent table now trips the allow-list before reaching the DB."""
    ctx = _mock_ctx(db)
    result = json.loads(await query_db(ctx, "SELECT * FROM nonexistent_table"))
    assert "error" in result
    assert result == {"error": "query_rejected", "rule": "table_not_allowed"}


async def test_cte_rejected_post_486(db: Database, resolve_to_jana):
    """CTEs are rejected by the hardened validator — document this explicitly."""
    ctx = _mock_ctx(db)
    result = json.loads(
        await query_db(
            ctx,
            "WITH d AS (SELECT * FROM documents"
            f" WHERE patient_id = '{PRIMARY_TEST_UUID}')"
            " SELECT COUNT(*) as c FROM d",
        )
    )
    assert "error" in result
    assert result["rule"] == "cte_not_allowed"


async def test_blocks_cross_patient_query(db: Database, resolve_to_jana):
    """Patient-scoped table without the caller's pid literal is rejected."""
    ctx = _mock_ctx(db)
    result = json.loads(await query_db(ctx, "SELECT * FROM documents"))
    assert "error" in result
    assert result["rule"] == "patient_filter_required"


async def test_denies_admin_only_table_for_non_admin(db: Database, resolve_to_jana):
    """#541: a caregiver cannot read system-wide tables such as sync_history."""
    ctx = _mock_ctx(db)
    for table in ("schema_migrations", "sync_history"):
        result = json.loads(await query_db(ctx, f"SELECT * FROM {table}"))
        assert result == {"error": "query_rejected", "rule": "table_admin_only"}, table


async def test_allows_admin_only_table_for_admin(db: Database, resolve_to_jana):
    from oncofiles.persistent_oauth import _verified_caller_is_admin

    ctx = _mock_ctx(db)
    tok = _verified_caller_is_admin.set(True)
    try:
        result = json.loads(await query_db(ctx, "SELECT * FROM schema_migrations"))
    finally:
        _verified_caller_is_admin.reset(tok)
    assert "error" not in result


async def test_execution_error_uses_safe_error_shape(db: Database, resolve_to_jana):
    """Execution-time exceptions return _safe_error shape, not raw message (#494 F2).

    Before the narrowing, a broad `except Exception` returning f"{type(e).__name__}: {e}"
    could surface SQLite bind-param values or internal paths to the caller. `_safe_error`
    payload is `{"error": "<category>", "kind": "<ExceptionClass>"}` — stable for client
    matching, no raw exception text.
    """
    ctx = _mock_ctx(db)
    boom = RuntimeError("sensitive-bind-param-UUID-must-not-leak")
    with patch(
        "oncofiles.tools.db_query._execute_query",
        new=AsyncMock(side_effect=boom),
    ):
        result = json.loads(
            await query_db(ctx, f"SELECT 1 FROM documents WHERE patient_id = '{PRIMARY_TEST_UUID}'")
        )
    assert result["error"] == "query_db_execution_failed"
    assert result["kind"] == "RuntimeError"
    # The sensitive detail never reaches the caller.
    assert "sensitive-bind-param" not in json.dumps(result)


async def test_non_value_error_from_resolve_propagates(db: Database):
    """Non-ValueError from `_resolve_patient_id` is NOT silently caught as a slug-lookup
    failure anymore (#494 F2). The redundant `(ValueError, Exception)` tuple would have
    masked a DB-connection RuntimeError as "patient lookup failed: ..." — misleading
    AND leaks the raw exception text. Narrowed to `except ValueError` so non-ValueError
    propagates (caller gets 500, log has full trace)."""
    ctx = _mock_ctx(db)
    with (
        patch(
            "oncofiles.tools.db_query._resolve_patient_id",
            new=AsyncMock(side_effect=RuntimeError("db-conn-timeout-leak")),
        ),
        pytest.raises(RuntimeError, match="db-conn-timeout-leak"),
    ):
        await query_db(ctx, "SELECT * FROM schema_migrations")
