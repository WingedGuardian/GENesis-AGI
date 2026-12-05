"""Learned rules: rules Genesis learns from the owner's corrections, their evidence, their history.

Three tables (spec 2026-12-05 learned-rules rev 2, PR1):

- ``learned_rules``: one row per rule, scoped ``global`` or ``dev``. ``version``
  is bumped on every change, so a consolidation pass that read a row can tell
  whether it changed since (the owner always wins; see ``crud.learned_rules``).
- ``learned_rule_evidence``: the owner words each rule rests on, one row per
  capture or restatement, unique on ``(source, session_id, locator, kind)`` so a
  re-read transcript line never counts twice. The repeat-correction measure is a
  count over this table.
- ``learned_rules_history``: one row per change to a rule (before and after as
  JSON, the cause, the consolidation run id), which is what an undo restores from.

New-Store Gate: ``behavioral_corrections`` (GROUNDWORK(bis), written by the
learning pipeline) is the nearest store, and it is not reused: it is a log of raw
user text with free-form context and a severity, with no scope, no rule text, no
status or version, and no session or line key, so it can neither be rendered as
rules nor dedup a re-read line. Adding all of that to it would give one table two
unrelated writers with different semantics. STEERING.local.md is owner-written
from here on, and Genesis memory has no versioned, scoped, renderable rows.
Consistency: evidence and history rows name their rule by id, and anything later
derived from the rules (a rendered file) is rebuilt from ``learned_rules`` rather
than kept as a second copy. Retention: all three
tables are kept for the life of the install (rule count is bounded by the
nightly consolidation, and evidence and history by the rule count). Backed up
with genesis.db.

``scope`` and ``status`` are closed sets and carry a CHECK; the vocabularies that
grow with later PRs (source, kind, op, cause, retired_by) are enforced in the
crud module instead, since SQLite cannot ALTER a CHECK (the ``board_events``
precedent).

Additive and idempotent; DDL byte-identical to the ``db/schema/_tables.py``
mirror (schema_both_build_paths). The runner owns the transaction: no commit here.
"""

from __future__ import annotations

import aiosqlite

TABLES = {
    "learned_rules": """
    CREATE TABLE IF NOT EXISTS learned_rules (
        id              TEXT PRIMARY KEY,
        scope           TEXT NOT NULL CHECK (scope IN ('global','dev')),
        rule            TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active','retired')),
        retired_reason  TEXT,
        retired_by      TEXT,
        version         INTEGER NOT NULL DEFAULT 1,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL
    )
    """,
    "learned_rule_evidence": """
    CREATE TABLE IF NOT EXISTS learned_rule_evidence (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id     TEXT NOT NULL REFERENCES learned_rules(id),
        source      TEXT NOT NULL,
        session_id  TEXT NOT NULL,
        locator     TEXT NOT NULL,
        words       TEXT NOT NULL,
        kind        TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        UNIQUE (source, session_id, locator, kind)
    )
    """,
    "learned_rules_history": """
    CREATE TABLE IF NOT EXISTS learned_rules_history (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id     TEXT NOT NULL,
        op          TEXT NOT NULL,
        before      TEXT,
        after       TEXT,
        cause       TEXT NOT NULL,
        run_id      TEXT,
        created_at  TEXT NOT NULL
    )
    """,
}

INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_learned_rules_scope ON learned_rules(scope, status)",
    "CREATE INDEX IF NOT EXISTS idx_learned_rule_evidence_rule "
    "ON learned_rule_evidence(rule_id, kind, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_learned_rules_history_rule "
    "ON learned_rules_history(rule_id, id)",
)


async def up(db: aiosqlite.Connection) -> None:
    for ddl in TABLES.values():
        await db.execute(ddl)
    for ddl in INDEXES:
        await db.execute(ddl)


async def down(db: aiosqlite.Connection) -> None:
    """Destructive (dev/test affordance, not a production rollback path)."""
    for name in ("learned_rules_history", "learned_rule_evidence", "learned_rules"):
        await db.execute(f"DROP TABLE IF EXISTS {name}")
