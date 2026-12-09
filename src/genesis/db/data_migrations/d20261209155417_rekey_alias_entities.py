"""Re-key entities whose name key came from the old alias rule.

Entity name keys (``entities.norm_name``) are ``entity_registry.norm(name)``. The
old alias rule also rewrote aliases inside identifiers ("cc-tmp" keyed as
"claude code-tmp"); the prose-only rule keys new mentions differently, so without
this re-key a new mention of such a name would mint a second entity.

For each active, non-mechanical entity whose stored key differs from ``norm(name)``
under today's rule, a compare-and-set update moves it to the new key, unless any
entity (any status: the UNIQUE (norm_name, entity_type) constraint ignores status)
already holds that key. That pair goes to the adjudication queue instead. Unapplied
``proposed_merge`` rows snapshot the keys they judged, and the apply path treats
key drift as stale (``entity_adjudication``), so their snapshots move with the key.

Mentions and links reference ``entity_id``, so they stay valid. Idempotent: a second
run finds nothing to move. Committed in small batches so server writes interleave.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing

from genesis.db.connection import MIGRATION_BUSY_TIMEOUT_MS
from genesis.env import genesis_db_path

logger = logging.getLogger(__name__)

requires_operator = False

_BATCH = 50

# One per side of a pair, matched by the KEY the proposal snapshotted, not by id:
# the apply path follows merge redirects before comparing, so a proposal naming a
# merged-away id of a re-keyed entity must move too. Written out so no SQL text is
# built at run time.
_PROPOSAL_SNAPSHOT_UPDATES = (
    """UPDATE entity_adjudications SET norm_a = ?
       WHERE norm_a = ? AND verdict = 'proposed_merge' AND applied_at IS NULL""",
    """UPDATE entity_adjudications SET norm_b = ?
       WHERE norm_b = ? AND verdict = 'proposed_merge' AND applied_at IS NULL""",
)


def _pending(con: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
    """(entity_id, entity_type, old_key, new_key) for every active non-mechanical
    entity whose stored key differs from today's ``norm(name)``."""
    from genesis.memory.entity_registry import MECHANICAL_TYPES, norm
    from genesis.memory.entity_resolution import load_aliases

    aliases = load_aliases()
    out = []
    for entity_id, name, old, etype in con.execute(
        "SELECT entity_id, name, norm_name, entity_type FROM entities WHERE status = 'active'"
    ):
        if etype in MECHANICAL_TYPES:
            continue
        new = norm(name, aliases)
        if new and new != old:
            out.append((entity_id, etype, old, new))
    return out


def _holder(con: sqlite3.Connection, entity_id: str, etype: str, key: str) -> str | None:
    row = con.execute(
        "SELECT entity_id FROM entities WHERE norm_name = ? AND entity_type = ? AND entity_id != ?",
        (key, etype, entity_id),
    ).fetchone()
    return row[0] if row else None


async def _amigrate(path: str) -> dict:
    from genesis.db.connection import connect_aiosqlite_rw
    from genesis.db.crud.entities import enqueue_adjudication

    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as ro:
        todo = _pending(ro)
    moved = queued = 0
    async with connect_aiosqlite_rw(path, existing_only=True) as db:
        await db.execute(f"PRAGMA busy_timeout = {MIGRATION_BUSY_TIMEOUT_MS}")
        for i in range(0, len(todo), _BATCH):
            for entity_id, etype, old, new in todo[i : i + _BATCH]:
                cur = await db.execute(
                    """UPDATE entities SET norm_name = ?
                       WHERE entity_id = ? AND norm_name = ?
                         AND NOT EXISTS (SELECT 1 FROM entities
                                         WHERE norm_name = ? AND entity_type = ? AND entity_id != ?)""",
                    (new, entity_id, old, new, etype, entity_id),
                )
                if cur.rowcount == 1:
                    moved += 1
                    for sql in _PROPOSAL_SNAPSHOT_UPDATES:
                        await db.execute(sql, (new, old))
                    continue
                async with db.execute(
                    "SELECT entity_id FROM entities WHERE norm_name = ? AND entity_type = ? AND entity_id != ?",
                    (new, etype, entity_id),
                ) as c:
                    row = await c.fetchone()
                if row is not None:
                    queued += int(
                        await enqueue_adjudication(
                            db, entity_id=entity_id, similar_entity_id=row[0], _commit=False
                        )
                    )
            await db.commit()
    result = {"planned": len(todo), "moved": moved, "collisions_queued": queued}
    logger.info("rekey_alias_entities: %s", result)
    return result


def migrate() -> dict:
    """Move each stale key (see module docstring). Runs on its own connection,
    from the runner's worker thread."""
    return asyncio.run(_amigrate(str(genesis_db_path())))


def verify() -> bool:
    """Done when every entity still keyed differently from ``norm(name)`` is held
    off by another entity owning its new key (a collision, queued for
    adjudication). Recomputed from state, never from logs."""
    with closing(sqlite3.connect(f"file:{genesis_db_path()}?mode=ro", uri=True)) as con:
        return all(
            _holder(con, entity_id, etype, new) is not None
            for entity_id, etype, _old, new in _pending(con)
        )
