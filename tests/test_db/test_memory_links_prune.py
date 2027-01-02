"""Tests for memory_links.prune_weak()."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from genesis.db.crud import memory_links
from genesis.db.schema import create_all_tables


@pytest.fixture
async def db():
    import aiosqlite

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = None
    await create_all_tables(conn)
    yield conn
    await conn.close()


def _old_date(days_ago: int = 60) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _recent_date() -> str:
    return datetime.now(UTC).isoformat()


@pytest.mark.asyncio
async def test_prune_weak_deletes_old_weak_links(db):
    """Links with strength <= 0.3 and age > 30d are pruned."""
    await memory_links.create(
        db, source_id="a", target_id="b",
        link_type="related_to", strength=0.2,
        created_at=_old_date(60),
    )
    pruned = await memory_links.prune_weak(db, max_strength=0.3, min_age_days=30)
    assert pruned == 1


@pytest.mark.asyncio
async def test_prune_weak_spares_strong_links(db):
    """Links with strength > 0.3 are kept regardless of age."""
    await memory_links.create(
        db, source_id="a", target_id="b",
        link_type="supports", strength=0.8,
        created_at=_old_date(60),
    )
    pruned = await memory_links.prune_weak(db, max_strength=0.3, min_age_days=30)
    assert pruned == 0


@pytest.mark.asyncio
async def test_prune_weak_spares_recent_weak_links(db):
    """Weak links younger than min_age_days are kept."""
    await memory_links.create(
        db, source_id="a", target_id="b",
        link_type="related_to", strength=0.1,
        created_at=_recent_date(),
    )
    pruned = await memory_links.prune_weak(db, max_strength=0.3, min_age_days=30)
    assert pruned == 0


@pytest.mark.asyncio
async def test_prune_weak_returns_zero_on_empty(db):
    """No links to prune returns 0."""
    pruned = await memory_links.prune_weak(db)
    assert pruned == 0


@pytest.mark.asyncio
async def test_prune_weak_boundary_strength(db):
    """Links at exactly max_strength are pruned (<=, not <)."""
    await memory_links.create(
        db, source_id="a", target_id="b",
        link_type="related_to", strength=0.3,
        created_at=_old_date(60),
    )
    pruned = await memory_links.prune_weak(db, max_strength=0.3, min_age_days=30)
    assert pruned == 1


async def _memory(db, memory_id: str) -> None:
    await db.execute(
        "INSERT INTO memory_metadata (memory_id, created_at) VALUES (?, ?)",
        (memory_id, _recent_date()),
    )
    await db.commit()


@pytest.mark.asyncio
async def test_purge_orphans_deletes_links_to_missing_memories(db):
    """A link whose source or target memory is gone is deleted; a link between
    two existing memories is kept, and a second run deletes nothing."""
    for mid in ("m1", "m2"):
        await _memory(db, mid)
    await memory_links.create(db, source_id="m1", target_id="m2", link_type="supports", created_at=_old_date(1))
    await memory_links.create(db, source_id="gone", target_id="m2", link_type="supports", created_at=_old_date(1))
    await memory_links.create(db, source_id="m1", target_id="gone", link_type="supports", created_at=_old_date(1))

    assert await memory_links.purge_orphans(db) == 2
    rows = await db.execute_fetchall("SELECT source_id, target_id FROM memory_links")
    assert [tuple(r) for r in rows] == [("m1", "m2")]
    assert await memory_links.purge_orphans(db) == 0


@pytest.mark.asyncio
async def test_purge_orphans_spares_a_link_younger_than_an_hour(db):
    """store() publishes a memory before writing its metadata row, and another
    memory's linking pass can link to it in that gap: a fresh link whose end has
    no metadata yet may still be valid, so only links over an hour old go."""
    await _memory(db, "m1")
    await memory_links.create(
        db, source_id="m1", target_id="in-flight", link_type="supports",
        created_at=_recent_date(),
    )
    assert await memory_links.purge_orphans(db) == 0


@pytest.mark.asyncio
async def test_purge_orphans_on_an_empty_table(db):
    assert await memory_links.purge_orphans(db) == 0



@pytest.mark.asyncio
async def test_purge_orphans_keeps_links_of_a_memory_with_full_text(db):
    """A save that lost only its metadata row keeps its full text, and its links:
    an end is an orphan only when neither row remains."""
    await _memory(db, "m1")
    await db.execute(
        "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
        "VALUES ('lost', 'body', 'test', '', 'episodic_memory')"
    )
    await memory_links.create(db, source_id="m1", target_id="lost", link_type="supports", created_at=_old_date(1))
    assert await memory_links.purge_orphans(db) == 0


@pytest.mark.asyncio
async def test_purge_orphans_is_not_stopped_by_a_null_full_text_id(db):
    """A NULL id in the full-text table must not stop every purge (the NOT IN trap)."""
    await _memory(db, "m1")
    await db.execute(
        "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
        "VALUES (NULL, 'body', 'test', '', 'episodic_memory')"
    )
    await memory_links.create(db, source_id="m1", target_id="gone", link_type="supports", created_at=_old_date(1))
    assert await memory_links.purge_orphans(db) == 1



@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_purge_orphans_scans_the_full_text_once(db, dry_run):
    """The orphan-end set is computed once per run: the full-text table is read
    in one scan, never by a subquery run for every link row."""
    seen: list[str] = []
    await db.set_trace_callback(seen.append)
    await memory_links.purge_orphans(db, dry_run=dry_run)
    await db.set_trace_callback(None)
    sql = next(s for s in seen if "memory_links" in s and "memory_fts" in s)
    plan = [r[3] for r in await db.execute_fetchall("EXPLAIN QUERY PLAN " + sql)]
    assert len([ln for ln in plan if "VIRTUAL TABLE" in ln]) == 1, plan  # memory_fts
    assert not any("CORRELATED" in ln for ln in plan), plan
