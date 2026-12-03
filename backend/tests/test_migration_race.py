"""Core and share containers run the startup migrations at the same time
against one SQLite file. An additive column must not fail the second one
with "duplicate column name"."""

from __future__ import annotations

import asyncio
import sqlite3

import aiosqlite
import pytest

from asclepius.db.init import _add_column, initialize_database


async def test_add_column_tolerates_existing_column(tmp_path):
    db_path = tmp_path / "a.sqlite"
    async with aiosqlite.connect(db_path) as db:
        await db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        await _add_column(db, "ALTER TABLE t ADD COLUMN c TEXT")
        await _add_column(db, "ALTER TABLE t ADD COLUMN c TEXT")
        cols = [r[1] for r in await (await db.execute("PRAGMA table_info(t)")).fetchall()]
    assert cols.count("c") == 1


async def test_add_column_still_raises_other_errors(tmp_path):
    async with aiosqlite.connect(tmp_path / "b.sqlite") as db:
        with pytest.raises(sqlite3.OperationalError):
            await _add_column(db, "ALTER TABLE missing_table ADD COLUMN c TEXT")


async def test_concurrent_startups_both_succeed(tmp_path):
    db_path = str(tmp_path / "c.sqlite")
    await initialize_database(db_path)
    # Put the DB back in the "needs migration" state for two columns.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP INDEX IF EXISTS idx_region_translations_share")
        conn.execute("ALTER TABLE region_translations DROP COLUMN share_id")
        conn.execute("ALTER TABLE document_shares DROP COLUMN otp_locked_until")
        conn.commit()
    finally:
        conn.close()

    await asyncio.gather(*(initialize_database(db_path) for _ in range(4)))

    conn = sqlite3.connect(db_path)
    try:
        rt = [r[1] for r in conn.execute("PRAGMA table_info(region_translations)")]
        ds = [r[1] for r in conn.execute("PRAGMA table_info(document_shares)")]
    finally:
        conn.close()
    assert rt.count("share_id") == 1
    assert ds.count("otp_locked_until") == 1
