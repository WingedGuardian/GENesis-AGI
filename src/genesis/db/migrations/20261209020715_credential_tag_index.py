"""Normalize existing FTS credential tag copies without rewriting source tags."""

from __future__ import annotations

from genesis.db.credential_index import CREDENTIAL_LOOKUP_INDEX, normalize_indexed_tags

_MIN_ROWID = -(2**63)
_MAX_ROWID = 2**63 - 1


async def up(db) -> None:
    # Versioned history can replay independently of initial schema creation.
    # The normal schema builder installs the index on those fresh installs.
    rows = await db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('knowledge_units', 'memory_fts', 'knowledge_fts')"
    )
    tables = {row[0] for row in rows}
    if "knowledge_units" in tables:
        await db.execute(CREDENTIAL_LOOKUP_INDEX)
    for table in ("memory_fts", "knowledge_fts"):
        if table not in tables:
            continue
        floor = _MIN_ROWID
        while True:
            rows = await db.execute_fetchall(
                f"SELECT rowid, tags FROM {table} WHERE rowid >= ? ORDER BY rowid LIMIT 1024",  # noqa: S608 - fixed table names
                (floor,),
            )
            if not rows:
                break
            updates = [
                (normalized, rowid)
                for rowid, raw in rows
                if (normalized := normalize_indexed_tags(raw)) != raw
            ]
            if updates:
                await db.executemany(
                    f"UPDATE {table} SET tags = ? WHERE rowid = ?",  # noqa: S608 - fixed table names
                    updates,
                )
            last = rows[-1][0]
            if last == _MAX_ROWID:
                break
            floor = last + 1
