"""Re-key entities whose name key came from the old alias rule.

Entity name keys (``entities.norm_name``) are ``entity_registry.norm(name)``. The
old alias rule also rewrote aliases inside identifiers ("cc:quota" keyed as
"claude code:quota"); the prose-only rule keys new mentions differently, so without
this re-key a new mention of such a name would mint a second entity.

Only keys the OLD rule produced move: a non-mechanical entity whose stored key
equals ``legacy_normalize_content(name)`` and differs from today's ``norm(name)``.
That covers active entities and merged ones, whose rows keep the key a later
mention looks up before following the redirect. A compare-and-set update moves each
key unless any entity (any status: the UNIQUE (norm_name, entity_type) constraint
ignores status) already holds the new one; an active entity that collides goes to
the adjudication queue instead.

Unapplied ``proposed_merge`` rows snapshot the key of the entity each side resolves
to (following ``merged_into``), and the apply path treats a drifted key as stale, so a
side's snapshot moves only when that side resolves to the entity that moved.

The alias map is read strictly here: an unreadable alias file defers the migration
to the next boot instead of being taken for "no aliases". Mentions and links
reference ``entity_id``, so they stay valid. Idempotent; committed in small batches.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass

from genesis.db.connection import MIGRATION_BUSY_TIMEOUT_MS
from genesis.db.data_migrations._util import MigrationDependencyUnavailable
from genesis.env import genesis_db_path

logger = logging.getLogger(__name__)

requires_operator = False

_BATCH = 50

# Written out per side so no SQL text is built at run time; matched by proposal id.
_SNAPSHOT_UPDATE = {
    "a": "UPDATE entity_adjudications SET norm_a = ? WHERE id = ? AND norm_a = ?",
    "b": "UPDATE entity_adjudications SET norm_b = ? WHERE id = ? AND norm_b = ?",
}


@dataclass(frozen=True)
class _Move:
    entity_id: str
    entity_type: str
    status: str
    old: str
    new: str


def _aliases() -> dict[str, str]:
    """The alias map, read strictly: a missing file means the shipped seed; a file
    that exists but cannot be parsed raises, so the runner retries next boot."""
    import yaml

    from genesis.memory import entity_resolution as er

    try:
        text = er._ALIAS_PATH.read_text() if er._ALIAS_PATH.exists() else er._SEED_ALIASES
        data = yaml.safe_load(text) or {}
    except Exception as exc:
        raise MigrationDependencyUnavailable(f"entity alias file unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise MigrationDependencyUnavailable("entity alias file is not a mapping")
    aliases: dict[str, str] = {}
    for section in ("aliases", "discovered"):
        section_data = data.get(section)
        if isinstance(section_data, dict):
            aliases.update({str(k): str(v) for k, v in section_data.items()})
    return aliases


def _pending(con: sqlite3.Connection) -> list[_Move]:
    """Every active or merged non-mechanical entity whose stored key is the old
    rule's key for its name and differs from today's."""
    from genesis.memory.entity_registry import MECHANICAL_TYPES, norm
    from genesis.memory.entity_resolution import legacy_normalize_content

    aliases = _aliases()
    out = []
    for entity_id, name, old, etype, status in con.execute(
        "SELECT entity_id, name, norm_name, entity_type, status FROM entities "
        "WHERE status IN ('active', 'merged')"
    ):
        if etype in MECHANICAL_TYPES:
            continue
        legacy = legacy_normalize_content(name.strip(), aliases).strip().lower()
        new = norm(name, aliases)
        if new and old == legacy and new != old:
            out.append(_Move(entity_id, etype, status, old, new))
    return out


def _holder(con: sqlite3.Connection, move: _Move) -> str | None:
    row = con.execute(
        "SELECT entity_id FROM entities WHERE norm_name = ? AND entity_type = ? AND entity_id != ?",
        (move.new, move.entity_type, move.entity_id),
    ).fetchone()
    return row[0] if row else None


def _proposal_sides(con: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """Unapplied proposals' sides, keyed by the ACTIVE entity each side resolves
    to through ``merged_into``: {entity_id: [(proposal_id, side), ...]}."""
    status: dict[str, tuple[str, str | None]] = {
        eid: (st, into)
        for eid, st, into in con.execute("SELECT entity_id, status, merged_into FROM entities")
    }

    def resolve(eid: str | None) -> str | None:
        seen: set[str] = set()
        while eid and eid not in seen:
            seen.add(eid)
            st, into = status.get(eid, ("gone", None))
            if st == "active":
                return eid
            eid = into if st == "merged" else None
        return None

    sides: dict[str, list[tuple[str, str]]] = {}
    for pid, a, b in con.execute(
        "SELECT id, entity_a, entity_b FROM entity_adjudications "
        "WHERE verdict = 'proposed_merge' AND applied_at IS NULL"
    ):
        for side, eid in (("a", a), ("b", b)):
            target = resolve(eid)
            if target:
                sides.setdefault(target, []).append((pid, side))
    return sides


async def _amigrate(path: str) -> dict:
    from genesis.db.connection import connect_aiosqlite_rw
    from genesis.db.crud.entities import enqueue_adjudication

    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as ro:
        todo = _pending(ro)
        sides = _proposal_sides(ro) if todo else {}
    moved = queued = proposals = 0
    async with connect_aiosqlite_rw(path, existing_only=True) as db:
        await db.execute(f"PRAGMA busy_timeout = {MIGRATION_BUSY_TIMEOUT_MS}")
        for i in range(0, len(todo), _BATCH):
            for move in todo[i : i + _BATCH]:
                cur = await db.execute(
                    """UPDATE entities SET norm_name = ?
                       WHERE entity_id = ? AND norm_name = ?
                         AND NOT EXISTS (SELECT 1 FROM entities
                                         WHERE norm_name = ? AND entity_type = ? AND entity_id != ?)""",
                    (
                        move.new,
                        move.entity_id,
                        move.old,
                        move.new,
                        move.entity_type,
                        move.entity_id,
                    ),
                )
                if cur.rowcount == 1:
                    moved += 1
                    if move.status == "active":
                        for pid, side in sides.get(move.entity_id, ()):
                            c = await db.execute(_SNAPSHOT_UPDATE[side], (move.new, pid, move.old))
                            proposals += c.rowcount
                    continue
                if move.status != "active":
                    continue  # a redirect row that collides stays; verify() excuses it
                async with db.execute(
                    "SELECT entity_id FROM entities WHERE norm_name = ? AND entity_type = ? AND entity_id != ?",
                    (move.new, move.entity_type, move.entity_id),
                ) as c:
                    row = await c.fetchone()
                if row is not None:
                    queued += int(
                        await enqueue_adjudication(
                            db, entity_id=move.entity_id, similar_entity_id=row[0], _commit=False
                        )
                    )
            await db.commit()
    result = {
        "planned": len(todo),
        "moved": moved,
        "collisions_queued": queued,
        "proposals_updated": proposals,
    }
    logger.info("rekey_alias_entities: %s", result)
    return result


def migrate() -> dict:
    """Move each old-rule key (see module docstring). Runs on its own connection,
    from the runner's worker thread."""
    return asyncio.run(_amigrate(str(genesis_db_path())))


def verify() -> bool:
    """Done when every old-rule key still in place is held off by another entity
    owning its new key. Recomputed from state, never from logs."""
    with closing(sqlite3.connect(f"file:{genesis_db_path()}?mode=ro", uri=True)) as con:
        return all(_holder(con, move) is not None for move in _pending(con))
