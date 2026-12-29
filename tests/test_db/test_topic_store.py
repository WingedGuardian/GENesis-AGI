"""Topic store: schema on both build paths, and the insert-only CRUD contract.

A fresh install builds the tables from ``db/schema/_tables.py``; an existing one
gets them from migration 20261213172626. Both must agree.
"""

from __future__ import annotations

import importlib
import sqlite3

import aiosqlite
import pytest

from genesis.db.crud import topics
from genesis.db.schema import create_all_tables

MIG = importlib.import_module("genesis.db.migrations.20261213172626_topic_store")
_NAMES = (
    "topics",
    "topic_names",
    "topic_members",
    "topic_lines",
    "topic_rejections",
    "topic_meta",
)


async def _shape(db) -> dict:
    shape = {}
    for name in _NAMES:
        info = await (await db.execute(f"PRAGMA table_info({name})")).fetchall()
        indexes = await (await db.execute(f"PRAGMA index_list({name})")).fetchall()
        shape[name] = ([tuple(r) for r in info], sorted(tuple(r)[1:] for r in indexes))
    cursor = await db.execute(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name IN (?, ?, ?, ?, ?, ?)", _NAMES
    )
    shape["sql"] = sorted(await cursor.fetchall())
    return shape


async def _version(db) -> int | None:
    row = await (await db.execute("SELECT version FROM topic_meta WHERE id = 1")).fetchone()
    return None if row is None else row[0]


@pytest.fixture
async def mdb():
    """A database built by the migration alone, foreign keys on."""
    async with aiosqlite.connect(":memory:") as conn:
        await conn.execute("PRAGMA foreign_keys=ON")
        await MIG.up(conn)
        await conn.commit()
        yield conn


async def test_the_migration_matches_a_fresh_install_and_is_idempotent():
    async with aiosqlite.connect(":memory:") as fresh, aiosqlite.connect(":memory:") as legacy:
        await create_all_tables(fresh)
        await MIG.up(legacy)
        await MIG.up(legacy)
        fresh_shape, legacy_shape = await _shape(fresh), await _shape(legacy)
        assert legacy_shape == fresh_shape
        assert all(fresh_shape[name][0] for name in _NAMES)
        assert len([i for i in fresh_shape["topic_names"][1] if i[2] == "c"]) == 2
        assert await _version(legacy) == 0
        await MIG.up(legacy)
        rows = await (await legacy.execute("SELECT COUNT(*) FROM topic_meta")).fetchone()
        assert rows[0] == 1


async def test_migration_runs_through_the_runner(tmp_path, monkeypatch):
    from genesis.db.migrations.runner import MigrationRunner

    # Keep the full replay away from the real home and secrets (as test_migrations_runner).
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SECRETS_PATH", str(tmp_path / "isolated-secrets.env"))
    monkeypatch.delenv("USER_TIMEZONE", raising=False)
    async with aiosqlite.connect(str(tmp_path / "runner.db")) as conn:
        results = await MigrationRunner(conn).run_pending()
        (mine,) = [r for r in results if r.id == "20261213172626"]
        assert mine.success, mine.error
        assert await _version(conn) == 0


async def test_source_class_and_meta_id_are_checked(mdb):
    topic_id = (await topics.add_topic(mdb, display_name="Genesis", kind="named")).id
    with pytest.raises(sqlite3.IntegrityError):
        await mdb.execute(
            "INSERT INTO topic_names (name, topic_id, source_class, created_at) "
            "VALUES ('genesis', ?, 'guess', 'now')",
            (topic_id,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        await mdb.execute("INSERT INTO topic_meta (id, version) VALUES (2, 0)")


@pytest.mark.parametrize(
    ("call", "kwargs"),
    [
        ("add_topic", {"display_name": "X", "kind": "thing"}),
        ("add_name", {"name": "x", "source_class": "guess"}),
        ("add_name", {"name": "x", "source_class": "config", "generic_set_by": "job"}),
        ("add_member", {"entity_id": "e1", "status": "maybe"}),
        ("add_line", {"kind": "summary", "text": "t", "source_class": "inferred"}),
        ("add_line", {"kind": "what", "text": "t", "source_class": "guess"}),
    ],
)
async def test_unknown_vocabulary_is_refused(mdb, call, kwargs):
    if call != "add_topic":
        made = await topics.add_topic(mdb, display_name="X", kind="named")
        kwargs = {"topic_id": made.id, **kwargs}
    before = await _version(mdb)
    with pytest.raises(ValueError):
        await getattr(topics, call)(mdb, **kwargs)
    assert await _version(mdb) == before


async def test_a_name_is_stored_normalised_and_one_live_row_per_sense(mdb):
    topic_id = (await topics.add_topic(mdb, display_name="PR 1", kind="concept")).id
    first = await topics.add_name(mdb, topic_id=topic_id, name="PR\u202f1", source_class="inferred")
    again = await topics.add_name(mdb, topic_id=topic_id, name="pr 1", source_class="inferred")
    assert first.created and not again.created and first.id == again.id
    rows = await (await mdb.execute("SELECT name FROM topic_names")).fetchall()
    assert rows == [("pr 1",)]
    for empty in ("()", "#1379", "12 34"):
        with pytest.raises(ValueError):
            await topics.add_name(mdb, topic_id=topic_id, name=empty, source_class="inferred")


async def test_a_found_sense_reports_it_was_not_created_and_keeps_its_class(mdb):
    """An insert-or-get that finds a different row says so; the caller decides."""
    topic_id = (await topics.add_topic(mdb, display_name="claude", kind="concept")).id
    await topics.add_name(mdb, topic_id=topic_id, name="claude", source_class="inferred")
    found = await topics.add_name(
        mdb, topic_id=topic_id, name="claude", source_class="config", generic_set_by="config"
    )
    assert not found.created
    row = await (
        await mdb.execute(
            "SELECT source_class, generic_set_by FROM topic_names WHERE id = ?", (found.id,)
        )
    ).fetchone()
    assert row == ("inferred", None)


async def test_one_name_may_carry_several_topics(mdb):
    a = (await topics.add_topic(mdb, display_name="main", kind="concept")).id
    b = (await topics.add_topic(mdb, display_name="main", kind="named")).id
    await topics.add_name(mdb, topic_id=a, name="main", source_class="inferred")
    await topics.add_name(mdb, topic_id=b, name="main", source_class="config")
    count = await (await mdb.execute("SELECT COUNT(*) FROM topic_names")).fetchone()
    assert count[0] == 2


async def test_a_retired_name_can_be_added_again(mdb):
    topic_id = (await topics.add_topic(mdb, display_name="cc", kind="concept")).id
    old = await topics.add_name(mdb, topic_id=topic_id, name="cc", source_class="inferred")
    await mdb.execute("UPDATE topic_names SET retired_at = 'then' WHERE id = ?", (old.id,))
    new = await topics.add_name(mdb, topic_id=topic_id, name="cc", source_class="owner")
    assert new.created and new.id != old.id


async def test_an_entity_is_live_in_one_topic_only(mdb):
    a = (await topics.add_topic(mdb, display_name="A", kind="named")).id
    b = (await topics.add_topic(mdb, display_name="B", kind="named")).id
    first = await topics.add_member(mdb, topic_id=a, entity_id="e1", status="member")
    again = await topics.add_member(mdb, topic_id=a, entity_id="e1", status="pending")
    assert first.created and not again.created and again.id == first.id
    with pytest.raises(sqlite3.IntegrityError):
        await topics.add_member(mdb, topic_id=b, entity_id="e1", status="member")
    await mdb.execute("UPDATE topic_members SET retired_at = 'then' WHERE id = ?", (first.id,))
    moved = await topics.add_member(mdb, topic_id=b, entity_id="e1", status="pending")
    assert moved.created and moved.id != first.id


async def test_a_config_topic_is_got_by_its_config_ref(mdb):
    first = await topics.add_topic(
        mdb, display_name="secondary", kind="named", config_ref="peer:secondary"
    )
    again = await topics.add_topic(
        mdb, display_name="secondary", kind="named", config_ref="peer:secondary"
    )
    assert first.created and not again.created and first.id == again.id
    assert len(first.id) == 32
    int(first.id, 16)
    plain = await topics.add_topic(mdb, display_name="secondary", kind="named")
    assert plain.id != first.id


async def test_a_retired_config_topic_can_be_added_again(mdb):
    first = await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")
    await mdb.execute("UPDATE topics SET retired_at = 'then' WHERE id = ?", (first.id,))
    again = await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")
    assert again.created and again.id != first.id


async def test_each_write_call_bumps_the_version_once_and_a_get_none(mdb):
    assert await _version(mdb) == 0
    topic_id = (
        await topics.add_topic(mdb, display_name="X", kind="named", config_ref="model:x")
    ).id
    assert await _version(mdb) == 1
    await topics.add_topic(mdb, display_name="X", kind="named", config_ref="model:x")
    assert await _version(mdb) == 1
    await topics.add_name(mdb, topic_id=topic_id, name="x", source_class="config")
    assert await _version(mdb) == 2
    await topics.add_name(mdb, topic_id=topic_id, name="X", source_class="config")
    assert await _version(mdb) == 2
    await topics.add_member(mdb, topic_id=topic_id, entity_id="e1", status="member")
    assert await _version(mdb) == 3
    await topics.add_line(
        mdb,
        topic_id=topic_id,
        kind="fact",
        text="a fact",
        source_class="inferred",
        cited_memory_ids=["m1", "m2"],
    )
    assert await _version(mdb) == 4
    assert await topics.bump_version(mdb) == 5


async def test_a_found_row_leaves_no_transaction_open(mdb):
    """A no-op ``INSERT ... ON CONFLICT DO NOTHING`` still opens a write transaction;
    with the default ``_commit`` a found call must end it, or the writer lock is held."""
    made = await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")
    await topics.add_name(mdb, topic_id=made.id, name="x", source_class="config")
    assert not mdb.in_transaction
    found_topic = await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")
    assert not found_topic.created
    assert not mdb.in_transaction
    found_name = await topics.add_name(mdb, topic_id=made.id, name="x", source_class="config")
    assert not found_name.created
    assert not mdb.in_transaction
    found_member_first = await topics.add_member(
        mdb, topic_id=made.id, entity_id="e1", status="member"
    )
    found_member = await topics.add_member(mdb, topic_id=made.id, entity_id="e1", status="member")
    assert found_member_first.created and not found_member.created
    assert not mdb.in_transaction


async def test_a_refused_insert_leaves_no_transaction_open(mdb):
    """A constraint refusal raises, and with the default ``_commit`` the transaction
    the driver opened for the INSERT is ended, not left holding the write lock."""
    await mdb.execute("PRAGMA foreign_keys = ON")
    a = (await topics.add_topic(mdb, display_name="A", kind="named")).id
    b = (await topics.add_topic(mdb, display_name="B", kind="named")).id
    await topics.add_member(mdb, topic_id=a, entity_id="e1", status="member")
    with pytest.raises(sqlite3.IntegrityError):
        await topics.add_member(mdb, topic_id=b, entity_id="e1", status="member")
    assert not mdb.in_transaction
    missing = "0" * 32
    refused = [
        topics.add_name(mdb, topic_id=missing, name="x", source_class="inferred"),
        topics.add_member(mdb, topic_id=missing, entity_id="e2", status="member"),
        topics.add_line(mdb, topic_id=missing, kind="what", text="t", source_class="inferred"),
    ]
    for call in refused:
        with pytest.raises(sqlite3.IntegrityError):
            await call
        assert not mdb.in_transaction


async def test_retiring_what_is_not_live_leaves_no_transaction_open(mdb):
    """An UPDATE that matches nothing still opens a write transaction; a retire
    that finds nothing live must end it, and inside a caller's batch must not."""
    made = (await topics.add_topic(mdb, display_name="x", kind="named")).id
    name_id = (await topics.add_name(mdb, topic_id=made, name="x", source_class="config")).id
    assert await topics.retire_name(mdb, name_id)
    assert await topics.retire_topic(mdb, made)
    assert not mdb.in_transaction
    assert not await topics.retire_name(mdb, name_id)
    assert not mdb.in_transaction
    assert not await topics.retire_topic(mdb, made)
    assert not mdb.in_transaction
    await topics.add_topic(mdb, display_name="y", kind="named", _commit=False)
    assert not await topics.retire_topic(mdb, made, _commit=False)
    assert not await topics.retire_name(mdb, name_id, _commit=False)
    assert mdb.in_transaction
    await mdb.rollback()


async def test_a_retire_carries_its_class_guard_in_the_statement(mdb):
    """A caller that read "this is configuration's row" retires only while it still is."""
    made = (await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")).id
    plain = (await topics.add_topic(mdb, display_name="y", kind="named")).id
    inferred = (await topics.add_name(mdb, topic_id=made, name="x", source_class="inferred")).id
    assert not await topics.retire_name(mdb, inferred, source_class="config")
    assert not await topics.retire_topic(mdb, plain, config_ref="model:y")
    assert not await topics.retire_topic(mdb, made, config_ref="model:other")
    assert not mdb.in_transaction
    live = await (
        await mdb.execute(
            "SELECT (SELECT COUNT(*) FROM topics WHERE retired_at IS NULL),"
            " (SELECT COUNT(*) FROM topic_names WHERE retired_at IS NULL)"
        )
    ).fetchone()
    assert live == (2, 1)
    assert await topics.retire_topic(mdb, made, config_ref="model:x")


async def test_a_retired_config_topic_is_restored_with_its_id(mdb):
    first = (await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")).id
    assert await topics.retire_topic(mdb, first, config_ref="model:x")
    version = await _version(mdb)
    assert await topics.restore_topic(mdb, config_ref="model:x") == first
    assert await _version(mdb) == version + 1
    assert not mdb.in_transaction
    again = await topics.add_topic(mdb, display_name="x", kind="named", config_ref="model:x")
    assert again == (first, False)
    # Nothing to restore while a live topic holds the ref, or when none ever did.
    assert await topics.restore_topic(mdb, config_ref="model:x") is None
    assert await topics.restore_topic(mdb, config_ref="model:never") is None
    assert await _version(mdb) == version + 1
    assert not mdb.in_transaction


async def test_the_newest_retired_config_topic_is_the_one_restored(mdb):
    ids = []
    for stamp in ("2026-01-01", "2026-03-01", "2026-02-01"):
        made = (await topics.add_topic(mdb, display_name="x", kind="named", config_ref="m:x")).id
        await mdb.execute("UPDATE topics SET retired_at = ? WHERE id = ?", (stamp, made))
        await mdb.commit()
        ids.append(made)
    assert await topics.restore_topic(mdb, config_ref="m:x") == ids[1]


async def test_a_config_name_follows_its_listing_and_nothing_else_is_touched(mdb):
    made = (await topics.add_topic(mdb, display_name="x", kind="named")).id
    cfg = (await topics.add_name(mdb, topic_id=made, name="x", source_class="config")).id
    inf = (await topics.add_name(mdb, topic_id=made, name="y", source_class="inferred")).id
    await mdb.execute("UPDATE topic_names SET generic = 1")
    await mdb.commit()
    before = await _version(mdb)
    assert await topics.set_config_name_generic_by(mdb, cfg, "config")
    assert not mdb.in_transaction and await _version(mdb) == before + 1
    rows = dict(
        await (
            await mdb.execute(
                "SELECT id, generic || '/' || IFNULL(generic_set_by, '') FROM topic_names"
            )
        ).fetchall()
    )
    assert rows == {cfg: "0/config", inf: "1/"}
    # Already in that state: no write, no bump, no open transaction.
    assert not await topics.set_config_name_generic_by(mdb, cfg, "config")
    assert not mdb.in_transaction and await _version(mdb) == before + 1
    # Never touches a name of another class.
    assert not await topics.set_config_name_generic_by(mdb, inf, "config")
    assert not mdb.in_transaction
    assert await topics.set_config_name_generic_by(mdb, cfg, None)


async def test_config_never_overrides_a_higher_ranked_or_job_set_flag_it_did_not_set(mdb):
    """Listing takes over an unset or job-set flag, never an owner one; unlisting
    releases only the protection configuration itself applied (spec D-3 rank)."""
    made = (await topics.add_topic(mdb, display_name="x", kind="named")).id
    ids = {}
    for name in ("own", "job"):
        ids[name] = (await topics.add_name(mdb, topic_id=made, name=name, source_class="config")).id
    await mdb.execute(
        "UPDATE topic_names SET generic = 1, generic_set_by = 'owner' WHERE id = ?", (ids["own"],)
    )
    await mdb.execute(
        "UPDATE topic_names SET generic = 1, generic_set_by = 'inferred' WHERE id = ?",
        (ids["job"],),
    )
    await mdb.commit()

    async def state(name):
        return tuple(
            await (
                await mdb.execute(
                    "SELECT generic, generic_set_by FROM topic_names WHERE id = ?", (ids[name],)
                )
            ).fetchone()
        )

    assert not await topics.set_config_name_generic_by(mdb, ids["own"], "config")
    assert not await topics.set_config_name_generic_by(mdb, ids["own"], None)
    assert await state("own") == (1, "owner")
    assert not await topics.set_config_name_generic_by(mdb, ids["job"], None)
    assert await state("job") == (1, "inferred")
    assert await topics.set_config_name_generic_by(mdb, ids["job"], "config")
    assert await state("job") == (0, "config")
    assert not mdb.in_transaction


async def test_uncommitted_writes_batch_under_the_callers_commit(mdb):
    topic_id = (
        await topics.add_topic(
            mdb, display_name="X", kind="named", config_ref="model:x", _commit=False
        )
    ).id
    await topics.add_name(mdb, topic_id=topic_id, name="x", source_class="inferred", _commit=False)
    await topics.add_member(mdb, topic_id=topic_id, entity_id="e1", status="member", _commit=False)
    # A found call and a refused call inside the caller's batch must not end it.
    found = await topics.add_topic(
        mdb, display_name="X", kind="named", config_ref="model:x", _commit=False
    )
    assert not found.created
    assert mdb.in_transaction
    other = (await topics.add_topic(mdb, display_name="Y", kind="named", _commit=False)).id
    with pytest.raises(sqlite3.IntegrityError):
        await topics.add_member(mdb, topic_id=other, entity_id="e1", status="member", _commit=False)
    assert mdb.in_transaction
    await mdb.rollback()
    assert await _version(mdb) == 0
    count = await (await mdb.execute("SELECT COUNT(*) FROM topics")).fetchone()
    assert count[0] == 0


async def test_the_version_upsert_works_without_the_migration_row(db):
    """A database built by create_all_tables alone has no topic_meta row."""
    assert await _version(db) is None
    await topics.add_topic(db, display_name="X", kind="named")
    assert await _version(db) == 1
    assert await topics.bump_version(db) == 2
