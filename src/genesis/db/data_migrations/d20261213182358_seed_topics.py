"""Seed the topic store: one topic per named entity and qualifying concept (topic spec D-4).

Which entities get a topic, as of the seed's start (its cutoff):

- named things: every active entity typed product, device, repo, subsystem,
  person, org, host, install or project;
- concepts: every active concept mentioned at least 5 times, on at least 3
  distinct UTC days, counted from ``entity_mentions`` joined to
  ``memory_metadata.created_at``.

Each gets a topic (kind ``named`` or ``concept``) with the entity as a member and
its name as an ``inferred`` name. Entities of one type whose names are identical
after Unicode normalisation (NFKC, casefold, whitespace) share one topic (AM-5);
names that differ only by edge punctuation (``main`` and ``main()``) stay two
topics that share the stored name, two senses of it. A name that is only digits
once normalised (``#1379``) is skipped and counted (AM-7).

Whether a concept is a configured model's is decided only from the roster as
this run reads it (``topic_config.configured_model_names``, read after this
seed's own reconcile), never from stored topics. A concept spelled like one of
those names is left to the configuration reconciler, which attaches it to that
model's topic (AM-5); when the roster cannot be read, every concept is deferred
(named things still seed). A failed reconcile is logged and the seed goes on.
``verify()`` counts left and deferred concepts too, so until a later run has
attached or seeded them the seed does not verify, and the runner replays it
(idempotently) on later starts.

Concepts that qualify after the seed get topics from the drafting job (PR 7),
not from here. Reads first, then writes on its own connection, committing every
``_BATCH`` topics or ``_BATCH_SECONDS``, whichever comes first, and pausing
``_PAUSE_S`` after each commit so the live server's writers get the lock.
Idempotent: an entity with a live member row is skipped (the unique index's
own test, whatever its topic's state), and a re-run writes nothing.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime

from genesis.db.connection import MIGRATION_BUSY_TIMEOUT_MS
from genesis.db.integrity import ro_uri
from genesis.env import genesis_db_path
from genesis.memory import topic_config
from genesis.memory.topic_names import normalize

logger = logging.getLogger(__name__)

requires_operator = False

MIGRATION_ID = "d20261213182358"
NAMED_TYPES = (
    "product",
    "device",
    "repo",
    "subsystem",
    "person",
    "org",
    "host",
    "install",
    "project",
)
MIN_MENTIONS = 5
MIN_DAYS = 3
_BATCH = 100
# Pause after each mid-run commit: SQLite's busy handler retries a waiting writer
# after sleeps of up to 100 ms, so a seed that begins its next batch at once can
# hold the lock past a server writer's 5 s busy timeout (measured: one waited 5.7 s).
_PAUSE_S = 0.25
# A batch also commits once it has run this long, so a loaded box cannot stretch one
# lock hold toward that timeout (measured: a 100-group batch took 1.77 s under load).
_BATCH_SECONDS = 0.5

# date() and julianday() read the stored offset, so days and the cutoff are UTC.
# The mention row's own time and the entity's are bounded too, so an old memory
# re-extracted after the cutoff does not count toward it.
_QUALIFIED = f"""
SELECT e.entity_id, e.name, e.entity_type FROM entities e
WHERE e.status = 'active' AND julianday(e.created_at) <= julianday(:cutoff)
  AND e.entity_type IN ({", ".join(f"'{t}'" for t in NAMED_TYPES)})
UNION ALL
SELECT e.entity_id, e.name, e.entity_type FROM entities e
JOIN entity_mentions em ON em.entity_id = e.entity_id
JOIN memory_metadata m ON m.memory_id = em.memory_id
WHERE e.entity_type = 'concept' AND e.status = 'active'
  AND julianday(e.created_at) <= julianday(:cutoff)
  AND julianday(em.created_at) <= julianday(:cutoff)
  AND julianday(m.created_at) <= julianday(:cutoff)
GROUP BY e.entity_id
HAVING COUNT(*) >= {MIN_MENTIONS} AND COUNT(DISTINCT date(m.created_at)) >= {MIN_DAYS}
ORDER BY 3, 2, 1
"""  # noqa: S608 (constants only)


def _same_name(name: str) -> str:
    """The merge key: Unicode-identical names only, before any edge stripping."""
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def _plan(
    con: sqlite3.Connection, cutoff: str, model_names: frozenset[str] | None
) -> tuple[list[list[tuple]], Counter]:
    """Group the entities that qualify by ``cutoff`` into the topics they need.

    ``model_names`` are the configured models' names read this run, or ``None``
    when the roster could not be read: then no concept is planned.
    """
    counts: Counter = Counter()
    groups: dict[tuple[str, str], list[tuple]] = {}
    for entity_id, name, entity_type in con.execute(_QUALIFIED, {"cutoff": cutoff}):
        norm = normalize(name)
        if not norm:
            counts["skipped_digits_only"] += 1
        elif entity_type == "concept" and model_names is None:
            counts["deferred_roster_unread"] += 1
        elif entity_type == "concept" and norm in model_names:
            counts["left_for_configuration"] += 1
        else:
            groups.setdefault((entity_type, _same_name(name)), []).append(
                (entity_id, name, entity_type)
            )
    return list(groups.values()), counts


def _qualified(con: sqlite3.Connection, cutoff: str) -> list[str]:
    """Every entity that qualifies by ``cutoff`` and has a name: what ``verify()`` checks.

    Unlike :func:`_plan`, this keeps the concepts left to the configuration
    reconciler: the seed is done only once they are members too.
    """
    return [
        entity_id
        for entity_id, name, _type in con.execute(_QUALIFIED, {"cutoff": cutoff})
        if normalize(name)
    ]


def _held(con: sqlite3.Connection) -> set[str]:
    """Entities with a live member row: what ``idx_topic_members_live`` refuses to add again."""
    return {
        e for (e,) in con.execute("SELECT entity_id FROM topic_members WHERE retired_at IS NULL")
    }


def _live_members(con: sqlite3.Connection) -> dict[str, str]:
    """Entity -> topic, for members of live topics: what ``verify()`` counts as done."""
    return dict(
        con.execute(
            "SELECT m.entity_id, m.topic_id FROM topic_members m JOIN topics t ON t.id = m.topic_id"
            " WHERE m.retired_at IS NULL AND t.retired_at IS NULL"
        )
    )


async def _amigrate(path: str) -> dict:
    from genesis.db.connection import connect_aiosqlite_rw
    from genesis.db.crud import topics

    cutoff = datetime.now(UTC).isoformat()
    started = time.monotonic()
    async with connect_aiosqlite_rw(path, existing_only=True) as db:
        await db.execute(f"PRAGMA busy_timeout = {MIGRATION_BUSY_TIMEOUT_MS}")
        try:
            configuration = await topic_config.ensure_config_topics(db)
        except Exception as exc:  # configuration is the reconciler's; the seed goes on
            logger.warning(
                "seed_topics: configuration topics not reconciled: %s", exc, exc_info=True
            )
            configuration = {"error": type(exc).__name__}
            if db.in_transaction:  # never commit the reconciler's half-done writes
                await db.rollback()
        # Read after the reconcile: a configuration edit landing between the two
        # can then only leave a concept for a later run, never seed it apart.
        model_names = topic_config.configured_model_names()

        with closing(sqlite3.connect(ro_uri(path), uri=True)) as ro:
            groups, counts = _plan(ro, cutoff, model_names)
            held = _held(ro)
            members = _live_members(ro)

        commits = 0
        longest = 0.0
        batch_started = time.monotonic()
        pending = 0
        for group in groups:
            todo = [e for e in group if e[0] not in held]
            if not todo:
                continue
            topic_id = next((members[e[0]] for e in group if e[0] in members), None)
            if topic_id is None:
                _id, name, entity_type = group[0]
                kind = "concept" if entity_type == "concept" else "named"
                topic = await topics.add_topic(db, display_name=name, kind=kind, _commit=False)
                topic_id = topic.id
                await topics.add_name(
                    db, topic_id=topic_id, name=name, source_class="inferred", _commit=False
                )
                counts["topics_created"] += 1
                counts["merged_groups"] += len(group) > 1
            for entity_id, _name, _type in todo:
                await topics.add_member(
                    db, topic_id=topic_id, entity_id=entity_id, status="member", _commit=False
                )
                counts["members_added"] += 1
            pending += 1
            if pending == _BATCH or time.monotonic() - batch_started >= _BATCH_SECONDS:
                await db.commit()
                commits += 1
                longest = max(longest, time.monotonic() - batch_started)
                await asyncio.sleep(_PAUSE_S)
                batch_started, pending = time.monotonic(), 0
        if pending:
            await db.commit()
            commits += 1
            longest = max(longest, time.monotonic() - batch_started)

    for key in (
        "topics_created",
        "members_added",
        "merged_groups",
        "skipped_digits_only",
        "left_for_configuration",
        "deferred_roster_unread",
    ):
        counts.setdefault(key, 0)
    result = {
        **counts,
        "commits": commits,
        "longest_batch_s": round(longest, 3),
        "seconds": round(time.monotonic() - started, 3),
        "configuration": configuration,
    }
    if counts["deferred_roster_unread"]:
        # verify() stays False until a run can read the roster; name the cause here.
        logger.warning(
            "seed_topics: model roster unreadable; %d concepts held back until a run can read it",
            counts["deferred_roster_unread"],
        )
    logger.info("seed_topics: %s", result)
    return result


def migrate() -> dict:
    """Seed entity topics (see module docstring). Own connection, runner's worker thread."""
    return asyncio.run(_amigrate(str(genesis_db_path())))


def verify() -> bool:
    """Done when every entity that qualified by the seed's cutoff is a live member.

    That includes the concepts the seed did not place itself: one spelled like a
    configured model's name, left to the configuration reconciler, and every
    concept of a run whose roster could not be read, deferred. Until a later run
    has attached or seeded them this returns False, the runner marks the seed
    failed, and it is replayed (idempotently, writing nothing it already wrote)
    on the next start. It reads members only, never which topics exist, so a
    stored model topic cannot make it True early. Digits-only names are skipped
    by the seed and not counted.

    The cutoff is read from state: this migration's ledger ``started_at``, set
    when the runner claimed it, which is before ``migrate()`` took its own. So a
    concept the live server makes qualify later never fails the check. With no
    ledger row (never claimed), the cutoff is now.
    """
    with closing(sqlite3.connect(ro_uri(genesis_db_path()), uri=True)) as con:
        row = con.execute(
            "SELECT started_at FROM data_migrations WHERE id = ?", (MIGRATION_ID,)
        ).fetchone()
        cutoff = row[0] if row and row[0] else datetime.now(UTC).isoformat()
        qualified = _qualified(con, cutoff)
        members = _live_members(con)
    return all(entity_id in members for entity_id in qualified)
