"""The topic seed: one topic per named entity and qualifying concept (topic spec D-4).

Named things qualify by type alone; a concept qualifies with at least 5 mentions
across at least 3 distinct UTC days. Names identical after Unicode
normalisation merge; edge-punctuation variants stay separate senses; a
digits-only name is skipped; a concept spelled like a configuration name is left
to the configuration reconciler.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest

import genesis.db.data_migrations.d20261213182358_seed_topics as mig
from genesis.db.schema import create_all_tables

OLD = "2026-11-01T00:00:00+00:00"
DAYS = (
    "2026-11-02T10:00:00+00:00",
    "2026-11-03T10:00:00+00:00",
    "2026-11-04T10:00:00+00:00",
)


@pytest.fixture
def dbpath(tmp_path, monkeypatch):
    path = tmp_path / "genesis.db"

    async def _build():
        async with aiosqlite.connect(path) as db:
            await create_all_tables(db)
            await db.commit()

    asyncio.run(_build())
    monkeypatch.setattr(mig, "genesis_db_path", lambda: str(path))
    return path


def _con(path):
    return closing(sqlite3.connect(path))


def _entity(con, eid, name, etype="concept", status="active"):
    con.execute(
        "INSERT INTO entities (entity_id, name, norm_name, entity_type, status, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (eid, name, f"{eid}-key", etype, status, OLD, OLD),
    )


def _mentions(con, eid, stamps):
    for i, stamp in enumerate(stamps):
        mid = f"{eid}-m{i}"
        con.execute(
            "INSERT INTO memory_metadata (memory_id, created_at) VALUES (?, ?)", (mid, stamp)
        )
        con.execute(
            "INSERT INTO entity_mentions (memory_id, entity_id, provenance, created_at)"
            " VALUES (?, ?, 'EXTRACTED', ?)",
            (mid, eid, OLD),
        )


def _qualifying(con, eid, name):
    _entity(con, eid, name)
    _mentions(con, eid, [DAYS[0], DAYS[0], DAYS[1], DAYS[1], DAYS[2]])


def _topics(path) -> dict[str, list]:
    """{entity_id: [topic kind, stored name(s)]} for every live membership."""
    with _con(path) as con:
        rows = con.execute(
            "SELECT m.entity_id, t.kind, t.id FROM topic_members m JOIN topics t ON t.id = m.topic_id"
            " WHERE m.retired_at IS NULL AND t.retired_at IS NULL"
        ).fetchall()
        out = {}
        for eid, kind, tid in rows:
            names = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM topic_names WHERE topic_id = ? AND source_class = 'inferred'",
                    (tid,),
                )
            ]
            out[eid] = [kind, tid, names]
        return out


def _count(path, table) -> int:
    with _con(path) as con:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_seeds_named_things_and_qualifying_concepts(dbpath):
    with _con(dbpath) as con:
        _entity(con, "p1", "Genesis", etype="product")
        _entity(con, "r1", "GENesis-AGI", etype="repo")
        _entity(con, "pr", "#5722", etype="pr")  # not a topic type
        _entity(con, "gone", "Old thing", etype="product", status="gone")
        _qualifying(con, "c1", "memory recall")
        con.commit()
    assert mig.verify() is False
    out = mig.migrate()
    assert mig.verify() is True
    seeded = _topics(dbpath)
    assert set(seeded) == {"p1", "r1", "c1"}
    assert seeded["p1"][0] == "named" and seeded["p1"][2] == ["genesis"]
    assert seeded["c1"][0] == "concept" and seeded["c1"][2] == ["memory recall"]
    assert out["topics_created"] == 3 and out["members_added"] == 3


def test_a_concept_needs_five_mentions_on_three_utc_days(dbpath):
    with _con(dbpath) as con:
        _entity(con, "two-days", "two days")  # 6 mentions, 2 days
        _mentions(con, "two-days", [DAYS[0]] * 3 + [DAYS[1]] * 3)
        _entity(con, "four", "four mentions")  # 3 days, 4 mentions
        _mentions(con, "four", [DAYS[0], DAYS[1], DAYS[2], DAYS[2]])
        # Two local days but three UTC days: 20:00 at -05:00 is the next UTC day.
        _entity(con, "utc", "utc days")
        _mentions(
            con,
            "utc",
            [
                "2026-11-02T18:00:00-05:00",
                "2026-11-02T20:00:00-05:00",
                "2026-11-03T20:00:00-05:00",
                "2026-11-03T21:00:00-05:00",
                "2026-11-03T22:00:00-05:00",
            ],
        )
        con.commit()
    mig.migrate()
    assert set(_topics(dbpath)) == {"utc"}
    assert mig.verify() is True


def test_unicode_identical_names_merge_and_edge_variants_stay_apart(dbpath):
    with _con(dbpath) as con:
        _qualifying(con, "pr-a", "PR 1")  # narrow no-break space
        _qualifying(con, "pr-b", "PR 1")
        _qualifying(con, "main", "main")
        _qualifying(con, "main-call", "main()")
        _entity(con, "dev-a", "Edge Box", etype="device")
        _qualifying(con, "dev-c", "Edge Box")  # same name, another type: its own topic
        con.commit()
    out = mig.migrate()
    seeded = _topics(dbpath)
    assert seeded["pr-a"][1] == seeded["pr-b"][1] and seeded["pr-a"][2] == ["pr 1"]
    assert seeded["main"][1] != seeded["main-call"][1]
    assert seeded["main"][2] == seeded["main-call"][2] == ["main"]  # two senses of one name
    assert seeded["dev-a"][1] != seeded["dev-c"][1]
    assert out["merged_groups"] == 1 and out["topics_created"] == 5


def test_a_digits_only_name_is_skipped_and_counted(dbpath):
    with _con(dbpath) as con:
        _qualifying(con, "issue", "#1379")
        _entity(con, "year", "2026", etype="product")
        _qualifying(con, "kept", "pr #1379")
        con.commit()
    out = mig.migrate()
    assert set(_topics(dbpath)) == {"kept"}
    assert out["skipped_digits_only"] == 2
    assert mig.verify() is True


def test_a_concept_spelled_like_a_configuration_name_joins_that_topic(dbpath):
    with _con(dbpath) as con:
        _qualifying(con, "claude", "Claude")  # the shipped roster model `claude`
        con.commit()
    out = mig.migrate()
    with _con(dbpath) as con:
        (topic,) = con.execute(
            "SELECT t.config_ref FROM topic_members m JOIN topics t ON t.id = m.topic_id"
            " WHERE m.entity_id = 'claude'"
        ).fetchone()
    assert topic == "model:claude"
    assert out["left_for_configuration"] == 1 and out["topics_created"] == 0
    assert out["configuration"]["concepts_attached"] == 1
    assert mig.verify() is True


def test_a_concept_spelled_like_an_agent_peer_gets_its_own_topic(dbpath):
    """AM-5 attaches concepts to configured models only, so the seed leaves no other."""
    with _con(dbpath) as con:
        con.execute(
            "INSERT INTO peers (peer_id, epoch, same_owner, daily_allowance, active)"
            " VALUES ('peer-a', 'e1', 1, 10, 1)"
        )
        _qualifying(con, "c-agent", "Peer-A")
        con.commit()
    out = mig.migrate()
    assert _topics(dbpath)["c-agent"][0] == "concept"
    assert out["left_for_configuration"] == 0 and out["topics_created"] == 1
    assert mig.verify() is True


def test_a_reconcile_failure_does_not_stop_the_seed(dbpath, monkeypatch):
    async def boom(_db):
        raise RuntimeError("configuration unreadable")

    monkeypatch.setattr(mig.topic_config, "ensure_config_topics", boom)
    with _con(dbpath) as con:
        _entity(con, "p1", "Genesis", etype="product")
        con.commit()
    out = mig.migrate()
    assert set(_topics(dbpath)) == {"p1"}
    assert "error" in out["configuration"]
    assert mig.verify() is True


def test_a_failed_reconcile_leaves_nothing_for_the_seed_to_commit(dbpath, monkeypatch):
    """If the reconciler fails with its transaction still open, the seed must not commit
    the reconciler's half-done writes as part of its own first batch."""

    async def half_done(db):
        await db.execute(
            "INSERT INTO topics (id, display_name, kind, created_at)"
            " VALUES ('stray', 'stray', 'named', '2026-01-01T00:00:00+00:00')"
        )
        raise RuntimeError("failed mid-write, rollback did not run")

    monkeypatch.setattr(mig.topic_config, "ensure_config_topics", half_done)
    with _con(dbpath) as con:
        _entity(con, "p1", "Genesis", etype="product")
        con.commit()
    mig.migrate()
    with _con(dbpath) as con:
        assert con.execute("SELECT COUNT(*) FROM topics WHERE id = 'stray'").fetchone()[0] == 0
    assert set(_topics(dbpath)) == {"p1"}


def test_a_batch_commits_once_it_has_run_its_time_budget(dbpath, monkeypatch):
    """Batches are bounded by time as well as count, so a slow box cannot stretch one."""
    monkeypatch.setattr(mig, "_BATCH", 1000)
    monkeypatch.setattr(mig, "_BATCH_SECONDS", 0.0)
    with _con(dbpath) as con:
        for i in range(4):
            _entity(con, f"p{i}", f"Product {i}", etype="product")
        con.commit()
    out = mig.migrate()
    assert out["topics_created"] == 4 and out["commits"] == 4


def test_a_live_member_of_a_retired_topic_does_not_wedge_the_seed(dbpath):
    """The member-skip follows the unique index (a live member row), not its topic's state."""
    with _con(dbpath) as con:
        _entity(con, "held", "Held thing", etype="product")
        _entity(con, "free", "Free thing", etype="product")
        con.execute(
            "INSERT INTO topics (id, display_name, kind, created_at, retired_at)"
            " VALUES ('t-old', 'Held thing', 'named', ?, ?)",
            (OLD, OLD),
        )
        con.execute(
            "INSERT INTO topic_members (topic_id, entity_id, status, created_at)"
            " VALUES ('t-old', 'held', 'member', ?)",
            (OLD,),
        )
        con.commit()
    out = mig.migrate()
    assert set(_topics(dbpath)) == {"free"}
    assert out["topics_created"] == 1


def test_a_re_run_adds_nothing(dbpath):
    with _con(dbpath) as con:
        _entity(con, "p1", "Genesis", etype="product")
        _qualifying(con, "c1", "memory recall")
        con.commit()
    mig.migrate()
    before = {t: _count(dbpath, t) for t in ("topics", "topic_names", "topic_members")}
    with _con(dbpath) as con:
        version = con.execute("SELECT version FROM topic_meta").fetchone()
    out = mig.migrate()
    assert {t: _count(dbpath, t) for t in before} == before
    with _con(dbpath) as con:
        assert con.execute("SELECT version FROM topic_meta").fetchone() == version
    assert out["topics_created"] == 0 and out["members_added"] == 0


def test_verify_stays_true_when_a_concept_qualifies_after_the_cutoff(dbpath):
    now = datetime.now(UTC)
    claimed = now - timedelta(days=10)  # the runner's claim, before migrate() starts
    with _con(dbpath) as con:
        _qualifying(con, "c1", "memory recall")
        con.execute(
            "INSERT INTO data_migrations (id, name, status, started_at, updated_at)"
            " VALUES (?, ?, 'running', ?, ?)",
            (mig.MIGRATION_ID, "seed", claimed.isoformat(), OLD),
        )
        con.commit()
    mig.migrate()
    with _con(dbpath) as con:
        # The live server keeps writing: a concept whose memories all postdate the
        # claim qualifies by now, but not by the seed's cutoff.
        _entity(con, "late", "late arrival")
        _mentions(con, "late", [(now - timedelta(days=d)).isoformat() for d in (5, 4, 3, 3, 3)])
        con.commit()
    assert mig.verify() is True
    assert "late" not in _topics(dbpath)


def test_a_database_path_with_uri_characters_is_read_where_it_is_written(dbpath, monkeypatch):
    """The read-only connections encode the path, so `#` or `?` in it cannot open
    (or create) another file than the one the writer uses."""
    odd = dbpath.with_name("gen#e?sis.db")
    dbpath.rename(odd)
    monkeypatch.setattr(mig, "genesis_db_path", lambda: str(odd))
    with _con(odd) as con:
        _entity(con, "p1", "Genesis", etype="product")
        con.commit()
    out = mig.migrate()
    assert out["topics_created"] == 1
    assert mig.verify() is True
    assert sorted(p.name for p in odd.parent.iterdir() if p.suffix == ".db" or p.name == "gen") == [
        odd.name
    ]


def test_writes_commit_in_batches(dbpath, monkeypatch):
    monkeypatch.setattr(mig, "_BATCH", 2)
    with _con(dbpath) as con:
        for i in range(5):
            _entity(con, f"p{i}", f"Product {i}", etype="product")
        con.commit()
    out = mig.migrate()
    assert out["topics_created"] == 5 and out["commits"] == 3


def test_the_seed_pauses_after_each_batch_so_waiting_writers_get_the_lock(dbpath, monkeypatch):
    """SQLite's busy handler retries after sleeps of up to 100 ms; a seed that starts its
    next batch the moment it commits can starve a waiting server writer past its timeout."""
    monkeypatch.setattr(mig, "_BATCH", 2)
    pauses = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *a, **kw):
        pauses.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(mig.asyncio, "sleep", fake_sleep)
    with _con(dbpath) as con:
        for i in range(5):
            _entity(con, f"p{i}", f"Product {i}", etype="product")
        con.commit()
    out = mig.migrate()
    assert out["commits"] == 3
    assert len([d for d in pauses if d >= mig._PAUSE_S]) == 2  # after each mid-run commit
    assert mig._PAUSE_S > 0.1  # longer than the busy handler's longest retry sleep


def test_verify_waits_for_a_model_name_concept_the_seed_left_to_the_reconciler(dbpath, monkeypatch):
    """The seed leaves a concept spelled like a live model to the reconciler, and
    verify() counts it too: False until a reconcile has made it a member."""
    real = mig.topic_config.ensure_config_topics

    async def reconcile():
        async with aiosqlite.connect(dbpath) as db:
            return await real(db)

    asyncio.run(reconcile())  # model:claude is live before the seed reads its names
    with _con(dbpath) as con:
        _qualifying(con, "claude", "Claude")
        con.commit()

    async def boom(_db):
        raise RuntimeError("configuration unreadable")

    monkeypatch.setattr(mig.topic_config, "ensure_config_topics", boom)
    out = mig.migrate()
    assert out["left_for_configuration"] == 1 and out["topics_created"] == 0
    assert "claude" not in _topics(dbpath)
    assert mig.verify() is False
    assert asyncio.run(reconcile())["concepts_attached"] == 1
    assert mig.verify() is True


# ── Concepts are decided only from the roster as this run reads it ──────────
#
# A fresh database, so no stored model topic exists to decide from. Each way the
# first seed can fail to establish `model:claude` leaves the model-named concept
# a member of no topic and verify() False; once the roster reads, a reconcile
# attaches it to the model's topic and the replayed seed verifies.


def _overlay(tmp_path, name: str, text: str):
    user_dir = tmp_path / "user-config-isolated"
    user_dir.mkdir(exist_ok=True)
    (user_dir / name).write_text(text)
    return lambda: (user_dir / name).unlink()


def _reconcile(dbpath) -> dict:
    async def run():
        async with aiosqlite.connect(dbpath) as db:
            return await mig.topic_config.ensure_config_topics(db)

    return asyncio.run(run())


def _member_of(dbpath, entity_id: str) -> str | None:
    """The config_ref (or else the kind) of the entity's live topic, if it has one."""
    with _con(dbpath) as con:
        row = con.execute(
            "SELECT coalesce(t.config_ref, t.kind) FROM topic_members m"
            " JOIN topics t ON t.id = m.topic_id"
            " WHERE m.entity_id = ? AND m.retired_at IS NULL",
            (entity_id,),
        ).fetchone()
    return None if row is None else row[0]


def _roster_unparseable(tmp_path, monkeypatch):
    return _overlay(tmp_path, "cc_roster.local.yaml", "models: [unclosed\n")


def _reconcile_raises(tmp_path, monkeypatch):
    real = mig.topic_config.ensure_config_topics

    async def locked(_db):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(mig.topic_config, "ensure_config_topics", locked)
    return lambda: monkeypatch.setattr(mig.topic_config, "ensure_config_topics", real)


def _model_entry_skipped(tmp_path, monkeypatch):
    from genesis.db.crud import topics

    real = topics.add_topic

    async def add_topic(db, **kw):
        if kw.get("config_ref") == "model:claude":
            raise ValueError("model topic write refused")
        return await real(db, **kw)

    monkeypatch.setattr(topics, "add_topic", add_topic)
    return lambda: monkeypatch.setattr(topics, "add_topic", real)


# case: (how the first seed fails to establish model:claude, roster read this run?)
FIRST_SEED_FAILS = {
    "roster-unparseable": (_roster_unparseable, False),
    "reconcile-raises": (_reconcile_raises, True),
    "model-entry-skipped": (_model_entry_skipped, True),
}


@pytest.mark.parametrize("case", sorted(FIRST_SEED_FAILS))
def test_a_first_seed_that_cannot_place_a_model_concept_leaves_it_for_a_replay(
    dbpath, tmp_path, monkeypatch, case, caplog
):
    break_, roster_read = FIRST_SEED_FAILS[case]
    with _con(dbpath) as con:
        _entity(con, "p1", "Genesis", etype="product")
        _qualifying(con, "claude", "Claude")  # the shipped roster model `claude`
        _qualifying(con, "c1", "memory recall")
        con.commit()
    repair = break_(tmp_path, monkeypatch)

    with caplog.at_level(logging.WARNING, logger=mig.__name__):
        out = mig.migrate()
    held_back = [r for r in caplog.records if "concepts held back" in r.getMessage()]
    assert _member_of(dbpath, "claude") is None
    assert _member_of(dbpath, "p1") == "named"  # named things still seed
    if roster_read:
        assert out["left_for_configuration"] == 1 and out["deferred_roster_unread"] == 0
        assert _member_of(dbpath, "c1") == "concept"
    else:
        assert out["deferred_roster_unread"] == 2 and out["left_for_configuration"] == 0
        assert _member_of(dbpath, "c1") is None
    # the warning names the cause exactly when concepts were held back
    assert [r.getMessage() for r in held_back] == (
        []
        if roster_read
        else ["seed_topics: model roster unreadable; 2 concepts held back until a run can read it"]
    )
    assert mig.verify() is False

    repair()
    assert _reconcile(dbpath)["concepts_attached"] == 1
    mig.migrate()
    assert _member_of(dbpath, "claude") == "model:claude"
    assert _member_of(dbpath, "c1") == "concept"
    assert mig.verify() is True


def test_model_names_are_read_after_the_seeds_own_reconcile(dbpath, tmp_path, monkeypatch):
    """A roster edit landing after the reconcile read its files can only leave the
    concept for a later run; names read before the reconcile would seed it apart."""
    remove_null = _overlay(tmp_path, "cc_roster.local.yaml", "models:\n  claude: null\n")
    real = mig.topic_config.ensure_config_topics

    async def edit_lands_after(db):
        counts = await real(db)
        remove_null()  # `claude` is configured from here on
        return counts

    monkeypatch.setattr(mig.topic_config, "ensure_config_topics", edit_lands_after)
    with _con(dbpath) as con:
        _qualifying(con, "claude", "Claude")
        con.commit()
    out = mig.migrate()
    assert out["left_for_configuration"] == 1 and out["topics_created"] == 0
    assert _member_of(dbpath, "claude") is None
    assert mig.verify() is False
    monkeypatch.setattr(mig.topic_config, "ensure_config_topics", real)
    assert _reconcile(dbpath)["concepts_attached"] == 1
    assert _member_of(dbpath, "claude") == "model:claude"
    assert mig.verify() is True
