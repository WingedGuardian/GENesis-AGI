"""Awareness snapshot depth tally: a true 24-hour window, read by a range scan."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta

from genesis.db.crud import awareness_ticks

# The package re-exports the function `awareness`, which shadows the module.
snap = importlib.import_module("genesis.observability.snapshots.awareness")


async def _tick(db, n: int, age: timedelta, depth: str | None) -> None:
    at = (datetime.now(UTC) - age).isoformat()
    await awareness_ticks.create(
        db,
        id=f"t{n}",
        source="scheduled",
        signals_json="[]",
        scores_json="[]",
        created_at=at,
        classified_depth=depth,
    )


async def test_depth_distribution_counts_only_the_last_24_hours(db):
    await _tick(db, 1, timedelta(minutes=5), "Micro")
    await _tick(db, 2, timedelta(hours=23), "Light")
    # Older than 24 hours but on yesterday's date for most of the day: an
    # ISO timestamp ('T') compared with a space-separated bound passes here.
    await _tick(db, 3, timedelta(hours=25), "Deep")
    await _tick(db, 4, timedelta(hours=47), "Deep")

    result = await snap.awareness(db)

    assert result["depth_distribution_24h"] == {"Micro": 1, "Light": 1}
    assert result["ticks_24h"] == 2


async def test_depth_tally_range_scans_the_created_at_index(db):
    cursor = await db.execute("EXPLAIN QUERY PLAN " + snap._DEPTH_TALLY_SQL, ("-86400 seconds",))
    plan = " ".join(row[3] for row in await cursor.fetchall())

    assert "SEARCH awareness_ticks USING INDEX idx_ticks_created" in plan
    assert "idx_ticks_depth" not in plan
