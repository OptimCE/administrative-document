"""Migration 0007 on the database 0006 leaves behind.

It changes no table: it brings the key description's version 2 into force and
moves the pieces not sent yet to it, because version 1 cannot print the word a
pro rata participant now has. A sent piece keeps the form it was sent with.
"""

from __future__ import annotations

from pathlib import Path

import asyncpg
import pytest

from tests.test_migration_0003 import (
    CURRENT_SQL,
    _build_july_world,
    _counts,
    _july_document,
    _scratch,
)
from tests.test_migration_0003 import MIGRATION_SQL as M0003
from tests.test_migration_0004 import M0004
from tests.test_migration_0005 import M0005
from tests.test_migration_0006 import M0006

pytestmark = pytest.mark.asyncio

_SQL = Path(__file__).resolve().parents[1] / "scripts" / "sql"
M0007 = (_SQL / "migrations" / "0007_key_description_v2.sql").read_text(encoding="utf-8")
SEED_V1 = (_SQL / "seeds" / "0004_wal_key_description.sql").read_text(encoding="utf-8")
SEED_V2 = (_SQL / "seeds" / "0005_wal_key_description_v2.sql").read_text(encoding="utf-8")


async def _upgraded(conn: asyncpg.Connection) -> tuple[int, int]:
    """The July world up to 0006, and two of its pieces: one whose procedure is
    not sent yet, one whose procedure is."""
    world = await _build_july_world(conn)
    open_piece = await _july_document(
        conn, dossier_id=world.dossiers[(5, 1)], doc_type="annex_open", status=1
    )
    for migration in (M0003, M0004, M0005, M0006):
        await conn.execute(migration)
    return open_piece, world.documents["sent"]


async def _templates(conn: asyncpg.Connection) -> list[tuple[int, str, bool]]:
    """Each platform version of the key description: its bundle, and whether it is in force."""
    return [
        (row["version"], row["file_ref"].rstrip("/").rsplit("/", 1)[-1], row["valid_to"] is None)
        for row in await conn.fetch(
            "SELECT version, file_ref, valid_to FROM document_template "
            "WHERE doc_type = 'key_description' AND id_community IS NULL ORDER BY version"
        )
    ]


_BOTH = [(1, "v1", False), (2, "v2", True)]


class TestTheTemplate:
    async def test_version_2_replaces_version_1_on_an_upgraded_database(self, test_db_ready):
        async with _scratch() as conn:
            await _upgraded(conn)
            assert await _templates(conn) == [(1, "v1", True)]

            await conn.execute(M0007)

            assert await _templates(conn) == _BOTH
            assert await conn.fetchval("SELECT max(version) FROM schema_version") == 7

    async def test_on_a_fresh_install(self, test_db_ready):
        async with _scratch(CURRENT_SQL) as conn:
            for migration in (M0003, M0004, M0005, M0006, M0007):
                await conn.execute(migration)

            assert await _templates(conn) == _BOTH

    async def test_whatever_ran_first_and_however_often(self, test_db_ready):
        """The dev stack re-applies the seeds on every start."""
        async with _scratch() as conn:
            await _upgraded(conn)
            for script in (SEED_V1, SEED_V2, M0007, SEED_V1, SEED_V2, M0007):
                await conn.execute(script)

            assert await _templates(conn) == _BOTH


class TestThePieces:
    @staticmethod
    async def _make_key_descriptions(conn: asyncpg.Connection, *pieces: int) -> None:
        """Turn July pieces into key descriptions pinned to version 1."""
        # The guard refuses to re-pin a sent piece: this only sets the scene.
        await conn.execute("ALTER TABLE document DISABLE TRIGGER trg_document_sent_guard")
        await conn.execute(
            "UPDATE document SET doc_type = 'key_description', id_template = "
            "(SELECT id FROM document_template WHERE doc_type = 'key_description') "
            "WHERE id = ANY($1::int[])",
            list(pieces),
        )
        await conn.execute("ALTER TABLE document ENABLE TRIGGER trg_document_sent_guard")

    @staticmethod
    async def _pinned(conn: asyncpg.Connection, piece: int) -> int:
        """The version of the template a piece is pinned to."""
        return int(
            await conn.fetchval(
                "SELECT t.version FROM document d JOIN document_template t ON t.id = d.id_template "
                "WHERE d.id = $1",
                piece,
            )
        )

    async def test_a_piece_not_sent_yet_moves_and_a_sent_one_does_not(self, test_db_ready):
        async with _scratch() as conn:
            open_piece, sent_piece = await _upgraded(conn)
            await self._make_key_descriptions(conn, open_piece, sent_piece)
            before = await _counts(conn)

            await conn.execute(M0007)

            assert await self._pinned(conn, open_piece) == 2
            assert await self._pinned(conn, sent_piece) == 1
            assert await _counts(conn) == before

    async def test_a_communitys_own_form_is_left_alone(self, test_db_ready):
        async with _scratch() as conn:
            await _upgraded(conn)
            own = await conn.fetchval(
                "INSERT INTO document_template (id_community, region, doc_type, version, "
                " valid_from, file_ref) VALUES (1, 1, 'key_description', 1, DATE '2026-11-01', "
                " 's3://optimce-templates/own/key_description/v1/') RETURNING id"
            )

            await conn.execute(M0007)

            row = await conn.fetchrow(
                "SELECT valid_to, file_ref FROM document_template WHERE id = $1", own
            )
            assert row["valid_to"] is None
            assert row["file_ref"].endswith("/own/key_description/v1/")
