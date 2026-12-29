"""The maintenance cleanup purges links whose memory no longer exists.

The purge used to run inside the boot schema pass on every start (126 s on a
saturated disk); it now runs in the maintenance cleanup, after each boot and daily.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from genesis.db.crud import memory_links
from genesis.db.schema import create_all_tables
from genesis.surplus.jobs.gates import _run_maintenance_gc

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    await create_all_tables(conn)
    yield conn
    await conn.close()


async def test_maintenance_cleanup_purges_orphaned_links(db):
    now = datetime.now(UTC).isoformat()
    await db.execute(
        "INSERT INTO memory_metadata (memory_id, created_at) VALUES ('kept', ?)", (now,)
    )
    await db.commit()
    await memory_links.create(
        db,
        source_id="kept",
        target_id="deleted",
        link_type="supports",
        strength=0.9,
        created_at=(datetime.now(UTC) - timedelta(days=1)).isoformat(),
    )

    await _run_maintenance_gc(db)

    rows = await db.execute_fetchall("SELECT COUNT(*) FROM memory_links")
    assert rows[0][0] == 0
