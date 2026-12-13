"""CRUD for learned rules: the rules, the owner words they rest on, and their history.

Every change to a rule bumps its ``version`` and writes one
``learned_rules_history`` row (before and after as JSON). Two writers change
rules: the owner (dashboard undo) and the nightly consolidation. The owner
always wins: an owner retire or restore applies whatever the version, and a
consolidation change applies only when the row is still at the version the
pass read and its latest change was not the owner's, so a consolidation never
overwrites an owner decision. A rule the owner retired blocks the same text
(compared case-keeping, ``identity.loader._rule_key``) from being added again in
its scope.

Evidence is append-only and idempotent on ``(source, session_id, locator)``,
so a transcript line read twice is one row. Adding evidence does not change the
rule, so it bumps no version.

Transactions: writers use a connection they OWN (``genesis.db.connection.get_raw_db``),
never the server's shared ``SerializedConnection``. That one locks per statement,
not per transaction, so another coroutine's statements could run inside our
``BEGIN IMMEDIATE``, its ``commit()`` could make half of our change durable (a rule
without its history row), and our rollback could discard its writes; the board
store and the entity-adjudication apply refuse it for the same reason.
:func:`transaction` refuses it (TypeError) and refuses a connection already in a
transaction, then holds ``BEGIN IMMEDIATE`` ... one commit, so every read the
operation decides on is made under the write lock. The ``apply_*`` functions run
only inside :func:`transaction`: a caller that applies several operations at once
(the nightly consolidation) opens one and calls them inside it. The public
single-operation functions wrap one each. Read-only functions take either
connection.

Schema authority: migration 20261205035335_learned_rules.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import aiosqlite

from genesis.identity.loader import _rule_key
from genesis.identity.paths import is_structure

logger = logging.getLogger(__name__)

SCOPES = frozenset({"global", "dev"})
SOURCES = frozenset({"claude_code", "genesis_chat", "cc_memory"})
KINDS = frozenset({"capture", "restatement"})
ACTORS = frozenset({"owner", "consolidate"})
CAUSES = frozenset({"capture", "consolidate", "owner_undo"})

MAX_RULE_WORDS = 30
MAX_WORDS_CHARS = 250

#: The rendered file's entry shape, ``[source; added; id]``: rule text with it could
#: pass for a second entry or forge one's provenance (``identity.learned``).
_ENTRY_SHAPE = re.compile(r"\[[^\]]*;[^\]]*;[^\]]*\]")

_COLUMNS = "id, scope, rule, status, retired_reason, retired_by, version, created_at, updated_at"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _row(cursor: aiosqlite.Cursor, row) -> dict | None:
    if row is None:
        return None
    return dict(zip([c[0] for c in cursor.description], row, strict=True))


def _check_evidence(source: str, kind: str, words: str) -> None:
    if source not in SOURCES:
        raise ValueError(f"unknown evidence source {source!r}")
    if kind not in KINDS:
        raise ValueError(f"unknown evidence kind {kind!r}")
    if not words.strip() or len(words) > MAX_WORDS_CHARS:
        raise ValueError(f"owner words must be 1-{MAX_WORDS_CHARS} characters")


# The connection whose transaction() is open in this task: apply_* checks it,
# so a transaction someone else opened (a deferred BEGIN) is never taken for ours.
_OURS: contextvars.ContextVar[aiosqlite.Connection | None] = contextvars.ContextVar(
    "learned_rules_transaction", default=None
)


def _require_transaction(db: aiosqlite.Connection) -> None:
    if _OURS.get() is not db or not db.in_transaction:
        raise RuntimeError("learned_rules apply_* runs only inside transaction(db)")


@contextlib.asynccontextmanager
async def transaction(db: aiosqlite.Connection) -> AsyncIterator[None]:
    """One write transaction on a connection the caller owns: ``BEGIN IMMEDIATE``,
    one commit.

    Refuses the shared ``SerializedConnection`` (TypeError: pass an owned
    connection, e.g. from ``genesis.db.connection.get_raw_db``) and a connection
    already in a transaction (committing would commit the caller's writes too).
    IMMEDIATE takes the write lock before any read, so a busy writer makes this
    wait at ``BEGIN`` (``busy_timeout`` applies) instead of failing at the first
    write. Any exception in the body rolls back this transaction and propagates.
    """
    from genesis.db.connection import SerializedConnection

    if isinstance(db, SerializedConnection):
        raise TypeError(
            "learned_rules writes need a connection they own (get_raw_db), not the shared "
            "SerializedConnection, which locks per statement and not per transaction"
        )
    if db.in_transaction:
        raise RuntimeError(
            "learned_rules transaction() entered inside an open transaction; it commits "
            "its own work and would commit the caller's too"
        )
    await db.execute("BEGIN IMMEDIATE")
    token = _OURS.set(db)
    try:
        yield
        await db.commit()
    except BaseException:
        # The transaction is entirely ours (the entry check), so a full rollback
        # takes nothing that belongs to anyone else. A failed rollback is logged,
        # never swallowed into success: the original error still propagates.
        try:
            await db.rollback()
        except Exception:
            logger.error(
                "learned_rules could not roll back; the connection still holds partial "
                "writes and must not be committed through",
                exc_info=True,
            )
        raise
    finally:
        _OURS.reset(token)


async def get(db: aiosqlite.Connection, rule_id: str) -> dict | None:
    cursor = await db.execute(f"SELECT {_COLUMNS} FROM learned_rules WHERE id = ?", (rule_id,))
    return _row(cursor, await cursor.fetchone())


async def list_active(db: aiosqlite.Connection, scope: str) -> list[dict]:
    """Active rules of *scope*, oldest first, each with ``source``: its first capture's."""
    cursor = await db.execute(
        f"SELECT {_COLUMNS}, (SELECT e.source FROM learned_rule_evidence e "
        "WHERE e.rule_id = r.id ORDER BY e.id LIMIT 1) AS source "
        "FROM learned_rules r WHERE scope = ? AND status = 'active' "
        "ORDER BY created_at, id",
        (scope,),
    )
    return [_row(cursor, row) for row in await cursor.fetchall()]


async def is_blocked(db: aiosqlite.Connection, scope: str, rule_text: str) -> bool:
    """True when the owner retired a rule of *scope* with the same text (case kept)."""
    cursor = await db.execute(
        "SELECT rule FROM learned_rules "
        "WHERE scope = ? AND status = 'retired' AND retired_by = 'owner'",
        (scope,),
    )
    key = _rule_key(rule_text)
    return any(_rule_key(row[0]) == key for row in await cursor.fetchall())


async def history(db: aiosqlite.Connection, rule_id: str) -> list[dict]:
    """A rule's history rows, oldest first."""
    cursor = await db.execute(
        "SELECT * FROM learned_rules_history WHERE rule_id = ? ORDER BY id", (rule_id,)
    )
    return [_row(cursor, row) for row in await cursor.fetchall()]


async def evidence(db: aiosqlite.Connection, rule_id: str) -> list[dict]:
    """A rule's evidence rows, oldest first."""
    cursor = await db.execute(
        "SELECT * FROM learned_rule_evidence WHERE rule_id = ? ORDER BY id", (rule_id,)
    )
    return [_row(cursor, row) for row in await cursor.fetchall()]


async def count_restatements(db: aiosqlite.Connection, rule_id: str, since: str) -> int:
    """Restatement rows for a rule recorded at or after *since* (ISO UTC)."""
    cursor = await db.execute(
        "SELECT COUNT(*) FROM learned_rule_evidence "
        "WHERE rule_id = ? AND kind = 'restatement' AND created_at >= ?",
        (rule_id, since),
    )
    return (await cursor.fetchone())[0]


async def count_created_since(db: aiosqlite.Connection, since: str) -> int:
    """Rules of any scope or status created at or after *since* (ISO UTC): the daily cap."""
    cursor = await db.execute("SELECT COUNT(*) FROM learned_rules WHERE created_at >= ?", (since,))
    return (await cursor.fetchone())[0]


async def _history(
    db: aiosqlite.Connection,
    rule_id: str,
    op: str,
    before: dict | None,
    after: dict | None,
    cause: str,
    run_id: str | None,
) -> None:
    await db.execute(
        "INSERT INTO learned_rules_history "
        "(rule_id, op, before, after, cause, run_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            rule_id,
            op,
            None if before is None else json.dumps(before, ensure_ascii=False),
            None if after is None else json.dumps(after, ensure_ascii=False),
            cause,
            run_id,
            _now(),
        ),
    )


def looks_like_structure(rule: str) -> bool:
    """True when *rule* imitates the file around it: a heading, note or comment line, or an entry tag."""
    text = _rule_key(rule)
    return is_structure(rule) or is_structure(text) or bool(_ENTRY_SHAPE.search(text))


async def apply_add_rule(
    db: aiosqlite.Connection,
    *,
    scope: str,
    rule: str,
    source: str,
    session_id: str,
    locator: str,
    words: str,
    cause: str = "capture",
    run_id: str | None = None,
) -> str | None:
    """:func:`add_rule` as one step of the caller's ``async with transaction(db)``;
    raises RuntimeError anywhere else."""
    _require_transaction(db)
    if scope not in SCOPES:
        raise ValueError(f"unknown scope {scope!r}")
    if cause not in CAUSES:
        raise ValueError(f"unknown cause {cause!r}")
    text = _rule_key(rule)
    if not text or len(text.split()) > MAX_RULE_WORDS:
        raise ValueError(f"a rule must be 1-{MAX_RULE_WORDS} words")
    if looks_like_structure(rule):
        raise ValueError("a rule must not look like file structure or a rendered entry")
    _check_evidence(source, "capture", words)
    cursor = await db.execute(
        "SELECT 1 FROM learned_rule_evidence WHERE source = ? AND session_id = ? AND locator = ?",
        (source, session_id, locator),
    )
    if await cursor.fetchone() is not None:
        logger.info(
            "learned rule not added: %s %s:%s already captured", source, session_id, locator
        )
        return None
    if await is_blocked(db, scope, text):
        logger.info("learned rule not added: the owner retired the same text in %s", scope)
        return None
    if any(_rule_key(r["rule"]) == text for r in await list_active(db, scope)):
        logger.info("learned rule not added: an active %s rule already says it", scope)
        return None
    rule_id = uuid.uuid4().hex[:12]
    now = _now()
    await db.execute(
        "INSERT INTO learned_rules (id, scope, rule, status, version, created_at, updated_at) "
        "VALUES (?, ?, ?, 'active', 1, ?, ?)",
        (rule_id, scope, text, now, now),
    )
    await db.execute(
        "INSERT INTO learned_rule_evidence "
        "(rule_id, source, session_id, locator, words, kind, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'capture', ?)",
        (rule_id, source, session_id, locator, words, now),
    )
    await _history(db, rule_id, "add", None, await get(db, rule_id), cause, run_id)
    return rule_id


async def add_rule(db: aiosqlite.Connection, **kw) -> str | None:
    """Store a new active rule with its first evidence row; return its id.

    The rule is stored whitespace-collapsed and NFC (``_rule_key``), so it renders
    as one line. Returns None, storing nothing, when that owner line was already
    captured (a re-read), the owner retired the same text in this scope, or an
    active rule of the scope already says it; the caller records a restatement
    instead. Raises ValueError on an unknown scope, source or cause, an empty or
    over-long rule, a rule that looks like file structure (``identity.paths.
    is_structure``) or a rendered ``[x; y; z]`` entry, or owner words over the
    length limit. Keywords as
    :func:`apply_add_rule`.
    """
    async with transaction(db):
        return await apply_add_rule(db, **kw)


async def apply_evidence(
    db: aiosqlite.Connection,
    rule_id: str,
    *,
    source: str,
    session_id: str,
    locator: str,
    words: str,
    kind: str,
) -> bool:
    """:func:`add_evidence` as one step of the caller's ``async with transaction(db)``;
    raises RuntimeError anywhere else."""
    _require_transaction(db)
    _check_evidence(source, kind, words)
    cursor = await db.execute(
        "INSERT INTO learned_rule_evidence "
        "(rule_id, source, session_id, locator, words, kind, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (source, session_id, locator) DO NOTHING",
        (rule_id, source, session_id, locator, words, kind, _now()),
    )
    return cursor.rowcount == 1


async def add_evidence(db: aiosqlite.Connection, rule_id: str, **kw) -> bool:
    """Record owner words for a rule. False when the same line is already recorded."""
    async with transaction(db):
        return await apply_evidence(db, rule_id, **kw)


async def _change(
    db: aiosqlite.Connection,
    before: dict,
    *,
    op: str,
    by: str,
    expected_version: int | None,
    run_id: str | None,
    sets: dict,
) -> bool:
    """Apply *sets* to the rule *before* under the owner-wins rule; True when applied."""
    rule_id = before["id"]
    if by == "consolidate":
        latest = await history(db, rule_id)
        if before["version"] != expected_version or (
            latest and latest[-1]["cause"] == "owner_undo"
        ):
            logger.info(
                "learned rule %s: consolidation %s skipped (changed or owner's)", rule_id, op
            )
            return False
    assignments = ", ".join(f"{column} = ?" for column in sets)
    await db.execute(
        f"UPDATE learned_rules SET {assignments}, version = version + 1, updated_at = ? "
        "WHERE id = ?",
        (*sets.values(), _now(), rule_id),
    )
    cause = "owner_undo" if by == "owner" else "consolidate"
    await _history(db, rule_id, op, before, await get(db, rule_id), cause, run_id)
    return True


def _check_actor(by: str, expected_version: int | None) -> None:
    if by not in ACTORS:
        raise ValueError(f"unknown actor {by!r}")
    if by == "consolidate" and expected_version is None:
        raise ValueError("a consolidation change needs the version it read")


# Retire and restore change what the learned files show: callers re-render via
# identity.learned.render_all after commit (PR4 undo, PR3 consolidation).


async def apply_retire(
    db: aiosqlite.Connection,
    rule_id: str,
    *,
    by: str,
    reason: str,
    expected_version: int | None = None,
    run_id: str | None = None,
) -> bool:
    """:func:`retire` as one step of the caller's ``async with transaction(db)``;
    raises RuntimeError anywhere else."""
    _require_transaction(db)
    _check_actor(by, expected_version)
    current = await get(db, rule_id)
    if current is None:
        return False
    if current["status"] == "retired" and (by == "consolidate" or current["retired_by"] == "owner"):
        return False
    return await _change(
        db,
        current,
        op="retire",
        by=by,
        expected_version=expected_version,
        run_id=run_id,
        sets={"status": "retired", "retired_reason": reason, "retired_by": by},
    )


async def retire(db: aiosqlite.Connection, rule_id: str, **kw) -> bool:
    """Retire a rule. ``by="owner"`` always applies, and also takes over a rule the
    consolidation retired, so its text becomes blocked; ``by="consolidate"`` applies
    only at *expected_version* and never over an owner's latest change. Keywords as
    :func:`apply_retire`."""
    async with transaction(db):
        return await apply_retire(db, rule_id, **kw)


async def apply_restore(
    db: aiosqlite.Connection,
    rule_id: str,
    *,
    by: str = "owner",
    expected_version: int | None = None,
    run_id: str | None = None,
) -> bool:
    """:func:`restore` as one step of the caller's ``async with transaction(db)``;
    raises RuntimeError anywhere else."""
    _require_transaction(db)
    _check_actor(by, expected_version)
    current = await get(db, rule_id)
    if current is None or current["status"] == "active":
        return False
    if by == "consolidate":
        # Consolidation never brings back text the owner retired under another
        # rule, nor text an active rule of the scope already says: both are read
        # inside the caller's transaction, so they cannot change before the write.
        key = _rule_key(current["rule"])
        if await is_blocked(db, current["scope"], current["rule"]) or any(
            _rule_key(other["rule"]) == key for other in await list_active(db, current["scope"])
        ):
            logger.info(
                "learned rule %s: consolidation restore skipped (text blocked or active)", rule_id
            )
            return False
    applied = await _change(
        db,
        current,
        op="restore",
        by=by,
        expected_version=expected_version,
        run_id=run_id,
        sets={"status": "active", "retired_reason": None, "retired_by": None},
    )
    if applied and by == "owner":
        key = _rule_key(current["rule"])
        for other in await list_active(db, current["scope"]):
            if other["id"] != rule_id and _rule_key(other["rule"]) == key:
                await apply_retire(
                    db, other["id"], by="owner", reason=f"duplicate of restored {rule_id}"
                )
    return applied


async def restore(db: aiosqlite.Connection, rule_id: str, **kw) -> bool:
    """Re-activate a retired rule, under the same owner-wins rule as :func:`retire`.

    An owner restore also retires, in the same transaction, any other active rule
    of the scope with the same text, so the restored rule is not active twice.
    Keywords as :func:`apply_restore`.
    """
    async with transaction(db):
        return await apply_restore(db, rule_id, **kw)
