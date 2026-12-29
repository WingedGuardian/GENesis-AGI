"""d20261229000718 — record that the memory_metadata backfill is no longer needed.

The boot schema pass backfills ``memory_metadata`` for memories that predate
that table (``_migrate_backfill_memory_metadata``). Its "is it needed?" check
alone is a full ``COUNT(*)`` of ``memory_fts``: 4 s on a warm cache, 134 s on a
saturated disk, on every start. The backfill must still run at boot, before the
legacy data migrations: d0008 deletes Qdrant points that have no metadata row,
which on an install that still needs the backfill are memories, not ghosts.

So the boot pass keeps running it until THIS migration has completed, and skips
it afterwards. This migration writes nothing: ``verify()`` is the backfill's own
trigger inverted, so it completes once metadata no longer has fewer rows than
``memory_fts``, or when no FTS row lacks metadata (on almost every install,
the first time it runs). Should a backfill still be needed, ``verify()`` stays False, the runner records a failure
and retries on the next boot, and that boot runs the backfill again.

``migrate()``/``verify()`` are SYNC on their own read-only connection
(framework contract).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from genesis.env import genesis_db_path

requires_operator = False


def _needed() -> bool:
    """The boot backfill's trigger: memory_metadata has fewer rows than memory_fts."""
    # mode=ro is WAL-aware, so it sees rows the server committed a moment ago.
    # as_uri() percent-encodes '#', '?' and '%', which a raw path would not.
    uri = Path(genesis_db_path()).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'memory_fts'").fetchone() is None:
            return False
        (meta,) = db.execute("SELECT COUNT(*) FROM memory_metadata").fetchone()
        (fts,) = db.execute("SELECT COUNT(*) FROM memory_fts").fetchone()
        if meta >= fts:
            return False
        # Counts short: settle only if the backfill would still insert something
        # (duplicate FTS ids, or a store between its FTS and metadata writes,
        # leave the counts short with nothing to insert).
        missing = db.execute(
            "SELECT 1 FROM memory_fts f LEFT JOIN memory_metadata m "
            "ON f.memory_id = m.memory_id WHERE m.memory_id IS NULL LIMIT 1"
        ).fetchone()
        return missing is not None
    finally:
        db.close()


def migrate() -> dict:
    """Write nothing: the backfill itself runs in the boot schema pass."""
    return {}


def verify() -> bool:
    """Complete once the boot backfill no longer has anything to do."""
    return not _needed()
