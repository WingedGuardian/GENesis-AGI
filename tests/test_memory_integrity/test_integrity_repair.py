"""Phase-1 reconcile repair lane — run_reconcile behavior tests.

Adapted from the d0008 migration's test shapes (aged-vs-recent, idempotence,
delete-failure retry, stale-queue-row reset, no-content honesty, empty-install
no-op) plus the lane-specific rails: truncation asymmetry (ghosts proceed,
mirrors skipped), the per-run cap, dependency-outage skip, and the
concurrent-delete re-read guard.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

from genesis.memory import integrity_repair
from genesis.qdrant import collections as qdrant_ops

from .conftest import FakeQdrantClient, build_db

pytestmark = pytest.mark.asyncio

_NOW = datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)
_OLD = (_NOW - timedelta(days=30)).isoformat()  # far older than the 1h floor
_RECENT = (_NOW - timedelta(minutes=5)).isoformat()  # inside the floor — spared


def _fake_delete(client, *, fail_ids: set[str] | None = None):
    """delete_point stand-in operating on FakeQdrantClient's point store."""
    fail_ids = fail_ids or set()

    def _delete(c, *, collection: str, point_id: str) -> None:
        if point_id in fail_ids:
            raise ConnectionError("fake qdrant delete failure")
        client.points.get(collection, {}).pop(point_id, None)

    return _delete


async def _seed(
    path: str,
    memory_id: str,
    *,
    created_at: str,
    status: str = "embedded",
    collection: str = "episodic_memory",
    confidence: float | None = 0.9,
    content: str | None = "restore me",
    tags: str = "life_domain:work project_type:genesis",
) -> None:
    conn = await aiosqlite.connect(path)
    await conn.execute(
        "INSERT INTO memory_metadata "
        "(memory_id, created_at, collection, embedding_status, confidence) "
        "VALUES (?, ?, ?, ?, ?)",
        (memory_id, created_at, collection, status, confidence),
    )
    if content is not None:
        await conn.execute(
            "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
            "VALUES (?, ?, 'test', ?, ?)",
            (memory_id, content, tags, collection),
        )
    await conn.commit()
    await conn.close()


async def _run(path, client, monkeypatch, tmp_path, **kw):
    monkeypatch.setattr(
        qdrant_ops,
        "delete_point",
        _fake_delete(client, **{k: kw.pop(k) for k in ("fail_ids",) if k in kw}),
    )
    conn = await aiosqlite.connect(path)
    conn.row_factory = None
    try:
        return await integrity_repair.run_reconcile(
            db=conn,
            qdrant_client=client,
            db_path=path,
            export_dir=tmp_path / "export",
            now=_NOW,
            **kw,
        )
    finally:
        await conn.close()


async def _db(tmp_path) -> str:
    path = str(tmp_path / "t.db")
    await build_db(path)
    return path


def _points(client_points: dict[str, dict[str, dict]]) -> FakeQdrantClient:
    base = {"episodic_memory": {}, "knowledge_base": {}}
    base.update(client_points)
    return FakeQdrantClient(base)


async def _fetch(path: str, sql: str, *params):
    conn = await aiosqlite.connect(path)
    try:
        cursor = await conn.execute(sql, params)
        return await cursor.fetchall()
    finally:
        await conn.close()


async def _seed_tombstone(path: str, memory_id: str, status: str = "pending") -> None:
    conn = await aiosqlite.connect(path)
    await conn.execute(
        "INSERT INTO deferred_work_queue (id, work_type, priority, payload_json, "
        "deferred_at, deferred_reason, staleness_policy, status, created_at, completed_at) "
        "VALUES (?, 'memory_deferred_delete', 50, ?, ?, 'test', 'drain', ?, ?, ?)",
        (
            f"tomb-{memory_id}",
            json.dumps({"topic": memory_id, "category": "memory_delete",
                        "signal_type": None, "memory_id": memory_id}),
            _OLD,
            status,
            _OLD,
            _OLD if status == "completed" else None,
        ),
    )
    await conn.commit()
    await conn.close()


# ── the core repair pass ─────────────────────────────────────────────────


async def test_repairs_aged_offenders_spares_recent(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    # healthy pair — untouched
    await _seed(path, "ok", created_at=_OLD)
    # aged mirror (embedded, no point) — requeued with confidence + comma tags
    await _seed(path, "mir_old", created_at=_OLD)
    # recent mirror — spared (in-flight window)
    await _seed(path, "mir_new", created_at=_RECENT)
    client = _points(
        {
            "episodic_memory": {
                "ok": {"created_at": _OLD},
                "ghost_old": {"created_at": _OLD},  # aged ghost → deleted
                "ghost_new": {"created_at": _RECENT},  # recent ghost → spared
            }
        }
    )
    await _seed_tombstone(path, "ghost_old", status="completed")

    result = await _run(path, client, monkeypatch, tmp_path)

    assert result.status == "ok"
    assert result.ghosts_deleted == 1
    assert result.ghost_delete_failed == 0
    assert result.mirrors_requeued == 1
    assert not result.truncated and not result.capped

    # ghost_old removed; ghost_new + ok survive in Qdrant.
    assert "ghost_old" not in client.points["episodic_memory"]
    assert "ghost_new" in client.points["episodic_memory"]
    assert "ok" in client.points["episodic_memory"]

    # export written before deletion, one line, payload preserved.
    exports = list((tmp_path / "export").glob("memory_reconcile_ghost_export-*.jsonl"))
    assert len(exports) == 1
    lines = [json.loads(ln) for ln in exports[0].read_text().splitlines()]
    assert [e["point_id"] for e in lines] == ["ghost_old"]
    assert lines[0]["payload"]["created_at"] == _OLD

    # mir_old requeued: metadata → pending; queue row carries confidence 0.9 and
    # space→comma translated tags. mir_new untouched; ok untouched.
    rows = await _fetch(
        path, "SELECT embedding_status FROM memory_metadata WHERE memory_id = 'mir_old'"
    )
    assert rows[0][0] == "pending"
    pend = await _fetch(
        path,
        "SELECT content, tags, confidence, status, source FROM pending_embeddings "
        "WHERE memory_id = 'mir_old'",
    )
    assert pend == [
        ("restore me", "life_domain:work,project_type:genesis", 0.9, "pending", "memory_reconcile")
    ]
    for untouched in ("mir_new", "ok"):
        rows = await _fetch(
            path, "SELECT embedding_status FROM memory_metadata WHERE memory_id = ?", untouched
        )
        assert rows[0][0] == "embedded"
        assert (
            await _fetch(
                path, "SELECT COUNT(*) FROM pending_embeddings WHERE memory_id = ?", untouched
            )
        )[0][0] == 0


async def test_ghost_sweep_deletes_stray_rows(tmp_path, monkeypatch):
    """A ghost (Qdrant point, no metadata row) may still have stray SQLite rows
    keyed by its id in the satellite tables. After the point delete, the sweep
    must remove them — otherwise deleting the point leaves keyword/link/queue
    debris. (d0008 parity; the sweep SQL is otherwise untested.)"""
    path = await _db(tmp_path)
    # Stray rows for a ghost id 'g' — NO memory_metadata row (that's what makes
    # it a ghost). `async with` so a seeding failure can't strand the aiosqlite
    # worker thread and hang interpreter exit.
    async with aiosqlite.connect(path) as conn:
        await conn.execute(
            "INSERT INTO memory_links (source_id, target_id, link_type, strength, created_at) "
            "VALUES ('g', 'other', 'related_to', 1.0, ?)",
            (_OLD,),
        )
        await conn.execute(
            "INSERT INTO pending_embeddings (id, memory_id, content, memory_type, collection, "
            "created_at, status) VALUES ('pe-g', 'g', 'x', 'episodic', 'episodic_memory', ?, 'failed')",
            (_OLD,),
        )
        await conn.execute(
            "INSERT INTO entity_mentions (memory_id, entity_id, provenance, confidence, source, created_at) "
            "VALUES ('g', 'ent1', 'EXTRACTED', 1.0, 'test', ?)",
            (_OLD,),
        )
        await conn.commit()

    await _seed_tombstone(path, "g", status="completed")
    client = _points({"episodic_memory": {"g": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.ghosts_deleted == 1

    for table, col in (
        ("memory_fts", "memory_id"),
        ("pending_embeddings", "memory_id"),
        ("entity_mentions", "memory_id"),
    ):
        rows = await _fetch(path, f"SELECT COUNT(*) FROM {table} WHERE {col} = 'g'")
        assert rows[0][0] == 0, f"{table} stray row not swept"
    links = await _fetch(
        path, "SELECT COUNT(*) FROM memory_links WHERE source_id = 'g' OR target_id = 'g'"
    )
    assert links[0][0] == 0


async def test_second_run_is_noop(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed(path, "mir_old", created_at=_OLD)
    await _seed_tombstone(path, "ghost_old", status="completed")
    client = _points({"episodic_memory": {"ghost_old": {"created_at": _OLD}}})

    first = await _run(path, client, monkeypatch, tmp_path)
    assert first.ghosts_deleted == 1 and first.mirrors_requeued == 1

    second = await _run(path, client, monkeypatch, tmp_path)
    assert second.status == "ok"
    assert second.ghosts_deleted == 0
    assert second.mirrors_requeued == 0
    # no duplicate queue row on the second pass
    assert (
        await _fetch(path, "SELECT COUNT(*) FROM pending_embeddings WHERE memory_id = 'mir_old'")
    )[0][0] == 1


async def test_empty_install_is_noop(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    result = await _run(path, _points({}), monkeypatch, tmp_path)
    assert result.status == "ok"
    assert result.ghosts_deleted == 0 and result.mirrors_requeued == 0
    assert not list((tmp_path / "export").glob("*")) if (tmp_path / "export").exists() else True


# ── failure / safety rails ───────────────────────────────────────────────


async def test_ghost_delete_failure_left_for_retry(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "ghost_bad", status="completed")
    client = _points({"episodic_memory": {"ghost_bad": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path, fail_ids={"ghost_bad"})
    assert result.status == "partial"
    assert result.ghosts_deleted == 0 and result.ghost_delete_failed == 1
    assert "ghost_bad" in client.points["episodic_memory"]  # still there → next run


async def test_ghost_export_failure_skips_deletion(tmp_path, monkeypatch):
    """The export is a PRECONDITION for deletion: if retrieve() fails so the
    payload can't be captured, the ghost's point must NOT be deleted (its content
    would be lost with no recovery net) — it is left for the next run. A ghost
    whose export succeeds is deleted normally."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "g_ok", status="completed")
    await _seed_tombstone(path, "g_bad", status="completed")
    client = _points(
        {"episodic_memory": {"g_ok": {"created_at": _OLD}, "g_bad": {"created_at": _OLD}}}
    )
    real_retrieve = client.retrieve

    def _flaky_retrieve(*, collection_name, ids, **kw):
        if "g_bad" in ids:
            raise ConnectionError("retrieve boom")
        return real_retrieve(collection_name=collection_name, ids=ids, **kw)

    client.retrieve = _flaky_retrieve

    result = await _run(path, client, monkeypatch, tmp_path)

    assert result.ghosts_deleted == 1  # only g_ok
    assert result.status == "partial"
    assert result.details.get("ghost_export_skipped") == 1
    assert "g_bad" in client.points["episodic_memory"]  # NOT deleted → retried
    assert "g_ok" not in client.points["episodic_memory"]
    # export file contains only the successfully-captured ghost
    exports = list((tmp_path / "export").glob("*.jsonl"))
    lines = [json.loads(ln) for ln in exports[0].read_text().splitlines()]
    assert [e["point_id"] for e in lines] == ["g_ok"]


async def test_ghost_absent_at_export_time_is_deferred(tmp_path, monkeypatch):
    """Codex R3: the EMPTY-retrieve path (point vanished between enumeration and
    export) must ALSO be treated as export-failure — export captures only a null,
    so deleting/sweeping could still destroy stray content that IS present. Leave
    it for the next run rather than authorizing the delete."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "g_gone", status="completed")
    client = _points({"episodic_memory": {"g_gone": {"created_at": _OLD}}})

    def _empty_retrieve(*, collection_name, ids, **kw):
        return []  # vanished between scroll and export

    client.retrieve = _empty_retrieve

    result = await _run(path, client, monkeypatch, tmp_path)

    assert result.ghosts_deleted == 0
    assert result.status == "partial"
    assert result.details.get("ghost_export_skipped") == 1
    # export file, if written at all, contains no record for the vanished ghost
    exports = list((tmp_path / "export").glob("*.jsonl"))
    if exports:
        lines = [json.loads(ln) for ln in exports[0].read_text().splitlines()]
        assert all(e["point_id"] != "g_gone" for e in lines)


async def test_ghost_delete_and_sweep_run_under_per_id_lock(tmp_path, monkeypatch):
    """The ghost point-delete + stray-row sweep hold memory_id_lock(pid), so the
    recovery worker (which may hold a 'pending' queue row for this id and takes
    the same lock) can't re-upsert the point between the delete and the sweep."""
    from genesis.memory._locks import memory_id_lock

    path = await _db(tmp_path)
    await _seed_tombstone(path, "g_lk", status="completed")
    client = _points({"episodic_memory": {"g_lk": {"created_at": _OLD}}})
    held: dict[str, bool] = {}

    def _spy_delete(c, *, collection, point_id):
        held["at_delete"] = memory_id_lock(point_id).locked()
        client.points.get(collection, {}).pop(point_id, None)

    monkeypatch.setattr(qdrant_ops, "delete_point", _spy_delete)
    conn = await aiosqlite.connect(path)
    conn.row_factory = None
    try:
        result = await integrity_repair.run_reconcile(
            db=conn,
            qdrant_client=client,
            db_path=path,
            export_dir=tmp_path / "export",
            now=_NOW,
        )
    finally:
        await conn.close()

    assert result.ghosts_deleted == 1
    assert held.get("at_delete") is True  # delete ran inside the id-lock
    assert memory_id_lock("g_lk").locked() is False  # released after


async def test_qdrant_down_skips_run_touching_nothing(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed(path, "mir_old", created_at=_OLD)
    client = FakeQdrantClient(raise_on="scroll")
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.status == "skipped"
    assert result.unknown_reason and "qdrant_unavailable" in result.unknown_reason
    # nothing touched — mirror still 'embedded', no queue row.
    rows = await _fetch(
        path, "SELECT embedding_status FROM memory_metadata WHERE memory_id = 'mir_old'"
    )
    assert rows[0][0] == "embedded"


async def test_point_without_created_at_never_touched(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    client = _points({"episodic_memory": {"ageless": {}}})  # no created_at → can't age
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.ghosts_deleted == 0
    assert "ageless" in client.points["episodic_memory"]


async def test_truncation_skips_mirrors_but_repairs_ghosts(tmp_path, monkeypatch):
    """Truncation asymmetry: a partial point set keeps ghost classification
    sound (metadata read is complete) but cannot prove vector ABSENCE — mirror
    repair must be skipped, mirroring the checker's lying_mirror=-1 sentinel."""
    path = await _db(tmp_path)
    await _seed(path, "mir_old", created_at=_OLD)  # true mirror — must be SKIPPED
    await _seed_tombstone(path, "ghost_a", status="completed")
    await _seed_tombstone(path, "ghost_b", status="completed")
    # Two aged ghosts; max_points=1 truncates the scroll after the first.
    client = _points(
        {
            "episodic_memory": {
                "ghost_a": {"created_at": _OLD},
                "ghost_b": {"created_at": _OLD},
            }
        }
    )
    result = await _run(path, client, monkeypatch, tmp_path, max_points=1)
    assert result.truncated is True
    assert result.status == "partial"
    assert result.mirrors_requeued == 0  # skipped under truncation
    assert result.details.get("mirrors_skipped_truncated") is True
    assert result.ghosts_deleted >= 1  # scanned ghosts still repaired
    rows = await _fetch(
        path, "SELECT embedding_status FROM memory_metadata WHERE memory_id = 'mir_old'"
    )
    assert rows[0][0] == "embedded"  # untouched


async def test_cap_bounds_work_and_flags(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    for i in range(3):
        await _seed(path, f"mir{i}", created_at=_OLD)
    await _seed_tombstone(path, "ghost0", status="completed")
    await _seed_tombstone(path, "ghost1", status="completed")
    await _seed_tombstone(path, "ghost2", status="completed")
    client = _points({"episodic_memory": {f"ghost{i}": {"created_at": _OLD} for i in range(3)}})
    result = await _run(path, client, monkeypatch, tmp_path, max_repairs_per_run=4)
    assert result.capped is True
    assert result.status == "partial"
    # ghosts first (3), then one mirror within the budget of 4.
    assert result.ghosts_deleted == 3
    assert result.mirrors_requeued == 1


# ── mirror-repair edge semantics ─────────────────────────────────────────


async def test_stale_queue_row_reset_to_drainable_pending(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed(path, "m_stale", created_at=_OLD, content="body", tags="wing:memory")
    conn = await aiosqlite.connect(path)
    await conn.execute(
        "INSERT INTO pending_embeddings (id, memory_id, content, memory_type, collection, "
        "created_at, status, error_message) "
        "VALUES ('old-id', 'm_stale', 'stale', 'episodic', 'episodic_memory', ?, 'failed', 'boom')",
        (_OLD,),
    )
    await conn.commit()
    await conn.close()

    result = await _run(path, _points({}), monkeypatch, tmp_path)
    assert result.mirrors_requeued == 1
    rows = await _fetch(
        path,
        "SELECT status, error_message, content, tags FROM pending_embeddings "
        "WHERE memory_id = 'm_stale'",
    )
    assert rows == [("pending", None, "body", "wing:memory")]  # reset + refreshed, no dup


async def test_mirror_without_content_marked_failed(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed(path, "m_nc", created_at=_OLD, content=None)
    result = await _run(path, _points({}), monkeypatch, tmp_path)
    assert result.mirrors_requeued == 0
    assert result.mirrors_skipped_no_content == 1
    rows = await _fetch(
        path, "SELECT embedding_status FROM memory_metadata WHERE memory_id = 'm_nc'"
    )
    assert rows[0][0] == "failed"  # honest vectorless state
    assert (await _fetch(path, "SELECT COUNT(*) FROM pending_embeddings WHERE memory_id = 'm_nc'"))[
        0
    ][0] == 0


async def test_concurrent_delete_between_enumeration_and_repair_skips(tmp_path, monkeypatch):
    """The live re-read guard: a memory deleted after enumeration must be
    skipped — never re-queued (which would resurrect it as a ghost)."""
    path = await _db(tmp_path)
    stale_path = str(tmp_path / "stale.db")
    await build_db(stale_path)
    await _seed(stale_path, "m_race", created_at=_OLD)  # enumeration sees the mirror
    # live db: the row is already gone (concurrent MemoryStore.delete finished)

    real_open = integrity_repair.open_ro_connection

    async def stale_open(p=None):
        return await real_open(stale_path)

    monkeypatch.setattr(integrity_repair, "open_ro_connection", stale_open)
    result = await _run(path, _points({}), monkeypatch, tmp_path)
    assert result.mirrors_requeued == 0
    assert (
        await _fetch(path, "SELECT COUNT(*) FROM pending_embeddings WHERE memory_id = 'm_race'")
    )[0][0] == 0


async def test_knowledge_collection_mirror_requeues_as_knowledge(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed(path, "kb_mir", created_at=_OLD, collection="knowledge_base")
    result = await _run(path, _points({}), monkeypatch, tmp_path)
    assert result.mirrors_requeued == 1
    rows = await _fetch(
        path,
        "SELECT memory_type, collection FROM pending_embeddings WHERE memory_id = 'kb_mir'",
    )
    assert rows == [("knowledge", "knowledge_base")]


# ── Tombstone drain (PR-2: cross-process deferred deletes) ──────────────────


async def _run_rowfactory(path, client, monkeypatch, tmp_path, **kw):
    """Like _run, but with the production Row factory — the tombstone drain
    reads deferred_work_queue rows as dicts (crud.query_pending), which needs
    aiosqlite.Row exactly as the runtime's shared connection provides."""
    monkeypatch.setattr(
        qdrant_ops,
        "delete_point",
        _fake_delete(client, **{k: kw.pop(k) for k in ("fail_ids",) if k in kw}),
    )
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    try:
        return await integrity_repair.run_reconcile(
            db=conn,
            qdrant_client=client,
            db_path=path,
            export_dir=tmp_path / "export",
            now=_NOW,
            **kw,
        )
    finally:
        await conn.close()


async def test_tombstone_drain_deletes_and_completes(tmp_path, monkeypatch):
    """An open tombstone's delete is re-attempted via delete_memory; success
    marks the row completed and counts tombstones_drained — and the id is
    EXCLUDED from ghost classification even though its point is still
    enumerable this run."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "m_tomb")
    client = _points({"episodic_memory": {"m_tomb": {"created_at": _OLD, "content": "x"}}})

    deleted_ids: list[str] = []

    async def fake_delete_memory(mid: str) -> dict:
        deleted_ids.append(mid)
        client.points["episodic_memory"].pop(mid, None)
        return {"qdrant_deleted": 1, "metadata": True}

    result = await _run_rowfactory(
        path, client, monkeypatch, tmp_path, delete_memory=fake_delete_memory
    )
    assert deleted_ids == ["m_tomb"]
    assert result.tombstones_drained == 1
    assert result.status == "ok"
    assert result.ghosts_deleted == 0  # excluded from ghost set, not double-processed
    rows = await _fetch(
        path, "SELECT status FROM deferred_work_queue WHERE id = 'tomb-m_tomb'"
    )
    assert rows == [("completed",)]


async def test_tombstone_drain_failure_stays_pending(tmp_path, monkeypatch):
    """A drain attempt that defers again (Qdrant still down) goes back to
    pending for the next run; the run reports partial with the count."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "m_still")

    async def fake_delete_memory(mid: str) -> dict:
        return {"deferred": True}

    result = await _run_rowfactory(
        path, _points({}), monkeypatch, tmp_path, delete_memory=fake_delete_memory
    )
    assert result.tombstones_drained == 0
    assert result.status == "partial"
    assert result.details.get("tombstones_failed") == 1
    rows = await _fetch(
        path, "SELECT status, attempts FROM deferred_work_queue WHERE id = 'tomb-m_still'"
    )
    assert rows == [("pending", 1)]


async def test_tombstone_without_deleter_skipped_and_excluded(tmp_path, monkeypatch):
    """No delete callable (degraded boot): the drain is skipped loudly, the run
    is partial, and the tombstoned id is still excluded from mirror requeue —
    an intent-marked memory must never be re-embedded."""
    path = await _db(tmp_path)
    await _seed(path, "m_nodel", created_at=_OLD)  # would otherwise be a mirror
    await _seed_tombstone(path, "m_nodel")

    result = await _run_rowfactory(path, _points({}), monkeypatch, tmp_path)
    assert result.status == "partial"
    assert result.details.get("tombstones_skipped_no_deleter") == 1
    assert result.mirrors_requeued == 0
    rows = await _fetch(
        path, "SELECT COUNT(*) FROM pending_embeddings WHERE memory_id = 'm_nodel'"
    )
    assert rows[0][0] == 0


async def test_corrupt_tombstone_discarded(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    conn = await aiosqlite.connect(path)
    await conn.execute(
        "INSERT INTO deferred_work_queue (id, work_type, priority, payload_json, "
        "deferred_at, deferred_reason, staleness_policy, status, created_at) "
        "VALUES ('tomb-bad', 'memory_deferred_delete', 50, 'not json', ?, 'test', "
        "'drain', 'pending', ?)",
        (_OLD, _OLD),
    )
    await conn.commit()
    await conn.close()

    async def fake_delete_memory(mid: str) -> dict:  # pragma: no cover - not reached
        raise AssertionError("must not be called for a corrupt row")

    result = await _run_rowfactory(
        path, _points({}), monkeypatch, tmp_path, delete_memory=fake_delete_memory
    )
    assert result.tombstones_drained == 0
    rows = await _fetch(
        path, "SELECT status FROM deferred_work_queue WHERE id = 'tomb-bad'"
    )
    assert rows == [("discarded",)]


async def test_duplicate_tombstones_for_one_id_drain_once(tmp_path, monkeypatch):
    """Two open tombstone rows for the SAME memory_id (best-effort multi-process
    dedup can produce dups): the drain attempts the delete exactly once, closes
    BOTH rows, counts one drain — and never re-opens a completed row."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "m_dup")
    conn = await aiosqlite.connect(path)
    await conn.execute(
        "INSERT INTO deferred_work_queue (id, work_type, priority, payload_json, "
        "deferred_at, deferred_reason, staleness_policy, status, created_at) "
        "VALUES ('tomb-m_dup-2', 'memory_deferred_delete', 50, ?, ?, 'test', "
        "'drain', 'pending', ?)",
        (
            json.dumps({"topic": "m_dup", "category": "memory_delete",
                        "signal_type": None, "memory_id": "m_dup"}),
            _OLD,
            _OLD,
        ),
    )
    await conn.commit()
    await conn.close()

    calls: list[str] = []

    async def fake_delete_memory(mid: str) -> dict:
        calls.append(mid)
        return {"qdrant_deleted": 1, "metadata": True}

    result = await _run_rowfactory(
        path, _points({}), monkeypatch, tmp_path, delete_memory=fake_delete_memory
    )
    assert calls == ["m_dup"]  # exactly one attempt
    assert result.tombstones_drained == 1
    assert result.details.get("tombstones_failed") is None
    rows = await _fetch(
        path,
        "SELECT id, status FROM deferred_work_queue WHERE work_type = 'memory_deferred_delete' "
        "ORDER BY id",
    )
    assert [(r[0], r[1]) for r in rows] == [
        ("tomb-m_dup", "completed"),
        ("tomb-m_dup-2", "completed"),
    ]


async def test_tombstone_query_failure_reports_partial(tmp_path, monkeypatch):
    """A failed tombstone-queue query must NOT read as a healthy run: the drain
    was skipped, so requested deletions may still be pending (Codex #1270 P2)."""
    path = await _db(tmp_path)

    async def _boom(*a, **k):
        raise RuntimeError("queue table unavailable")

    monkeypatch.setattr(integrity_repair.deferred_crud, "query_pending", _boom)
    result = await _run_rowfactory(path, _points({}), monkeypatch, tmp_path)
    assert result.status == "partial"
    assert result.details.get("tombstone_query_failed") is True
    assert result.tombstones_drained == 0


async def test_drain_with_real_store_delete_end_to_end(tmp_path, monkeypatch):
    """Integration: the drain's pending→processing transition + the REAL
    MemoryStore.delete (write-ahead dedup against the processing row, full
    cascade, step-7 close-out) — the combined path the unit tests fake."""
    from unittest.mock import MagicMock

    import genesis.memory.store as store_mod
    from genesis.memory.store import MemoryStore

    path = await _db(tmp_path)
    await _seed(path, "m_real", created_at=_OLD)  # metadata + fts row
    await _seed_tombstone(path, "m_real")
    client = _points({"episodic_memory": {"m_real": {"created_at": _OLD, "content": "x"}}})
    monkeypatch.setattr(store_mod, "delete_point", _fake_delete(client))

    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    try:
        store = MemoryStore(
            embedding_provider=MagicMock(),
            qdrant_client=client,
            db=conn,
            linker=None,
        )
        result = await integrity_repair.run_reconcile(
            db=conn,
            qdrant_client=client,
            db_path=path,
            export_dir=tmp_path / "export",
            now=_NOW,
            delete_memory=store.delete,
        )
    finally:
        await conn.close()

    assert result.tombstones_drained == 1
    assert result.status == "ok"
    # Memory fully gone across all stores; no duplicate tombstone row created
    # by the write-ahead enqueue (it deduped against the drain's processing row).
    assert await _fetch(path, "SELECT COUNT(*) FROM memory_metadata WHERE memory_id='m_real'") == [(0,)]
    assert await _fetch(path, "SELECT COUNT(*) FROM memory_fts WHERE memory_id='m_real'") == [(0,)]
    assert "m_real" not in client.points["episodic_memory"]
    rows = await _fetch(
        path,
        "SELECT status FROM deferred_work_queue WHERE work_type='memory_deferred_delete'",
    )
    assert [r[0] for r in rows] == ["completed"]


# ── graph-cache invalidation on edge-purging repairs (issue #1641 gap) ────


async def test_ghost_purge_invalidates_the_graph_cache(tmp_path, monkeypatch):
    """The sweep deletes memory_links rows directly (no CRUD), and this module
    carried zero invalidations — the cached graph kept ghost edges until an
    unrelated write refreshed it."""
    path = await _db(tmp_path)
    await _seed(path, "ok", created_at=_OLD)
    await _seed_tombstone(path, "ghost_old", status="completed")
    await _seed_tombstone(path, "ghost_old2", status="completed")
    client = _points(
        {
            "episodic_memory": {
                "ok": {"created_at": _OLD},
                "ghost_old": {"created_at": _OLD},
                "ghost_old2": {"created_at": _OLD},
            }
        }
    )
    calls = []
    monkeypatch.setattr(
        "genesis.memory.graph.invalidate_graph_cache", lambda: calls.append(1)
    )

    result = await _run(path, client, monkeypatch, tmp_path)

    assert result.ghosts_deleted == 2
    assert calls, "an edge-purging repair left the cached graph stale"
    # TWO ghosts, ONE call: with a single ghost this assertion is vacuous
    # (per-row and per-sweep both produce 1) — the second ghost makes it bite.
    assert len(calls) == 1, "invalidation is a flag flip — once per sweep, not per row"


async def test_clean_reconcile_does_not_invalidate(tmp_path, monkeypatch):
    """CONTROL: a sweep that deletes nothing must not dirty the cache."""
    path = await _db(tmp_path)
    await _seed(path, "ok", created_at=_OLD)
    client = _points({"episodic_memory": {"ok": {"created_at": _OLD}}})
    calls = []
    monkeypatch.setattr(
        "genesis.memory.graph.invalidate_graph_cache", lambda: calls.append(1)
    )

    result = await _run(path, client, monkeypatch, tmp_path)

    assert result.ghosts_deleted == 0
    assert not calls


@pytest.mark.asyncio
async def test_partial_ghost_sweep_still_invalidates(tmp_path, monkeypatch):
    """A raise mid-loop AFTER a periodic commit leaves the earlier ghosts'
    memory_links deletions durable — the invalidation must still fire on that
    partial sweep (finally-scoped), or the cached graph keeps the purged edges
    until an unrelated write refreshes it (CodeRabbit Major, PR #1725)."""
    path = await _db(tmp_path)
    await _seed(path, "ok", created_at=_OLD)
    await _seed_tombstone(path, "ghost_old", status="completed")
    await _seed_tombstone(path, "ghost_old2", status="completed")
    client = _points(
        {
            "episodic_memory": {
                "ok": {"created_at": _OLD},
                "ghost_old": {"created_at": _OLD},
                "ghost_old2": {"created_at": _OLD},
            }
        }
    )
    calls = []
    monkeypatch.setattr(
        "genesis.memory.graph.invalidate_graph_cache", lambda: calls.append(1)
    )
    # Commit after every row so the first ghost's deletions are DURABLE before
    # the injected failure on the second — the exact window the finding names.
    monkeypatch.setattr(integrity_repair, "_SWEEP_COMMIT_EVERY", 1)
    real_lock = integrity_repair.memory_id_lock
    seen = {"n": 0}

    def _failing_lock(pid):
        seen["n"] += 1
        if seen["n"] >= 2:
            raise RuntimeError("injected mid-sweep failure")
        return real_lock(pid)

    monkeypatch.setattr(integrity_repair, "memory_id_lock", _failing_lock)

    with pytest.raises(RuntimeError):
        await _run(path, client, monkeypatch, tmp_path)

    assert calls, "a partial sweep left committed deletions with a clean cache"


# ── the delete record is the only licence to delete a ghost point ───────────


async def test_ghost_without_delete_record_is_kept_and_listed(tmp_path, monkeypatch):
    """A metadata-less point with no delete on record may be a save whose
    metadata write was lost: it is kept, not exported, and listed."""
    path = await _db(tmp_path)
    client = _points({"episodic_memory": {"lost": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "lost" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    assert result.status == "ok"
    assert result.details["lost_save_candidates"] == 1
    assert result.details["lost_save_sample"] == ["lost"]
    assert not list((tmp_path / "export").glob("*.jsonl"))


async def test_confirmed_leftover_is_exported_with_its_action_and_deleted(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "left", status="completed")
    client = _points({"episodic_memory": {"left": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.ghosts_deleted == 1
    assert "left" not in client.points["episodic_memory"]
    assert result.details["lost_save_candidates"] == 0
    exports = list((tmp_path / "export").glob("*.jsonl"))
    lines = [json.loads(ln) for ln in exports[0].read_text().splitlines()]
    assert [(e["point_id"], e["action"]) for e in lines] == [("left", "confirmed_delete_leftover")]


async def test_ghost_with_open_tombstone_is_skipped(tmp_path, monkeypatch):
    """A delete in flight (a 'processing' row the drain does not pick up) is
    neither deleted here nor listed as a lost save."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "busy", status="processing")
    client = _points({"episodic_memory": {"busy": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "busy" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    assert result.details["lost_save_candidates"] == 0
    assert result.details["open_record_ghosts"] == 1


async def test_unreadable_delete_record_deletes_nothing(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "left", status="completed")
    client = _points({"episodic_memory": {"left": {"created_at": _OLD}}})

    async def _boom(*a, **k):
        raise RuntimeError("queue unreadable")

    monkeypatch.setattr(
        integrity_repair.delete_tombstones, "completed_tombstone_ids", _boom, raising=False
    )
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "left" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    assert result.status == "partial"
    assert result.details.get("tombstone_lookup_failed") is True
    assert result.details["lost_save_candidates"] is None  # unknown, not none
    assert result.details["open_record_ghosts"] is None


async def test_metadata_written_after_enumeration_keeps_the_point(tmp_path, monkeypatch):
    """The under-lock re-check: a leftover whose metadata row exists by the
    time the delete runs is no longer a ghost and is not deleted."""
    path = await _db(tmp_path)
    await _seed(path, "late", created_at=_OLD)
    await _seed_tombstone(path, "late", status="completed")
    stale_path = str(tmp_path / "stale.db")
    await build_db(stale_path)  # enumeration sees no metadata for "late"
    real_open = integrity_repair.open_ro_connection

    async def stale_open(p=None):
        return await real_open(stale_path)

    monkeypatch.setattr(integrity_repair, "open_ro_connection", stale_open)
    client = _points({"episodic_memory": {"late": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "late" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    # the export is written after the re-check: a kept point is not exported
    assert not list((tmp_path / "export").glob("*.jsonl"))


async def test_listed_candidates_do_not_take_the_repair_budget(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed(path, "mir", created_at=_OLD)
    client = _points(
        {"episodic_memory": {f"lost{i}": {"created_at": _OLD} for i in range(600)}}
    )
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.mirrors_requeued == 1
    assert result.ghosts_deleted == 0
    assert len(client.points["episodic_memory"]) == 600
    assert result.details["lost_save_candidates"] == 600
    assert len(result.details["lost_save_sample"]) == integrity_repair._SAMPLE_CAP
    assert not result.capped


# ── the completed record must name THIS id, and only a completed one counts ──


async def test_a_completed_record_licenses_only_its_own_id(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "rec_a", status="completed")
    client = _points(
        {"episodic_memory": {"rec_a": {"created_at": _OLD}, "unrec_b": {"created_at": _OLD}}}
    )
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "rec_a" not in client.points["episodic_memory"]
    assert "unrec_b" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 1
    assert result.details["lost_save_candidates"] == 1
    assert result.details["lost_save_sample"] == ["unrec_b"]


async def test_a_discarded_record_is_not_a_completed_delete(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "disc", status="discarded")
    client = _points({"episodic_memory": {"disc": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "disc" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    assert result.details["lost_save_candidates"] == 1



async def test_a_failed_recheck_keeps_the_point(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "left", status="completed")
    client = _points({"episodic_memory": {"left": {"created_at": _OLD}}})

    async def _boom(*a, **k):
        raise RuntimeError("queue unreadable")

    monkeypatch.setattr(integrity_repair.delete_tombstones, "has_completed_tombstone", _boom)
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "left" in client.points["episodic_memory"]
    assert result.status == "partial"
    assert result.details.get("tombstone_lookup_failed") is True


async def test_classification_reads_each_record_set_once(tmp_path, monkeypatch):
    """50 ghosts cost one read of each record set, not two queries per ghost."""
    path = await _db(tmp_path)
    client = _points({"episodic_memory": {f"g{i}": {"created_at": _OLD} for i in range(50)}})
    dt = integrity_repair.delete_tombstones
    calls = {"set": 0, "per_id": 0}
    real_set = getattr(dt, "completed_tombstone_ids", None)
    real_one = dt.has_completed_tombstone

    async def counted_set(db):
        calls["set"] += 1
        return await real_set(db)

    async def counted_one(db, *, memory_id):
        calls["per_id"] += 1
        return await real_one(db, memory_id=memory_id)

    monkeypatch.setattr(dt, "completed_tombstone_ids", counted_set, raising=False)
    monkeypatch.setattr(dt, "has_completed_tombstone", counted_one)
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.details["lost_save_candidates"] == 50
    assert calls == {"set": 1, "per_id": 0}


async def test_a_leftover_with_full_text_is_kept(tmp_path, monkeypatch):
    """A completed record licenses a point only while nothing of the memory
    remains: a full-text row means it may have been saved again."""
    path = await _db(tmp_path)
    await _seed_tombstone(path, "txt", status="completed")
    async with aiosqlite.connect(path) as conn:
        await conn.execute(
            "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
            "VALUES ('txt', 'body', 'test', '', 'episodic_memory')"
        )
        await conn.commit()
    client = _points({"episodic_memory": {"txt": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "txt" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    assert result.details["leftover_kept_fts_present"] == 1
    assert result.details["leftover_kept_sample"] == ["txt"]


async def test_a_memory_saved_again_is_not_listed_as_a_kept_leftover(tmp_path, monkeypatch):
    """Metadata and full text both back by the time of the re-check is an
    ordinary memory, not a leftover kept for review."""
    path = await _db(tmp_path)
    await _seed(path, "back", created_at=_OLD)
    await _seed_tombstone(path, "back", status="completed")
    async with aiosqlite.connect(path) as conn:
        await conn.execute(
            "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
            "VALUES ('back', 'body', 'test', '', 'episodic_memory')"
        )
        await conn.commit()
    stale_path = str(tmp_path / "stale.db")
    await build_db(stale_path)  # enumeration sees no metadata for "back"
    real_open = integrity_repair.open_ro_connection

    async def stale_open(p=None):
        return await real_open(stale_path)

    monkeypatch.setattr(integrity_repair, "open_ro_connection", stale_open)
    client = _points({"episodic_memory": {"back": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "back" in client.points["episodic_memory"]
    assert result.details["leftover_kept_fts_present"] == 0
    assert result.details["leftover_kept_sample"] == []


async def _fts_rows(path, ids):
    async with aiosqlite.connect(path) as conn:
        for mid in ids:
            await conn.execute(
                "INSERT INTO memory_fts (memory_id, content, source_type, tags, collection) "
                "VALUES (?, 'body', 'test', '', 'episodic_memory')",
                (mid,),
            )
        await conn.commit()


async def test_kept_leftovers_do_not_take_the_repair_budget(tmp_path, monkeypatch):
    """A licensed leftover kept for its full text is sorted out before the cap,
    so it never takes the slot a mirror needs."""
    path = await _db(tmp_path)
    await _seed(path, "mir", created_at=_OLD)
    await _seed_tombstone(path, "txt", status="completed")
    await _fts_rows(path, ["txt"])
    client = _points({"episodic_memory": {"txt": {"created_at": _OLD}}})
    result = await _run(path, client, monkeypatch, tmp_path, max_repairs_per_run=1)
    assert result.mirrors_requeued == 1
    assert "txt" in client.points["episodic_memory"]
    assert result.details["leftover_kept_sample"] == ["txt"]
    assert not result.capped


async def test_kept_leftover_sample_is_capped(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    ids = [f"txt{i}" for i in range(30)]
    for mid in ids:
        await _seed_tombstone(path, mid, status="completed")
    await _fts_rows(path, ids)
    client = _points({"episodic_memory": {mid: {"created_at": _OLD} for mid in ids}})
    result = await _run(path, client, monkeypatch, tmp_path)
    assert result.details["leftover_kept_fts_present"] == 30
    assert len(result.details["leftover_kept_sample"]) == integrity_repair._SAMPLE_CAP
    assert len(client.points["episodic_memory"]) == 30


async def test_a_failed_full_text_lookup_deletes_nothing(tmp_path, monkeypatch):
    path = await _db(tmp_path)
    await _seed_tombstone(path, "left", status="completed")
    client = _points({"episodic_memory": {"left": {"created_at": _OLD}}})

    async def broken(db, ids):
        raise RuntimeError("fts unavailable")

    monkeypatch.setattr(integrity_repair, "_ids_with_full_text", broken)
    result = await _run(path, client, monkeypatch, tmp_path)
    assert "left" in client.points["episodic_memory"]
    assert result.ghosts_deleted == 0
    assert result.status == "partial"
    # the delete records were read fine: only the full-text count is unknown
    assert result.details["full_text_lookup_failed"] is True
    assert result.details["leftover_kept_fts_present"] is None
    assert result.details["lost_save_candidates"] == 0
