"""Topic store: what a name means, as one or more topics (topic-lookup spec D-1, PR 1a).

Six tables:

- ``topics``: one row per thing a name can mean (``kind`` named / owner_term /
  concept). ``config_ref`` names the install-configuration entry a topic comes
  from (``peer:<name>``, ``model:<name>``, ``agent:<peer_id>``); ``merged_into``
  points a folded topic at its survivor (spec AM-4).
- ``topic_names``: one row per sense, (normalised name, topic). One name may
  carry several topics. ``generic_set_by`` records who set the generic flag, so
  a job never overwrites an owner or configuration setting.
- ``topic_members``: entity -> topic, a grouping only (no entity row changes).
  An entity is a live member of at most one topic.
- ``topic_lines``: a card's ``what`` and ``fact`` lines with their source class,
  cited memory ids (JSON list) and, for an owner line, the checked quote.
- ``topic_rejections``: a sense rejected in a session (spec D-5).
- ``topic_meta``: one row (``id`` = 1) holding the version every topic write
  bumps; the names snapshot is regenerated when it moves (spec D-7). The row is
  created here; the crud bump is an upsert, so a database built only by
  ``create_all_tables`` works too.

New-Store Gate: ``entities`` is the nearest store, and it cannot hold senses: it
is UNIQUE on (``norm_name``, ``entity_type``) and its names are alias-normalised
(``entity_registry.norm`` merges the spellings a topic name must keep), with no
source class, so one name meaning two things, or an owner's definition ranking
above an inferred one, has nowhere to live there. Members name entities by id
and change no entity row. Links between topics and facts from install
configuration are read at card time and never copied in. Retention: life of the
install (rows retire by ``retired_at``, never delete; the count is bounded by
the entity and configuration counts). Backed up with genesis.db.

``source_class`` (owner, owner_directed, config, inferred; spec D-3) is closed and
carries a CHECK, as does ``topic_meta.id = 1``. The vocabularies that may grow
(``topics.kind``, ``topic_lines.kind``, ``topic_members.status``) are enforced in
``crud.topics`` instead, since SQLite cannot ALTER a CHECK (the ``learned_rules``
precedent). Uniqueness holds on live rows only (partial indexes ``WHERE
retired_at IS NULL``), so a retired row never blocks re-adding it: one live row
per (name, topic), per member entity, and per ``config_ref`` (the key the
configuration reconciler gets a topic by).

Additive and idempotent; DDL byte-identical to the ``db/schema/_tables.py``
mirror (schema_both_build_paths). The runner owns the transaction: no commit here.
"""

from __future__ import annotations

import aiosqlite

TABLES = {
    "topics": """
    CREATE TABLE IF NOT EXISTS topics (
        id              TEXT PRIMARY KEY,
        display_name    TEXT NOT NULL,
        kind            TEXT NOT NULL,
        config_ref      TEXT,
        merged_into     TEXT,
        created_at      TEXT NOT NULL,
        retired_at      TEXT
    )
    """,
    "topic_names": """
    CREATE TABLE IF NOT EXISTS topic_names (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        name            TEXT NOT NULL,
        topic_id        TEXT NOT NULL REFERENCES topics(id),
        source_class    TEXT NOT NULL
                          CHECK (source_class IN ('owner','owner_directed','config','inferred')),
        generic         INTEGER NOT NULL DEFAULT 0,
        generic_set_by  TEXT,
        use_count       INTEGER NOT NULL DEFAULT 0,
        last_used_at    TEXT,
        created_at      TEXT NOT NULL,
        retired_at      TEXT
    )
    """,
    "topic_members": """
    CREATE TABLE IF NOT EXISTS topic_members (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        topic_id        TEXT NOT NULL REFERENCES topics(id),
        entity_id       TEXT NOT NULL,
        status          TEXT NOT NULL,
        verdict_id      TEXT,
        created_at      TEXT NOT NULL,
        retired_at      TEXT
    )
    """,
    "topic_lines": """
    CREATE TABLE IF NOT EXISTS topic_lines (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        topic_id          TEXT NOT NULL REFERENCES topics(id),
        kind              TEXT NOT NULL,
        text              TEXT NOT NULL,
        source_class      TEXT NOT NULL
                            CHECK (source_class IN ('owner','owner_directed','config','inferred')),
        cited_memory_ids  TEXT NOT NULL DEFAULT '[]',
        quote             TEXT,
        verdict_id        TEXT,
        created_at        TEXT NOT NULL,
        retired_at        TEXT
    )
    """,
    "topic_rejections": """
    CREATE TABLE IF NOT EXISTS topic_rejections (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id      TEXT NOT NULL,
        name            TEXT NOT NULL,
        topic_id        TEXT NOT NULL,
        source_class    TEXT NOT NULL
                          CHECK (source_class IN ('owner','owner_directed','config','inferred')),
        created_at      TEXT NOT NULL
    )
    """,
    "topic_meta": """
    CREATE TABLE IF NOT EXISTS topic_meta (
        id              INTEGER PRIMARY KEY CHECK (id = 1),
        version         INTEGER NOT NULL DEFAULT 0
    )
    """,
}

INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_topics_config_ref_live "
    "ON topics(config_ref) WHERE config_ref IS NOT NULL AND retired_at IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_topic_names_live "
    "ON topic_names(name, topic_id) WHERE retired_at IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_topic_names_name ON topic_names(name)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_topic_members_live "
    "ON topic_members(entity_id) WHERE retired_at IS NULL",
)


async def up(db: aiosqlite.Connection) -> None:
    for ddl in TABLES.values():
        await db.execute(ddl)
    for ddl in INDEXES:
        await db.execute(ddl)
    await db.execute("INSERT OR IGNORE INTO topic_meta (id, version) VALUES (1, 0)")


async def down(db: aiosqlite.Connection) -> None:
    """Destructive (dev/test affordance, not a production rollback path)."""
    for name in (
        "topic_meta",
        "topic_rejections",
        "topic_lines",
        "topic_members",
        "topic_names",
        "topics",
    ):
        await db.execute(f"DROP TABLE IF EXISTS {name}")
