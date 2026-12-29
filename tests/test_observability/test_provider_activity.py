"""Tests for ProviderActivityTracker."""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import aiosqlite

from genesis.observability.provider_activity import ProviderActivityTracker


def test_empty_summary():
    tracker = ProviderActivityTracker()
    result = tracker.summary("nonexistent")
    assert result["calls"] == 0
    assert result["errors"] == 0
    assert result["error_rate"] == 0.0
    assert result["avg_latency_ms"] == 0.0
    assert result["cache_hits"] == 0


def test_record_and_summary():
    tracker = ProviderActivityTracker()
    tracker.record("ollama", latency_ms=100, success=True)
    tracker.record("ollama", latency_ms=200, success=True)
    tracker.record("ollama", latency_ms=300, success=False)

    s = tracker.summary("ollama")
    assert s["calls"] == 3
    assert s["errors"] == 1
    assert s["error_rate"] == round(1 / 3, 4)
    assert s["avg_latency_ms"] == 200.0  # (100+200+300)/3
    assert s["cache_hits"] == 0


def test_cache_hit_tracking():
    tracker = ProviderActivityTracker()
    tracker.record("ollama", latency_ms=0, success=True, cache_hit=True)
    tracker.record("ollama", latency_ms=0, success=True, cache_hit=True)
    tracker.record("ollama", latency_ms=150, success=True)

    s = tracker.summary("ollama")
    assert s["calls"] == 3
    assert s["cache_hits"] == 2
    assert s["cache_hit_rate"] == round(2 / 3, 4)
    # Latency avg excludes cache hits
    assert s["avg_latency_ms"] == 150.0


def test_p95_latency():
    tracker = ProviderActivityTracker()
    # 20 calls: 1-20ms
    for i in range(1, 21):
        tracker.record("test", latency_ms=float(i), success=True)

    s = tracker.summary("test")
    # p95 index = int(20 * 0.95) - 1 = 18 → sorted[18] = 19.0
    assert s["p95_latency_ms"] == 19.0


def test_window_eviction():
    tracker = ProviderActivityTracker(window_seconds=10)

    # Patch time.monotonic to control timestamps
    base = time.monotonic()
    with patch("genesis.observability.provider_activity.time") as mock_time:
        mock_time.monotonic.return_value = base
        tracker.record("p", latency_ms=100, success=True)

        # Move forward 11 seconds — beyond window
        mock_time.monotonic.return_value = base + 11
        tracker.record("p", latency_ms=200, success=True)

        s = tracker.summary("p")
        assert s["calls"] == 1  # Old entry evicted
        assert s["avg_latency_ms"] == 200.0


def test_all_providers_summary():
    tracker = ProviderActivityTracker()
    tracker.record("ollama", latency_ms=100, success=True)
    tracker.record("mistral", latency_ms=200, success=True)

    results = tracker.summary()
    assert isinstance(results, list)
    assert len(results) == 2
    names = {r["provider"] for r in results}
    assert names == {"mistral", "ollama"}


def _space_stamp(dt):
    """SQLite datetime('now') rendering — the schema-default format."""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


async def _db_with_activity(rows, *, stamp=lambda dt: dt.isoformat()):
    """In-memory activity_log; rows are (provider, latency_ms, success,
    cache_hit, age) with age a timedelta before now."""
    db = await aiosqlite.connect(":memory:")
    await db.execute(
        "CREATE TABLE activity_log ("
        "provider TEXT, latency_ms REAL, success INTEGER, "
        "cache_hit INTEGER, error_message TEXT, created_at TEXT)"
    )
    now = datetime.now(UTC)
    await db.executemany(
        "INSERT INTO activity_log VALUES (?, ?, ?, ?, NULL, ?)",
        [
            (provider, latency, int(success), int(cache_hit), stamp(now - age))
            for provider, latency, success, cache_hit, age in rows
        ],
    )
    await db.commit()
    return db


async def test_db_fallback_local_call_does_not_hide_stored_providers():
    """#4183: one RAM-only call must not suppress stored providers."""
    tracker = ProviderActivityTracker()
    tracker.record("owned.local", latency_ms=10, success=True)
    db = await _db_with_activity(
        [
            ("owned.recent", 100, True, False, timedelta(minutes=5)),
            ("owned.recent", 300, False, False, timedelta(minutes=1)),
            ("owned.old", 999, True, False, timedelta(hours=2)),
        ]
    )
    try:
        tracker.set_db(db)
        rows = await tracker.summary_with_db_fallback()
    finally:
        await db.close()
    by_provider = {r["provider"]: r for r in rows}
    assert by_provider["owned.local"]["calls"] == 1
    assert by_provider["owned.recent"]["calls"] == 2
    assert by_provider["owned.recent"]["errors"] == 1
    # The two-hour-old row is outside the one-hour tracker window.
    assert "owned.old" not in by_provider
    assert all(r["window_hours"] == 1 for r in rows)


async def test_db_fallback_includes_space_format_timestamps():
    """Rows stamped by the schema default datetime('now') ('YYYY-MM-DD
    HH:MM:SS', e.g. proactive_memory_hook inserts omitting created_at)
    must count inside the one-hour window: ' ' sorts before the ISO
    cutoff's 'T', so a lexical compare dropped them same-day."""
    tracker = ProviderActivityTracker()
    db = await _db_with_activity(
        [
            ("proactive_memory", 42, True, False, timedelta(minutes=5)),
            ("proactive_memory", 999, True, False, timedelta(hours=2)),
        ],
        stamp=_space_stamp,
    )
    try:
        tracker.set_db(db)
        rows = await tracker.summary_with_db_fallback()
    finally:
        await db.close()
    (row,) = rows
    assert row["provider"] == "proactive_memory"
    assert row["calls"] == 1
    assert row["avg_latency_ms"] == 42.0


async def test_warm_from_db_includes_space_format_timestamps():
    tracker = ProviderActivityTracker()
    db = await _db_with_activity(
        [
            ("proactive_memory", 42, True, False, timedelta(minutes=5)),
            ("proactive_memory", 999, True, False, timedelta(hours=2)),
        ],
        stamp=_space_stamp,
    )
    try:
        tracker.set_db(db)
        await tracker.warm_from_db()
    finally:
        await db.close()
    assert tracker.summary("proactive_memory")["calls"] == 1


async def test_reap_keeps_space_format_rows_inside_retention():
    """A 23-hour-old space-format row is inside the 24h retention span
    and must survive the reap; a 25-hour-old one must not."""
    tracker = ProviderActivityTracker()
    db = await _db_with_activity(
        [
            ("proactive_memory", 42, True, False, timedelta(hours=23)),
            ("proactive_memory", 999, True, False, timedelta(hours=25)),
        ],
        stamp=_space_stamp,
    )
    try:
        tracker.set_db(db)
        deleted = await tracker.reap_old_records()
        cursor = await db.execute("SELECT COUNT(*) FROM activity_log")
        (remaining,) = await cursor.fetchone()
    finally:
        await db.close()
    assert deleted == 1
    assert remaining == 1


async def test_db_fallback_unions_same_provider_without_double_counting():
    """A DB row already in RAM counts once; DB-only rows for the same
    provider still count (RAM preference would hide them)."""
    tracker = ProviderActivityTracker()
    tracker.record("both", latency_ms=100, success=True)  # also in DB below
    db = await _db_with_activity(
        [
            ("both", 100, True, False, timedelta(minutes=5)),
            ("both", 200, True, False, timedelta(minutes=4)),
        ]
    )
    try:
        tracker.set_db(db)
        rows = await tracker.summary_with_db_fallback()
    finally:
        await db.close()
    (row,) = [r for r in rows if r["provider"] == "both"]
    assert row["calls"] == 2
    assert row["avg_latency_ms"] == 150.0


async def test_db_fallback_sub_hour_window_is_not_truncated_to_zero():
    """A 30-minute tracker window must not become a 0-hour DB window."""
    tracker = ProviderActivityTracker(window_seconds=1800)
    db = await _db_with_activity(
        [
            ("stored", 50, True, False, timedelta(minutes=10)),
            ("stored", 999, True, False, timedelta(hours=2)),
        ]
    )
    try:
        tracker.set_db(db)
        rows = await tracker.summary_with_db_fallback()
    finally:
        await db.close()
    (row,) = rows
    assert row["calls"] == 1
    assert row["avg_latency_ms"] == 50.0
    assert row["window_hours"] == 0.5


async def test_db_fallback_db_error_returns_ram_summary():
    class BrokenDB:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("no such table")

    tracker = ProviderActivityTracker()
    tracker.record("local", latency_ms=10, success=True)
    tracker.set_db(BrokenDB())
    rows = await tracker.summary_with_db_fallback()
    assert [r["provider"] for r in rows] == ["local"]
    assert rows[0]["calls"] == 1


async def test_db_fallback_without_db_returns_ram_summary():
    tracker = ProviderActivityTracker()
    tracker.record("local", latency_ms=10, success=True)
    rows = await tracker.summary_with_db_fallback()
    assert [r["provider"] for r in rows] == ["local"]
    assert rows[0]["window_hours"] == 1


def test_all_cache_hits_zero_latency():
    """When all calls are cache hits, latency stats should be zero."""
    tracker = ProviderActivityTracker()
    tracker.record("p", latency_ms=0, success=True, cache_hit=True)
    tracker.record("p", latency_ms=0, success=True, cache_hit=True)

    s = tracker.summary("p")
    assert s["avg_latency_ms"] == 0.0
    assert s["p95_latency_ms"] == 0.0
    assert s["cache_hit_rate"] == 1.0


async def test_db_fallback_drops_providers_outside_the_window():
    """A provider whose records all left the window must not surface as a
    zero-call row in the merged list."""
    tracker = ProviderActivityTracker(window_seconds=10)
    tracker.record("gone", latency_ms=5, success=True)
    with patch("genesis.observability.provider_activity.time") as mock_time:
        base = time.monotonic()
        mock_time.monotonic.return_value = base + 20
        rows = await tracker.summary_with_db_fallback()
    assert rows == []


async def test_db_window_hours_override_bounds_ram_records_too():
    """A db_window_hours override is the one window for RAM and DB, so a
    RAM record older than the tracker's window but inside the override
    still counts."""
    tracker = ProviderActivityTracker(window_seconds=10)
    tracker.record("x", latency_ms=5, success=True)
    with patch("genesis.observability.provider_activity.time") as mock_time:
        base = time.monotonic()
        mock_time.monotonic.return_value = base + 20
        rows = await tracker.summary_with_db_fallback(db_window_hours=1)
    (row,) = rows
    assert row["provider"] == "x"
    assert row["calls"] == 1
    assert row["window_hours"] == 1


async def test_db_fallback_narrow_window_does_not_evict_retained_records():
    """A db_window_hours narrower than the retention window bounds only
    that response: a 90-minute-old RAM-only call in a two-hour tracker is
    outside a one-hour fallback, but must survive for a later
    retention-wide summary (there is no DB copy to recover it from)."""
    tracker = ProviderActivityTracker(window_seconds=7200)
    tracker.record("x", latency_ms=5, success=True)
    with patch("genesis.observability.provider_activity.time") as mock_time:
        base = time.monotonic()
        mock_time.monotonic.return_value = base + 5400  # 90 minutes later
        rows = await tracker.summary_with_db_fallback(db_window_hours=1)
        assert rows == []
        # Still retained for the tracker's own (two-hour) window.
        assert tracker.summary("x")["calls"] == 1
        rows = await tracker.summary_with_db_fallback()
    (row,) = rows
    assert row["provider"] == "x"
    assert row["calls"] == 1
    assert row["window_hours"] == 2
