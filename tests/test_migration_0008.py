"""Migration 0008: the audit outbox and what an event has yet to tell, on the
database 0007 leaves behind and on a fresh install, the same as ``schema.sql``
declares."""

from __future__ import annotations

from pathlib import Path

import asyncpg
import pytest

from tests.test_migration_0003 import CURRENT_SQL, _build_july_world, _scratch
from tests.test_migration_0003 import MIGRATION_SQL as M0003
from tests.test_migration_0004 import M0004
from tests.test_migration_0005 import M0005
from tests.test_migration_0006 import M0006
from tests.test_migration_0007 import M0007

pytestmark = pytest.mark.asyncio

M0008 = (
    Path(__file__).resolve().parents[1] / "scripts" / "sql" / "migrations" / "0008_audit_outbox.sql"
).read_text(encoding="utf-8")
_BEFORE = (M0003, M0004, M0005, M0006, M0007)


async def _shape(conn: asyncpg.Connection) -> list[tuple]:
    columns = await conn.fetch(
        "SELECT table_name, column_name, udt_name, character_maximum_length, is_nullable, "
        "  column_default "
        "FROM information_schema.columns "
        "WHERE table_name IN ('audit_outbox', 'processed_event') "
        "AND table_schema = current_schema() ORDER BY table_name, ordinal_position"
    )
    constraints = await conn.fetch(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'audit_outbox'::regclass ORDER BY conname"
    )
    indexes = await conn.fetch(
        "SELECT indexname, replace(indexdef, current_schema() || '.', '') FROM pg_indexes "
        "WHERE tablename IN ('audit_outbox', 'processed_event') "
        "AND schemaname = current_schema() ORDER BY indexname"
    )
    return [tuple(row) for row in (*columns, *constraints, *indexes)]


@pytest.mark.parametrize("path", ["upgraded", "fresh"])
async def test_it_ends_as_schema_sql_declares(test_db_ready, path):
    async with _scratch(CURRENT_SQL) as conn:
        declared = await _shape(conn)
    assert ("processed_event", "to_sync", "_int4", None, "YES", None) in declared
    assert ("processed_event", "ends_correction", "varchar", 128, "YES", None) in declared
    assert "ix_processed_event_correction" in {row[0] for row in declared}
    async with _scratch(CURRENT_SQL) if path == "fresh" else _scratch() as conn:
        if path == "upgraded":
            await _build_july_world(conn)
        for migration in (*_BEFORE, M0008, M0008):
            await conn.execute(migration)

        assert await _shape(conn) == declared
        assert await conn.fetchval("SELECT max(version) FROM schema_version") == 8
