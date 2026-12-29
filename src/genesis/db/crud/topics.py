"""CRUD for the topic store: topics, their names, member entities and card lines.

Retiring is by ``retired_at`` alone, never a delete: :func:`retire_topic`,
:func:`retire_name`, :func:`restore_topic` and :func:`set_config_name_generic_by`
serve the configuration reconciler
(``memory/topic_config``), which retires only what configuration wrote and
restores a configuration topic whose entry comes back. Rank-checked replacing
arrives with topic spec PR 4. Each write is insert-or-get where the store has a key for it (a
configuration topic by its live ``config_ref``, a sense by its live (name,
topic), a member by its live entity) and returns a :class:`Written` naming the
row and whether this call created it. An existing row is returned as it is,
never changed, and it may differ from what was asked (an ``inferred`` sense
where a ``config`` one was requested, a ``pending`` member where ``member`` was):
a caller that cares checks ``created`` and reads the row. A card line has no key
and is always inserted.

Version: every public write call that writes a row bumps ``topic_meta.version``
exactly once, in the same transaction (the names snapshot regenerates when it
moves, spec D-7). A call that only finds the existing row writes nothing and
bumps nothing, so an idempotent writer re-run (the configuration reconciler on
every start) leaves the version still. The bump is an upsert, so a database built
only by ``create_all_tables`` (no migration row) works.

Batching: every write takes ``_commit`` (default True). With True, the call
commits on every path it returns or raises through (found, inserted, refused),
so whatever the connection had pending is committed too. A caller composing many
writes passes False and commits once; nothing here commits for it.

Transactions: the inserts make no read-then-write rank decision, and each
retire carries its class guard in its own UPDATE (``retire_name(source_class=)``,
``retire_topic(config_ref=)``), so a stale read cannot retire a row that has
since changed hands. A writer that decides from what it read (the configuration
reconciler; later, replacing or retiring a name or line only when the stored
source class ranks no higher, spec D-3) runs on a connection it OWNS, under
``BEGIN IMMEDIATE``, never on the server's shared ``SerializedConnection``,
which locks per statement and not per transaction, so another coroutine's commit
could land inside it. ``crud/learned_rules.py`` (:func:`transaction`) states the
reasons and is the pattern to copy. ``add_member`` reads before it inserts, but
a race there only ends in the unique index refusing the second insert, never in
two live rows.

Vocabularies that may grow are enforced here, not by CHECK (SQLite cannot ALTER
a CHECK); ``SOURCE_CLASSES`` is closed and the schema checks it too.

Schema authority: migration 20261213172626_topic_store.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import NamedTuple

import aiosqlite

from genesis.memory.topic_names import normalize

TOPIC_KINDS = frozenset({"named", "owner_term", "concept"})
LINE_KINDS = frozenset({"what", "fact"})
MEMBER_STATUSES = frozenset({"member", "pending"})
# Spec D-3's classes, ranked owner > owner_directed > config > inferred.
SOURCE_CLASSES = frozenset({"owner", "owner_directed", "config", "inferred"})


class Written(NamedTuple):
    """An insert-or-get result: the row's id, and whether this call created it."""

    id: str | int
    created: bool


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _found(row: tuple | None, what: str, key: object) -> str | int:
    """The id of the live row an ignored insert collided with.

    ``ON CONFLICT DO NOTHING`` absorbed the insert, so the colliding live row
    exists; ``None`` means the conflict was on something else (a duplicate
    primary key), which the caller must see rather than read as found.
    """
    if row is None:
        raise RuntimeError(f"insert of {what} {key!r} was ignored but no live row holds it")
    return row[0]


async def _end_noop(db: aiosqlite.Connection, commit: bool) -> None:
    """End the transaction a write opened without writing, when this call owns the commit.

    The driver's legacy transaction handling (which no Genesis connection turns
    off) issues ``BEGIN`` before any INSERT or UPDATE, so an ignored ``ON CONFLICT DO
    NOTHING`` insert, one refused by a constraint, or an UPDATE matching no row still leaves a write
    transaction open; a path that only returned or raised would keep the
    database's write lock until some later, unrelated commit. Commit, not
    rollback: this call wrote nothing, and on a shared connection a rollback
    would discard other writers' pending work.
    """
    if commit:
        await db.commit()


async def _insert(db: aiosqlite.Connection, commit: bool, sql: str, params: tuple):
    """Run one INSERT; on a constraint refusal, end the transaction it opened, then re-raise."""
    try:
        return await db.execute(sql, params)
    except sqlite3.IntegrityError:
        await _end_noop(db, commit)
        raise


def _check(value: str, allowed: frozenset[str], what: str) -> None:
    if value not in allowed:
        raise ValueError(f"unknown {what} {value!r}; expected one of {sorted(allowed)}")


async def bump_version(db: aiosqlite.Connection, *, _commit: bool = True) -> int:
    """Bump the topics version by one and return the new value."""
    await db.execute(
        "INSERT INTO topic_meta (id, version) VALUES (1, 1) "
        "ON CONFLICT(id) DO UPDATE SET version = version + 1"
    )
    row = await (await db.execute("SELECT version FROM topic_meta WHERE id = 1")).fetchone()
    if _commit:
        await db.commit()
    return row[0]


async def add_topic(
    db: aiosqlite.Connection,
    *,
    display_name: str,
    kind: str,
    config_ref: str | None = None,
    _commit: bool = True,
) -> Written:
    """Insert a topic (id: 32 hex), or get the live topic with this ``config_ref``."""
    _check(kind, TOPIC_KINDS, "topic kind")
    if not display_name.strip():
        raise ValueError("a topic needs a display name")
    topic_id = uuid.uuid4().hex
    cursor = await _insert(
        db,
        _commit,
        "INSERT INTO topics (id, display_name, kind, config_ref, created_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        (topic_id, display_name, kind, config_ref, _now()),
    )
    if cursor.rowcount == 0:  # a live topic already holds this config_ref
        row = await (
            await db.execute(
                "SELECT id FROM topics WHERE config_ref = ? AND retired_at IS NULL", (config_ref,)
            )
        ).fetchone()
        await _end_noop(db, _commit)
        return Written(_found(row, "topic", config_ref), False)
    await bump_version(db, _commit=_commit)
    return Written(topic_id, True)


async def add_name(
    db: aiosqlite.Connection,
    *,
    topic_id: str,
    name: str,
    source_class: str,
    generic: bool = False,
    generic_set_by: str | None = None,
    _commit: bool = True,
) -> Written:
    """Record ``name`` (normalised) as a sense of ``topic_id``, or get the live sense."""
    _check(source_class, SOURCE_CLASSES, "source class")
    if generic_set_by is not None:
        _check(generic_set_by, SOURCE_CLASSES, "generic_set_by")
    norm = normalize(name)
    if not norm:
        raise ValueError(f"name {name!r} is empty once normalised")
    cursor = await _insert(
        db,
        _commit,
        "INSERT INTO topic_names (name, topic_id, source_class, generic, generic_set_by, "
        "created_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        (norm, topic_id, source_class, int(generic), generic_set_by, _now()),
    )
    if cursor.rowcount == 0:  # this sense is already live
        row = await (
            await db.execute(
                "SELECT id FROM topic_names WHERE name = ? AND topic_id = ? AND retired_at IS NULL",
                (norm, topic_id),
            )
        ).fetchone()
        await _end_noop(db, _commit)
        return Written(_found(row, "sense", norm), False)
    await bump_version(db, _commit=_commit)
    return Written(cursor.lastrowid, True)


async def add_member(
    db: aiosqlite.Connection,
    *,
    topic_id: str,
    entity_id: str,
    status: str,
    verdict_id: str | None = None,
    _commit: bool = True,
) -> Written:
    """Make ``entity_id`` a member of ``topic_id``, or get its live membership there.

    An entity is live in at most one topic: if it is live in another, the insert
    raises ``sqlite3.IntegrityError`` (moving it is a retire, PR 4).
    """
    _check(status, MEMBER_STATUSES, "member status")
    row = await (
        await db.execute(
            "SELECT id, topic_id FROM topic_members WHERE entity_id = ? AND retired_at IS NULL",
            (entity_id,),
        )
    ).fetchone()
    if row is not None and row[1] == topic_id:
        return Written(row[0], False)
    cursor = await _insert(
        db,
        _commit,
        "INSERT INTO topic_members (topic_id, entity_id, status, verdict_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (topic_id, entity_id, status, verdict_id, _now()),
    )
    await bump_version(db, _commit=_commit)
    return Written(cursor.lastrowid, True)


async def add_line(
    db: aiosqlite.Connection,
    *,
    topic_id: str,
    kind: str,
    text: str,
    source_class: str,
    cited_memory_ids: Iterable[str] = (),
    quote: str | None = None,
    verdict_id: str | None = None,
    _commit: bool = True,
) -> int:
    """Add a card line to ``topic_id`` and return its row id (a line has no key: always inserted)."""
    _check(kind, LINE_KINDS, "line kind")
    _check(source_class, SOURCE_CLASSES, "source class")
    if not text.strip():
        raise ValueError("a topic line needs text")
    cursor = await _insert(
        db,
        _commit,
        "INSERT INTO topic_lines (topic_id, kind, text, source_class, cited_memory_ids, quote, "
        "verdict_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            topic_id,
            kind,
            text,
            source_class,
            json.dumps(list(cited_memory_ids)),
            quote,
            verdict_id,
            _now(),
        ),
    )
    await bump_version(db, _commit=_commit)
    return cursor.lastrowid


async def restore_topic(
    db: aiosqlite.Connection, *, config_ref: str, _commit: bool = True
) -> str | None:
    """Bring back the newest retired topic holding ``config_ref``; return its id.

    A configuration entry removed and then added again keeps its topic, so its
    handle and any rows of a higher class on it survive the gap. Only the topic
    row is revived: the caller re-adds its names and members. Nothing happens,
    and ``None`` is returned, while a live topic holds the ref, when none ever
    did, or when the retired one was folded into another (``merged_into``).
    """
    cursor = await db.execute(
        "UPDATE topics SET retired_at = NULL WHERE id = ("
        " SELECT id FROM topics WHERE config_ref = ? AND retired_at IS NOT NULL"
        " AND merged_into IS NULL ORDER BY retired_at DESC, rowid DESC LIMIT 1)"
        " AND NOT EXISTS ("
        " SELECT 1 FROM topics WHERE config_ref = ? AND retired_at IS NULL)"
        " RETURNING id",
        (config_ref, config_ref),
    )
    row = await cursor.fetchone()
    if row is None:
        await _end_noop(db, _commit)
        return None
    await bump_version(db, _commit=_commit)
    return row[0]


async def retire_topic(
    db: aiosqlite.Connection,
    topic_id: str,
    *,
    config_ref: str | None = None,
    _commit: bool = True,
) -> bool:
    """Retire a live topic with its live ``config`` names and its live members.

    With ``config_ref``, only a topic that still holds that ref is retired: the
    check is in the statement, so a caller's earlier read cannot go stale under
    it. Members are released so a restored topic, or another one, can take the
    entity. Names and lines of a higher source class are left as they are (a
    job never retires them, spec D-3); readers skip a retired topic. Returns
    whether the topic was retired.
    """
    now = _now()
    cursor = await db.execute(
        "UPDATE topics SET retired_at = ? WHERE id = ? AND retired_at IS NULL"
        " AND (? IS NULL OR config_ref = ?)",
        (now, topic_id, config_ref, config_ref),
    )
    if cursor.rowcount == 0:
        await _end_noop(db, _commit)
        return False
    await db.execute(
        "UPDATE topic_names SET retired_at = ? "
        "WHERE topic_id = ? AND source_class = 'config' AND retired_at IS NULL",
        (now, topic_id),
    )
    await db.execute(
        "UPDATE topic_members SET retired_at = ? WHERE topic_id = ? AND retired_at IS NULL",
        (now, topic_id),
    )
    await bump_version(db, _commit=_commit)
    return True


async def set_config_name_generic_by(
    db: aiosqlite.Connection,
    name_id: int,
    generic_set_by: str | None,
    *,
    _commit: bool = True,
) -> bool:
    """Set a live ``config`` name's ``generic_set_by``; returns whether the row changed.

    The configuration reconciler's only name attribute that follows configuration:
    a name listed under ``names:`` is protected (``'config'``, and its generic flag
    cleared, AM-6); one no longer listed returns to ``None``. Configuration never
    overrides a flag a higher-ranked source set (``owner``, ``owner_directed``),
    and unlisting releases only a protection configuration itself set. The class
    and rank guards are in the statement.
    """
    if generic_set_by is not None:
        _check(generic_set_by, SOURCE_CLASSES, "generic_set_by")
    cursor = await db.execute(
        "UPDATE topic_names SET generic_set_by = ?,"
        " generic = CASE WHEN ? = 'config' THEN 0 ELSE generic END"
        " WHERE id = ? AND retired_at IS NULL AND source_class = 'config'"
        # Rank (spec D-3): listing takes over an unset or job-set flag, never an
        # owner one; unlisting releases only the protection configuration applied.
        " AND CASE WHEN ? = 'config'"
        " THEN (generic_set_by IS NULL OR generic_set_by IN ('config', 'inferred'))"
        " AND (generic_set_by IS NOT 'config' OR generic != 0)"
        " ELSE generic_set_by = 'config' END",
        (generic_set_by, generic_set_by, name_id, generic_set_by),
    )
    if cursor.rowcount == 0:
        await _end_noop(db, _commit)
        return False
    await bump_version(db, _commit=_commit)
    return True


async def retire_name(
    db: aiosqlite.Connection,
    name_id: int,
    *,
    source_class: str | None = None,
    _commit: bool = True,
) -> bool:
    """Retire one live sense row; returns whether it was retired.

    With ``source_class``, only a row still of that class is retired (the check
    is in the statement, as for :func:`retire_topic`).
    """
    if source_class is not None:
        _check(source_class, SOURCE_CLASSES, "source class")
    cursor = await db.execute(
        "UPDATE topic_names SET retired_at = ? WHERE id = ? AND retired_at IS NULL"
        " AND (? IS NULL OR source_class = ?)",
        (_now(), name_id, source_class, source_class),
    )
    if cursor.rowcount == 0:
        await _end_noop(db, _commit)
        return False
    await bump_version(db, _commit=_commit)
    return True
