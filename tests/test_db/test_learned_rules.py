"""learned_rules: schema on both build paths, and the CRUD contract.

A fresh install builds the tables from ``db/schema/_tables.py``; an existing one
gets them from migration 20261205035335. Both must agree.
"""

from __future__ import annotations

import importlib
import json

import aiosqlite
import pytest

from genesis.db.crud import learned_rules as lr
from genesis.db.schema._tables import INDEXES, TABLES

MIG = importlib.import_module("genesis.db.migrations.20261205035335_learned_rules")
_NAMES = ("learned_rules", "learned_rule_evidence", "learned_rules_history")


async def _schema(db) -> dict:
    cursor = await db.execute(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name IN (?, ?, ?)", _NAMES
    )
    return dict(await cursor.fetchall())


async def test_fresh_install_ddl_and_migration_are_the_same_schema(tmp_path):
    async with aiosqlite.connect(str(tmp_path / "fresh.db")) as fresh:
        for name in _NAMES:
            await fresh.execute(TABLES[name])
        for ddl in INDEXES:
            if "learned_rule" in ddl:
                await fresh.execute(ddl)
        fresh_schema = await _schema(fresh)
    async with aiosqlite.connect(str(tmp_path / "migrated.db")) as migrated:
        await MIG.up(migrated)
        await MIG.up(migrated)  # idempotent
        migrated_schema = await _schema(migrated)
    assert fresh_schema == migrated_schema
    assert set(_NAMES) <= set(fresh_schema)
    # tables, indexes, and the autoindexes of the TEXT primary key and the UNIQUE key
    assert len(fresh_schema) == 3 + 3 + 2


async def test_create_all_tables_includes_them(db):
    cursor = await db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?, ?)", _NAMES
    )
    assert {row[0] for row in await cursor.fetchall()} == set(_NAMES)


async def test_migration_applies_to_an_existing_database(db):
    """An install whose tables came from create_all_tables: the migration is a no-op."""
    before = await _schema(db)
    await MIG.up(db)
    await db.commit()
    assert await _schema(db) == before


async def test_migration_runs_through_the_runner(tmp_path, monkeypatch):
    from genesis.db.migrations.runner import MigrationRunner

    # Keep the full replay away from the real home and secrets (as test_migrations_runner).
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SECRETS_PATH", str(tmp_path / "isolated-secrets.env"))
    monkeypatch.delenv("USER_TIMEZONE", raising=False)
    async with aiosqlite.connect(str(tmp_path / "runner.db")) as conn:
        results = await MigrationRunner(conn).run_pending()
        (mine,) = [r for r in results if r.id == "20261205035335"]
        assert mine.success, mine.error
        cursor = await conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?, ?)", _NAMES
        )
        assert len(await cursor.fetchall()) == 3


async def test_scope_and_status_are_checked(db):
    with pytest.raises(aiosqlite.IntegrityError):
        await db.execute(
            "INSERT INTO learned_rules (id, scope, rule, created_at, updated_at) "
            "VALUES ('x', 'project', 'r', 't', 't')"
        )


async def _owned(path, busy_ms=5000) -> aiosqlite.Connection:
    """An owned connection as get_raw_db opens one: WAL, busy_timeout, Row."""
    conn = await aiosqlite.connect(str(path))
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    return conn


@pytest.fixture
async def raw(tmp_path):
    """An owned file connection with every table created (writers refuse the shared one)."""
    from genesis.db.schema import create_all_tables

    conn = await _owned(tmp_path / "owned.db")
    await create_all_tables(conn)
    await conn.commit()
    try:
        yield conn
    finally:
        await conn.close()


async def test_writers_refuse_the_shared_connection(db):
    with pytest.raises(TypeError, match="get_raw_db"):
        await lr.add_rule(
            db,
            scope="global",
            rule="R.",
            source="claude_code",
            session_id="s",
            locator="1",
            words="w",
        )
    assert not db.in_transaction
    assert await lr.list_active(db, "global") == []  # reads take either connection


async def _add(raw, rule="Always run the targeted test file.", scope="global", **kw):
    fields = {
        "source": "claude_code",
        "session_id": "s1",
        "locator": "10",
        "words": "always run the targeted test file, not the suite",
    }
    fields.update(kw)
    return await lr.add_rule(raw, scope=scope, rule=rule, **fields)


async def test_add_rule_stores_rule_evidence_and_history(raw):
    rule_id = await _add(raw, rule="  Always  run the\ntargeted test file. ")
    row = await lr.get(raw, rule_id)
    assert row["rule"] == "Always run the targeted test file."  # one line, case kept
    assert (row["scope"], row["status"], row["version"]) == ("global", "active", 1)
    (ev,) = await lr.evidence(raw, rule_id)
    assert (ev["kind"], ev["source"], ev["locator"]) == ("capture", "claude_code", "10")
    (hist,) = await lr.history(raw, rule_id)
    assert (hist["op"], hist["cause"], hist["before"]) == ("add", "capture", None)
    assert json.loads(hist["after"])["rule"] == row["rule"]
    (active,) = await lr.list_active(raw, "global")
    assert active["source"] == "claude_code"
    assert await lr.list_active(raw, "dev") == []


@pytest.mark.parametrize(
    "kw",
    [
        {"scope": "project"},
        {"source": "telegram"},
        {"words": "x" * 251},
        {"words": "  "},
        {"rule": " ".join(["word"] * 31)},
        {"rule": "   "},
        {"cause": "owner_undo_typo"},
    ],
)
async def test_add_rule_rejects_bad_input(raw, kw):
    with pytest.raises(ValueError):
        await _add(raw, **kw)


@pytest.mark.parametrize(
    "rule",
    [
        "# Learned from the owner's corrections",
        "Run the tests.\n## Another heading",
        "Hide this <!-- note --> from the owner.",
        "_[A note like the resolver's own.]_",
        "Run the tests. [genesis_chat; 2026-12-01; abc123]",
        "Do it [a;b;c] always.",
    ],
)
async def test_add_rule_refuses_text_that_imitates_the_file(raw, rule):
    with pytest.raises(ValueError, match="file structure"):
        await _add(raw, rule=rule)
    assert await lr.list_active(raw, "global") == []


async def test_add_rule_keeps_ordinary_brackets_and_semicolons(raw):
    assert await _add(raw, rule="Use [brackets] freely; semicolons too; fine.")


async def test_add_rule_refuses_an_active_duplicate(raw):
    assert await _add(raw)
    assert await _add(raw, rule="Always run the targeted   test file.", locator="11") is None
    assert len(await lr.list_active(raw, "global")) == 1
    assert await _add(raw, scope="dev", locator="12")  # another scope is another layer


async def test_add_rule_from_an_already_captured_line_stores_nothing(raw):
    assert await _add(raw)
    # A re-read transcript line is the same capture, whatever rule text it yields.
    assert await _add(raw, rule="Run only the targeted test file.") is None
    assert len(await lr.list_active(raw, "global")) == 1


async def test_evidence_is_idempotent_on_its_key(raw):
    rule_id = await _add(raw)
    args = {"source": "claude_code", "session_id": "s2", "locator": "5", "words": "again"}
    assert await lr.add_evidence(raw, rule_id, kind="restatement", **args)
    assert not await lr.add_evidence(raw, rule_id, kind="restatement", **args)
    assert await lr.add_evidence(raw, rule_id, kind="restatement", **{**args, "locator": "6"})
    assert len(await lr.evidence(raw, rule_id)) == 3
    assert (await lr.get(raw, rule_id))["version"] == 1  # evidence is not a rule change
    with pytest.raises(ValueError):
        await lr.add_evidence(raw, rule_id, kind="restate", **args)


async def test_one_owner_line_is_never_both_capture_and_restatement(raw):
    """The repeat metric counts restatements from this table, so the line that
    captured a rule can never also count as its own restatement."""
    rule_id = await _add(raw)
    ev = (await lr.evidence(raw, rule_id))[0]
    args = {"source": ev["source"], "session_id": ev["session_id"], "locator": ev["locator"]}
    assert not await lr.add_evidence(raw, rule_id, kind="restatement", words="again", **args)
    assert await lr.count_restatements(raw, rule_id, since="2000-01-01") == 0


async def test_add_rule_from_a_line_recorded_as_a_restatement_is_a_quiet_no_op(raw):
    rule_id = await _add(raw)
    args = {"source": "claude_code", "session_id": "s9", "locator": "3"}
    assert await lr.add_evidence(raw, rule_id, kind="restatement", words="again", **args)
    assert await _add(raw, rule="Never page me on Sunday.", **args) is None
    assert len(await lr.list_active(raw, "global")) == 1


async def test_count_restatements_since(raw):
    rule_id = await _add(raw)
    for line in ("1", "2"):
        await lr.add_evidence(
            raw,
            rule_id,
            source="genesis_chat",
            session_id="c",
            locator=line,
            words="again",
            kind="restatement",
        )
    assert await lr.count_restatements(raw, rule_id, "2000-01-01") == 2
    assert await lr.count_restatements(raw, rule_id, "2999-01-01") == 0


async def test_owner_retire_always_applies_and_blocks_the_text(raw):
    rule_id = await _add(raw)
    assert await lr.retire(raw, rule_id, by="owner", reason="wrong", expected_version=99)
    row = await lr.get(raw, rule_id)
    assert (row["status"], row["retired_by"], row["version"]) == ("retired", "owner", 2)
    assert await lr.is_blocked(raw, "global", "Always run the  targeted test file.")
    assert not await lr.is_blocked(raw, "global", "always run the targeted test file.")  # case kept
    assert not await lr.is_blocked(raw, "dev", "Always run the targeted test file.")
    assert await _add(raw, locator="12") is None  # blocked from re-adding
    hist = await lr.history(raw, rule_id)
    assert [h["cause"] for h in hist] == ["capture", "owner_undo"]
    assert json.loads(hist[-1]["before"])["status"] == "active"


async def test_consolidate_needs_the_version_it_read(raw):
    rule_id = await _add(raw)
    with pytest.raises(ValueError):
        await lr.retire(raw, rule_id, by="consolidate", reason="redundant")
    assert not await lr.retire(raw, rule_id, by="consolidate", reason="r", expected_version=2)
    assert (await lr.get(raw, rule_id))["status"] == "active"
    assert await lr.retire(
        raw, rule_id, by="consolidate", reason="r", run_id="run1", expected_version=1
    )
    row = await lr.get(raw, rule_id)
    assert (row["retired_by"], row["version"]) == ("consolidate", 2)
    assert not await lr.is_blocked(raw, "global", row["rule"])  # only owner retires block
    assert (await lr.history(raw, rule_id))[-1]["run_id"] == "run1"


async def test_consolidate_never_overwrites_an_owner_decision(raw):
    rule_id = await _add(raw)
    await lr.retire(raw, rule_id, by="consolidate", reason="r", expected_version=1)
    assert await lr.restore(raw, rule_id, by="owner")
    row = await lr.get(raw, rule_id)
    assert (row["status"], row["version"], row["retired_by"]) == ("active", 3, None)
    # Even at the current version, the owner's restore stands.
    assert not await lr.retire(raw, rule_id, by="consolidate", reason="r", expected_version=3)
    assert (await lr.get(raw, rule_id))["status"] == "active"
    with pytest.raises(ValueError):
        await lr.retire(raw, rule_id, by="nobody", reason="r")


async def test_restore_retires_an_active_duplicate(raw):
    old = await _add(raw)
    await lr.retire(raw, old, by="consolidate", reason="r", expected_version=1)
    new = await _add(raw, locator="20")
    assert new and new != old
    assert await lr.restore(raw, old)
    assert [r["id"] for r in await lr.list_active(raw, "global")] == [old]
    assert (await lr.get(raw, new))["retired_reason"] == f"duplicate of restored {old}"


async def test_retire_and_restore_noop_on_wrong_state(raw):
    rule_id = await _add(raw)
    assert not await lr.restore(raw, rule_id)  # already active
    assert not await lr.retire(raw, "missing", by="owner", reason="r")
    await lr.retire(raw, rule_id, by="owner", reason="r")
    assert not await lr.retire(raw, rule_id, by="owner", reason="again")
    assert len(await lr.history(raw, rule_id)) == 2


async def test_consolidation_restore_never_revives_owner_blocked_text(raw):
    """Consolidation retires A, a capture adds B with the same text, the owner
    retires B: the text is blocked, so restoring A must not bring it back."""
    a = await _add(raw)
    assert await lr.retire(raw, a, by="consolidate", reason="redundant", expected_version=1)
    b = await _add(raw, session_id="s2", locator="20")
    assert b and b != a
    assert await lr.retire(raw, b, by="owner", reason="wrong")
    assert not await lr.restore(raw, a, by="consolidate", expected_version=2)
    assert (await lr.get(raw, a))["status"] == "retired"
    assert await lr.list_active(raw, "global") == []


async def test_consolidation_restore_never_makes_text_active_twice(raw):
    a = await _add(raw)
    assert await lr.retire(raw, a, by="consolidate", reason="redundant", expected_version=1)
    b = await _add(raw, session_id="s2", locator="20")
    assert not await lr.restore(raw, a, by="consolidate", expected_version=2)
    assert [r["id"] for r in await lr.list_active(raw, "global")] == [b]


async def test_consolidation_restore_applies_when_the_text_is_free(raw):
    a = await _add(raw)
    assert await lr.retire(raw, a, by="consolidate", reason="redundant", expected_version=1)
    assert await lr.restore(raw, a, by="consolidate", expected_version=2)
    assert (await lr.get(raw, a))["status"] == "active"


async def test_owner_retire_takes_over_a_consolidation_retire(raw):
    rule_id = await _add(raw)
    await lr.retire(raw, rule_id, by="consolidate", reason="redundant", expected_version=1)
    assert not await lr.is_blocked(raw, "global", "Always run the targeted test file.")
    assert await lr.retire(raw, rule_id, by="owner", reason="wrong")
    row = await lr.get(raw, rule_id)
    assert (row["status"], row["retired_by"], row["version"]) == ("retired", "owner", 3)
    assert await lr.is_blocked(raw, "global", "Always run the targeted test file.")
    assert not await lr.retire(raw, rule_id, by="consolidate", reason="r", expected_version=3)


async def test_writes_refuse_an_open_transaction_and_leave_it_alone(raw):
    rule_id = await _add(raw)
    await raw.execute("BEGIN IMMEDIATE")
    await raw.execute("UPDATE learned_rules SET rule = 'caller' WHERE id = ?", (rule_id,))
    with pytest.raises(RuntimeError):
        await lr.retire(raw, rule_id, by="owner", reason="r")
    assert raw.in_transaction  # the caller's transaction was neither committed nor rolled back
    assert (await lr.get(raw, rule_id))["rule"] == "caller"
    await raw.rollback()
    assert (await lr.get(raw, rule_id))["status"] == "active"


async def test_apply_functions_need_a_transaction(raw):
    with pytest.raises(RuntimeError):
        await lr.apply_retire(raw, "x", by="owner", reason="r")


async def test_a_failed_operation_rolls_back_all_of_it(raw, monkeypatch):
    rule_id = await _add(raw)

    async def broken_history(*args, **kw):
        raise RuntimeError("history write failed")

    monkeypatch.setattr(lr, "_history", broken_history)
    with pytest.raises(RuntimeError, match="history"):
        await lr.retire(raw, rule_id, by="owner", reason="r")
    assert not raw.in_transaction
    row = await lr.get(raw, rule_id)
    assert (row["status"], row["version"]) == ("active", 1)  # no rule change without history


async def test_caller_owned_transaction_batches_operations(raw):
    a = await _add(raw)
    b = await _add(raw, rule="Use the venv.", locator="11")
    with pytest.raises(ValueError):
        async with lr.transaction(raw):
            assert await lr.apply_retire(raw, a, by="consolidate", reason="m", expected_version=1)
            await lr.apply_retire(raw, b, by="consolidate", reason="m")  # no version: refused
    assert {r["id"] for r in await lr.list_active(raw, "global")} == {a, b}  # all or nothing
    async with lr.transaction(raw):
        await lr.apply_retire(raw, a, by="consolidate", reason="m", expected_version=1, run_id="r")
        await lr.apply_retire(raw, b, by="consolidate", reason="m", expected_version=1, run_id="r")
    assert await lr.list_active(raw, "global") == []


async def test_a_peer_commit_between_read_and_write_does_not_fail_the_add(raw, tmp_path):
    """BEGIN IMMEDIATE takes the writer before the dedup reads, so a peer that
    tries to commit in between waits (and here gives up) instead of making our
    write fail. With a deferred BEGIN the peer commits after our read, and our
    first write fails at once (SQLITE_BUSY_SNAPSHOT; busy_timeout is not
    consulted), which this test catches (zero_drop's measured failure)."""
    await raw.execute("CREATE TABLE _peer (x INTEGER)")
    await raw.commit()
    peer = await _owned(tmp_path / "owned.db", busy_ms=100)
    outcome = {}
    real_execute = raw.execute

    async def peer_commits_after_the_first_read(sql, *args, **kw):
        result = await real_execute(sql, *args, **kw)
        if not outcome and sql.lstrip().startswith("SELECT"):
            try:
                await peer.execute("INSERT INTO _peer VALUES (1)")
                await peer.commit()
                outcome["peer"] = "committed"
            except aiosqlite.OperationalError:
                outcome["peer"] = "refused"
                await peer.rollback()
        return result

    raw.execute = peer_commits_after_the_first_read
    try:
        rule_id = await _add(raw)
    finally:
        raw.execute = real_execute
        await peer.close()
    assert outcome == {"peer": "refused"}  # the writer slot was ours before the read
    assert rule_id and not raw.in_transaction


async def test_a_held_writer_fails_the_transaction_at_begin_before_any_read(raw, tmp_path):
    peer = await _owned(tmp_path / "owned.db")
    await raw.execute("PRAGMA busy_timeout=50")
    seen = []
    real_execute = raw.execute

    async def recording(sql, *args, **kw):
        seen.append(sql.split()[0].upper())
        return await real_execute(sql, *args, **kw)

    await peer.execute("BEGIN IMMEDIATE")
    raw.execute = recording
    try:
        with pytest.raises(aiosqlite.OperationalError, match="locked"):
            await _add(raw)
    finally:
        raw.execute = real_execute
        await peer.rollback()
        await peer.close()
    assert seen == ["BEGIN"]  # nothing read or written before the lock was refused
    assert not raw.in_transaction
    assert await _add(raw)  # the connection is clean for a retry


async def test_apply_refuses_a_transaction_it_did_not_open(raw):
    await raw.execute("BEGIN")  # a deferred transaction someone else opened
    with pytest.raises(RuntimeError, match="transaction"):
        await lr.apply_retire(raw, "x", by="owner", reason="r")
    await raw.rollback()
