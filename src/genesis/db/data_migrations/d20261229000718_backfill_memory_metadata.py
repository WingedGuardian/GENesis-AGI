"""d20261229000718 — backfill memory_metadata for memories that predate the table.

``store()`` writes ``memory_metadata`` together with ``memory_fts`` for every new
memory, but memories stored before the table existed have no metadata row, and
without one the dashboard's "recent" view is empty. This backfill used to run in
the boot schema pass on EVERY start; its "is it needed?" check alone (a full
``COUNT(*)`` of ``memory_fts``) took 4 s on a warm cache and 134 s on a saturated
disk. It needs to run once per install, so it lives here now.

The logic is unchanged from the boot-time version, including its trigger: it
runs only when ``memory_metadata`` has FEWER rows than ``memory_fts`` (an install
whose metadata table is new). A single FTS row without metadata on an install
whose metadata outnumbers FTS is not this migration's case: the maintenance
cleanup's FTS/metadata tripwire reports it.

Sources for each missing row, in priority order: the Qdrant point payload
(created_at, confidence, collection), then ``pending_embeddings`` (created_at),
then an epoch timestamp. Qdrant being unreachable falls back to the others.
Idempotent: ``INSERT OR IGNORE`` on the ``memory_id`` primary key.

``migrate()``/``verify()`` are SYNC on their own connections (framework
contract); the Qdrant reads happen before the write connection opens, and the
inserts commit in batches.
"""

from __future__ import annotations

import logging
import sqlite3

from genesis.db.connection import connect_sqlite_rw
from genesis.db.data_migrations._util import commit_in_batches
from genesis.env import genesis_db_path
from genesis.qdrant.collections import get_client, scroll_points

logger = logging.getLogger(__name__)

requires_operator = False

_EPOCH = "1970-01-01T00:00:00+00:00"
_COLLECTIONS = ("episodic_memory", "knowledge_base")


def _read_only() -> sqlite3.Connection:
    # mode=ro is WAL-aware, so it sees rows the server committed a moment ago.
    return sqlite3.connect(f"file:{genesis_db_path()}?mode=ro", uri=True)


def _needed(db: sqlite3.Connection) -> bool:
    """True when memory_metadata has fewer rows than memory_fts (the boot check)."""
    has_fts = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'memory_fts'").fetchone()
    if has_fts is None:
        return False
    (meta,) = db.execute("SELECT COUNT(*) FROM memory_metadata").fetchone()
    (fts,) = db.execute("SELECT COUNT(*) FROM memory_fts").fetchone()
    return meta < fts


def _qdrant_payloads() -> dict[str, dict]:
    """Every point's created_at, confidence and collection; {} when Qdrant is down."""
    data: dict[str, dict] = {}
    try:
        client = get_client()
        for coll in _COLLECTIONS:
            offset = None
            while True:
                points, offset = scroll_points(client, collection=coll, limit=500, offset=offset)
                for p in points:
                    data[p["id"]] = {
                        "created_at": p["payload"].get("created_at", _EPOCH),
                        "confidence": p["payload"].get("confidence"),
                        "collection": coll,
                    }
                if offset is None:
                    break
    except Exception:
        logger.warning(
            "memory_metadata backfill: Qdrant unavailable, using fallback timestamps",
            exc_info=True,
        )
    return data


def migrate() -> dict:
    """Insert a metadata row for each memory_fts row that has none."""
    db = _read_only()
    try:
        if not _needed(db):
            return {"inserted": 0}
        missing = db.execute(
            "SELECT f.memory_id, f.collection FROM memory_fts f "
            "LEFT JOIN memory_metadata m ON f.memory_id = m.memory_id "
            "WHERE m.memory_id IS NULL"
        ).fetchall()
        pending_ts = dict(
            db.execute("SELECT memory_id, created_at FROM pending_embeddings").fetchall()
        )
    finally:
        db.close()
    if not missing:
        return {"inserted": 0}

    qdrant = _qdrant_payloads()
    rows: list[tuple] = []
    counts = {"qdrant": 0, "pending": 0, "epoch": 0}
    for memory_id, fts_collection in missing:
        if memory_id in qdrant:
            d = qdrant[memory_id]
            rows.append((memory_id, d["created_at"], d["collection"], d["confidence"], "embedded"))
            counts["qdrant"] += 1
        elif memory_id in pending_ts:
            coll = fts_collection or "episodic_memory"
            rows.append((memory_id, pending_ts[memory_id], coll, None, "pending"))
            counts["pending"] += 1
        else:
            coll = fts_collection or "episodic_memory"
            rows.append((memory_id, _EPOCH, coll, None, "fts5_only"))
            counts["epoch"] += 1

    db = connect_sqlite_rw(genesis_db_path(), timeout=30.0)
    try:
        inserted = commit_in_batches(
            db,
            rows,
            lambda conn, row: conn.execute(
                "INSERT OR IGNORE INTO memory_metadata "
                "(memory_id, created_at, collection, confidence, embedding_status) "
                "VALUES (?, ?, ?, ?, ?)",
                row,
            ),
        )
    finally:
        db.close()
    logger.info(
        "Backfilled %d memory_metadata rows (%d from Qdrant, %d from pending, %d epoch fallback)",
        inserted,
        counts["qdrant"],
        counts["pending"],
        counts["epoch"],
    )
    return {"inserted": inserted, **counts}


def verify() -> bool:
    """Complete when memory_metadata no longer has fewer rows than memory_fts."""
    db = _read_only()
    try:
        return not _needed(db)
    finally:
        db.close()
