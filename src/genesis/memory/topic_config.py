"""Configuration topics: one live topic per configured thing, kept current on every start.

Topic spec D-4 (as amended by AM-5 and AM-6). Three sources, each a
``config_ref`` prefix:

- ``peer:<name>``: handoff peers (``handoff_send.load_peers``). The peer's name
  is a ``config`` name, and so is each entry of the peer's optional ``names:``
  list; listed names carry ``generic_set_by='config'``, so the generic flag never
  applies to them (D-6).
- ``model:<name>``: the roster's ``models:`` (base plus overlay,
  ``cc/roster.load_roster``); a model set to ``null`` is not configured.
  Model-routing slugs are not names a person says.
- ``agent:<peer_id>``: enrolled agent peers (the ``peers`` table, active rows).
  The table has no display name; the peer id is the name.

Nothing about an entry is stored but its key and names: a card renders the
entry itself when read (PR 2), so it cannot go stale. Idempotent: a run that
finds everything current writes nothing. A removed entry retires its topic, and
an entry added back restores that same topic (its id, so its handle, survives).

What cannot be read changes nothing it covers: an unreadable source (any error
its loader raises) is skipped for the run, additions, retirements and
attachments all, so an unreadable overlay never reads as "nothing configured"
and the other sources still reconcile; a ``names:`` value that is not a list of
strings (``null`` included; leave the key out for none) leaves that peer's
listed names, and its own name's attributes, as they are; an entry whose write
fails is logged and skipped, and the rest of the run goes on. An entry whose own name
normalises to nothing (``2026``, ``!!``) gets no topic (AM-7).

A concept entity whose normalised name equals a configured model's name joins
that model's topic unless it is already a live member elsewhere (AM-5); a run
whose roster is unreadable attaches nothing. Peer and agent-peer names, and
``names:`` phrases, attach nothing. ``configured_model_names()`` gives a caller
(the topic seed) those model names as read now, or ``None`` when the roster
cannot be read.

One run is one transaction on a connection the caller owns: the files are read
first, then ``BEGIN IMMEDIATE``, every database read, every write, one commit;
any error rolls the whole run back and is raised. Never pass the server's shared
``SerializedConnection``, which locks per statement and not per transaction
(``crud/topics.py``, "Transactions").
"""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from contextlib import suppress
from typing import NamedTuple

import aiosqlite

from genesis.cc.roster import RosterError, load_roster
from genesis.db.connection import SerializedConnection
from genesis.db.crud import topics
from genesis.memory.topic_names import normalize
from genesis.session_awareness.handoff_send import PeerError, load_peers

logger = logging.getLogger(__name__)

# What makes one entry's write fail without the database being at fault; a
# database error (locked, I/O) still ends the whole run.
_ENTRY_ERRORS = (ValueError, TypeError, RuntimeError, sqlite3.IntegrityError)


class Entry(NamedTuple):
    """One configured thing: its display name, and its names keyed by normalised form."""

    display: str
    names: dict[str, str | None]  # normalised name -> generic_set_by
    complete: bool  # False when a listed-names value was unreadable: retire none of them


class _Have(NamedTuple):
    """A live ``config`` name already stored: its row id and the attributes configuration sets."""

    id: int
    set_by: str | None
    generic: bool


Wanted = dict[str, Entry]


def _entry(display: str, listed: list[str] | None = None) -> Entry | None:
    """The entry's names; ``listed=None`` means its listed names could not be read."""
    own = normalize(display)
    if not own:  # a digits-only name is never a topic name (spec D-2, AM-7)
        logger.warning("configuration entry %r is empty once normalised; no topic", display)
        return None
    names: dict[str, str | None] = {own: None}
    for raw in listed or ():
        norm = normalize(raw)
        if not norm:
            logger.warning("configuration name %r is empty once normalised; skipped", raw)
            continue
        names[norm] = names.get(norm) or "config"
    return Entry(display, names, listed is not None)


# Each source is read at its own boundary: its loader's expected error first,
# then any other one (a decode error, a bad row), so one unreadable source is
# skipped for the run and never stops the other two.


def _peers() -> Wanted | None:
    try:
        return _peer_entries(load_peers())
    except PeerError as exc:
        logger.warning("configuration topics: peers skipped this run: %s", exc)
    except Exception:
        logger.warning("configuration topics: peers skipped this run", exc_info=True)
    return None


def _peer_entries(peers: dict[str, dict]) -> Wanted:
    wanted: Wanted = {}
    for name, settings in peers.items():
        if "names" not in settings:  # only an absent key means no listed names
            listed: list[str] | None = []
        else:
            listed = settings["names"]
            if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
                logger.warning(
                    "peer %r: `names` must be a list of strings (write [] or leave the key "
                    "out for none); its listed names are left as they are this run",
                    name,
                )
                listed = None
        entry = _entry(name, listed)
        if entry is not None:
            wanted[f"peer:{name}"] = entry
    return wanted


def _models() -> Wanted | None:
    try:
        return _model_entries(load_roster(strict=True).get("models"))
    except RosterError as exc:
        logger.warning("configuration topics: roster models skipped this run: %s", exc)
    except Exception:
        logger.warning("configuration topics: roster models skipped this run", exc_info=True)
    return None


def configured_model_names() -> frozenset[str] | None:
    """The configured models' names, read now and normalised as the reconciler attaches by.

    ``None`` when the roster cannot be read: then which concepts belong to a
    model is not known, and must not be decided (an empty set would mean "no
    models", which an unreadable roster does not say).
    """
    got = _models()
    return None if got is None else frozenset(n for e in got.values() for n in e.names)


def _model_entries(models: object) -> Wanted | None:
    if not isinstance(models, dict):
        logger.warning("configuration topics: roster `models` is not a mapping; skipped")
        return None
    wanted: Wanted = {}
    for name, settings in models.items():
        if settings is None:  # set to null in an overlay: removed (as `roster.resolve` reads it)
            continue
        entry = _entry(str(name))
        if entry is not None:
            wanted[f"model:{name}"] = entry
    return wanted


async def _agents(db: aiosqlite.Connection) -> Wanted | None:
    try:
        rows = await (await db.execute("SELECT peer_id FROM peers WHERE active = 1")).fetchall()
        wanted: Wanted = {}
        for (peer_id,) in rows:
            entry = _entry(peer_id)  # a NULL or non-text peer_id raises here
            if entry is not None:
                wanted[f"agent:{peer_id}"] = entry
        return wanted
    except sqlite3.Error as exc:
        logger.warning("configuration topics: agent peers skipped this run: %s", exc)
    except Exception:
        logger.warning("configuration topics: agent peers skipped this run", exc_info=True)
    return None


async def _candidates(db: aiosqlite.Connection, names: set[str]) -> list[tuple[str, str]]:
    """Active concepts whose name may normalise to one of ``names``: (entity_id, name)."""
    if not names:
        return []
    # Prefilter in SQL so a start does not normalise every concept (~49k live,
    # ~150 ms in Python). An ASCII name normalises to `n` only if it contains n's
    # words in order (LIKE is ASCII case-insensitive; `%` covers whitespace runs
    # and edge punctuation), and a non-ASCII name is always a candidate, so the
    # prefilter loses no exact match; normalize() then decides. `likes` holds only
    # `?` placeholders.
    patterns = ["%" + "%".join(name.split()) + "%" for name in sorted(names)]
    likes = " OR ".join("e.name LIKE ?" for _ in patterns)
    rows = await (
        await db.execute(
            "SELECT e.entity_id, e.name FROM entities e "  # noqa: S608
            "WHERE e.entity_type = 'concept' AND e.status = 'active' "
            f"AND (length(e.name) != length(CAST(e.name AS BLOB)) OR {likes})",
            patterns,
        )
    ).fetchall()
    # The order is fixed here, not in SQL: an ORDER BY on the primary key made
    # SQLite visit every concept through an index (~230-300 ms against ~75 ms
    # for the plain scan, measured).
    return sorted((entity_id, name) for entity_id, name in rows if normalize(name) in names)


async def _ensure_entry(
    db: aiosqlite.Connection,
    ref: str,
    entry: Entry,
    topic_id: str | None,
    have_by_topic: dict[str, dict[str, _Have]],
    counts: Counter[str],
) -> str:
    """Make ``ref``'s topic live with ``entry``'s names; return the topic id."""
    if topic_id is None:
        topic_id = await topics.restore_topic(db, config_ref=ref, _commit=False)
        if topic_id is not None:
            counts["topics_restored"] += 1
        else:
            topic = await topics.add_topic(
                db, display_name=entry.display, kind="named", config_ref=ref, _commit=False
            )
            topic_id = topic.id
            counts["topics_created"] += topic.created
    have = have_by_topic.get(topic_id, {})
    for name, set_by in entry.names.items():
        if name in have:
            row = have[name]
            # An incomplete entry knows only its own name, not whether it is
            # listed, so it leaves the stored attributes as they are.
            if entry.complete and (row.set_by != set_by or (set_by == "config" and row.generic)):
                counts["names_updated"] += await topics.set_config_name_generic_by(
                    db, row.id, set_by, _commit=False
                )
            continue
        added = await topics.add_name(
            db,
            topic_id=topic_id,
            name=name,
            source_class="config",
            generic_set_by=set_by,
            _commit=False,
        )
        counts["names_added"] += added.created
    if entry.complete:
        for name, row in have.items():
            if name not in entry.names:
                counts["names_retired"] += await topics.retire_name(
                    db, row.id, source_class="config", _commit=False
                )
    return topic_id


async def _reconcile(db: aiosqlite.Connection, sources: dict[str, Wanted | None]) -> Counter:
    counts: Counter[str] = Counter()
    wanted: Wanted = {}
    read: list[str] = []
    for prefix, got in sources.items():
        if got is None:
            counts["sources_skipped"] += 1
            continue
        read.append(prefix)
        wanted.update(got)

    # Reads, all before the first write.
    live = dict(
        await (
            await db.execute(
                "SELECT config_ref, id FROM topics "
                "WHERE config_ref IS NOT NULL AND retired_at IS NULL"
            )
        ).fetchall()
    )
    # Live config names of every config topic, retired ones included, so a
    # restored topic's surviving names are known too.
    have: dict[str, dict[str, _Have]] = {}
    for topic_id, name, name_id, set_by, generic in await (
        await db.execute(
            "SELECT n.topic_id, n.name, n.id, n.generic_set_by, n.generic "
            "FROM topic_names n JOIN topics t ON t.id = n.topic_id "
            "WHERE t.config_ref IS NOT NULL AND n.source_class = 'config' "
            "AND n.retired_at IS NULL"
        )
    ).fetchall():
        have.setdefault(topic_id, {})[name] = _Have(name_id, set_by, bool(generic))
    members = dict(
        await (
            await db.execute(
                "SELECT entity_id, topic_id FROM topic_members WHERE retired_at IS NULL"
            )
        ).fetchall()
    )
    # Attachment candidates come from a roster read this run only: an unreadable
    # roster keeps its topics and their members, and attaches nothing.
    model_names = {ref: set(e.names) for ref, e in wanted.items() if ref.startswith("model:")}
    candidates = await _candidates(db, {n for names in model_names.values() for n in names})

    # Writes.
    retired: set[str] = set()
    for ref, topic_id in sorted(live.items()):
        if ref in wanted or not ref.startswith(tuple(read)):
            continue
        if await topics.retire_topic(db, topic_id, config_ref=ref, _commit=False):
            retired.add(topic_id)
            counts["topics_retired"] += 1
    ids = {ref: topic_id for ref, topic_id in live.items() if topic_id not in retired}
    for ref in sorted(wanted):
        entry_counts: Counter[str] = Counter()
        await db.execute("SAVEPOINT config_entry")
        try:
            topic_id = await _ensure_entry(db, ref, wanted[ref], live.get(ref), have, entry_counts)
        except _ENTRY_ERRORS as exc:
            await db.execute("ROLLBACK TO config_entry")
            await db.execute("RELEASE config_entry")
            logger.warning("configuration topic %s skipped this run: %s", ref, exc, exc_info=True)
            counts["entries_skipped"] += 1
            continue
        await db.execute("RELEASE config_entry")
        ids[ref] = topic_id
        counts.update(entry_counts)

    by_name: dict[str, str] = {}
    for ref in sorted(model_names):
        if ref in ids:
            for name in sorted(model_names[ref]):
                by_name.setdefault(name, ids[ref])
    attached = 0
    for entity_id, name in candidates:
        topic_id = by_name.get(normalize(name))
        held = members.get(entity_id)
        if topic_id is None or (held is not None and held not in retired):
            continue
        await topics.add_member(
            db, topic_id=topic_id, entity_id=entity_id, status="member", _commit=False
        )
        members[entity_id] = topic_id
        attached += 1
    counts["concepts_attached"] = attached
    return counts


async def ensure_config_topics(db: aiosqlite.Connection) -> dict[str, int]:
    """Bring configuration topics in line with install configuration; return counts.

    ``db`` is a connection the caller owns, with no transaction open. The run is
    one ``BEGIN IMMEDIATE`` transaction; on any error it is rolled back and the
    error raised.
    """
    if isinstance(db, SerializedConnection):
        raise TypeError("ensure_config_topics needs an owned connection, not the shared one")
    # The files first, so the write lock is not held while they are read.
    sources: dict[str, Wanted | None] = {"peer:": _peers(), "model:": _models()}
    await db.execute("BEGIN IMMEDIATE")
    try:
        sources["agent:"] = await _agents(db)
        counts = await _reconcile(db, sources)
        await db.commit()
    except BaseException:
        with suppress(Exception):
            await db.rollback()
        raise
    return dict(counts)
