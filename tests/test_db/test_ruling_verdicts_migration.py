"""ruling_verdicts: the numbered migration and the base schema path build the same table."""

from __future__ import annotations

import importlib

import aiosqlite

from genesis.db.schema import create_all_tables

MIG = importlib.import_module("genesis.db.migrations.20261203021540_ruling_verdicts")


async def _shape(db) -> list:
    return [
        tuple(r) for r in await (await db.execute("PRAGMA table_info(ruling_verdicts)")).fetchall()
    ]


async def test_the_migration_matches_a_fresh_install_and_is_idempotent():
    async with aiosqlite.connect(":memory:") as fresh, aiosqlite.connect(":memory:") as legacy:
        await create_all_tables(fresh)
        await MIG.up(legacy)
        await MIG.up(legacy)
        assert await _shape(legacy) == await _shape(fresh) != []
