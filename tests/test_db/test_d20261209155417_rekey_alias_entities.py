"""Entities keyed under the old alias rule move to today's key (prose-only aliases)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import aiosqlite
import pytest

import genesis.db.data_migrations.d20261209155417_rekey_alias_entities as mig
from genesis.db.data_migrations._util import MigrationDependencyUnavailable
from genesis.db.schema._migrations import create_all_tables
from genesis.memory import entity_resolution

NOW = "2026-12-01T00:00:00+00:00"
ALIASES = {"CC": "Claude Code", "claude-code": "Claude Code"}


@pytest.fixture
def dbpath(tmp_path, monkeypatch):
    path = tmp_path / "genesis.db"

    async def _build():
        async with aiosqlite.connect(path) as db:
            await create_all_tables(db)
            await db.commit()

    asyncio.run(_build())
    monkeypatch.setattr(mig, "genesis_db_path", lambda: str(path))
    monkeypatch.setattr(entity_resolution, "load_aliases", lambda: dict(ALIASES))
    # No alias file at this path: the migration uses the shipped seed (CC, claude-code).
    monkeypatch.setattr(entity_resolution, "_ALIAS_PATH", tmp_path / "entity_aliases.yaml")
    return path


def _entity(con, eid, name, norm_name, etype="concept", status="active", merged_into=None):
    con.execute(
        "INSERT INTO entities (entity_id, name, norm_name, entity_type, status, merged_into,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (eid, name, norm_name, etype, status, merged_into, NOW, NOW),
    )


def _proposal(con, pid, a, b, na, nb):
    con.execute(
        "INSERT INTO entity_adjudications (id, pair_key, entity_a, entity_b, verdict,"
        " norm_a, norm_b, created_at) VALUES (?, ?, ?, ?, 'proposed_merge', ?, ?, ?)",
        (pid, f"{a}|{b}", a, b, na, nb, NOW),
    )


def _keys(path):
    with closing(sqlite3.connect(path)) as con:
        return dict(con.execute("SELECT entity_id, norm_name FROM entities"))


def _snapshots(path):
    with closing(sqlite3.connect(path)) as con:
        return {
            r[0]: r[1:] for r in con.execute("SELECT id, norm_a, norm_b FROM entity_adjudications")
        }


def test_moves_only_keys_the_old_rule_made_and_their_proposals(dbpath):
    with closing(sqlite3.connect(dbpath)) as con:
        # the old rule rewrote an identifier; today's key keeps it literal
        _entity(con, "quota", "cc:quota_exhausted", "claude code:quota_exhausted")
        _entity(con, "sess", "CC-session", "claude code-session")  # prose: key unchanged
        # mechanical keys are literal lowercase (never aliased); norm() would differ
        _entity(con, "file", "CC-notes", "cc-notes", etype="code_file")
        _entity(con, "gone", "cc.old", "claude code.old", status="gone")
        # a merged row keeps the key a later mention looks up: it moves too
        _entity(
            con,
            "redirect",
            "cc:quota_old",
            "claude code:quota_old",
            status="merged",
            merged_into="quota",
        )
        # a merged-away name whose key does not change, pointing at the moved entity
        _entity(
            con,
            "alias-row",
            "CC quota note",
            "claude code quota note",
            status="merged",
            merged_into="quota",
        )
        # another type sharing the old key: its key and its proposals must not move
        _entity(
            con,
            "proj",
            "Claude Code:quota_exhausted",
            "claude code:quota_exhausted",
            etype="project",
        )
        # a key that differs from norm(name) for another reason: not this migration's
        _entity(con, "drift", "Foo", "bar")
        _proposal(con, "p1", "quota", "sess", "claude code:quota_exhausted", "claude code-session")
        _proposal(
            con, "p2", "sess", "alias-row", "claude code-session", "claude code:quota_exhausted"
        )
        _proposal(con, "p3", "proj", "sess", "claude code:quota_exhausted", "claude code-session")
        con.commit()

    assert mig.verify() is False
    out = mig.migrate()
    assert out["planned"] == 2 and out["moved"] == 2 and out["collisions_queued"] == 0
    assert out["proposals_updated"] == 2
    assert mig.verify() is True

    keys = _keys(dbpath)
    assert keys["quota"] == "cc:quota_exhausted"
    assert keys["redirect"] == "cc:quota_old"
    assert keys["sess"] == "claude code-session"
    assert keys["file"] == "cc-notes"  # mechanical types never re-keyed
    assert keys["gone"] == "claude code.old"  # gone rows left alone
    assert keys["proj"] == "claude code:quota_exhausted"
    assert keys["drift"] == "bar"
    snaps = _snapshots(dbpath)
    assert snaps["p1"] == ("cc:quota_exhausted", "claude code-session")
    # side b names a merged-away id that resolves to the moved entity
    assert snaps["p2"] == ("claude code-session", "cc:quota_exhausted")
    # the project shares the old key but did not move: its proposal is untouched
    assert snaps["p3"] == ("claude code:quota_exhausted", "claude code-session")
    assert mig.migrate()["planned"] == 0  # idempotent


def test_a_collision_is_queued_for_adjudication_not_overwritten(dbpath, monkeypatch):
    monkeypatch.setattr("genesis.db.crud.entities._ADJUDICATION_ENQUEUE_ENABLED", True)
    with closing(sqlite3.connect(dbpath)) as con:
        _entity(con, "old", "cc:quota", "claude code:quota")
        _entity(con, "new", "cc:quota", "cc:quota", status="merged")  # holds the key in any status
        con.commit()

    out = mig.migrate()
    assert out["planned"] == 1 and out["moved"] == 0 and out["collisions_queued"] == 1
    assert mig.verify() is True  # the only stale key is held off by a collision
    assert _keys(dbpath)["old"] == "claude code:quota"
    with closing(sqlite3.connect(dbpath)) as con:
        payloads = [
            json.loads(p)
            for (p,) in con.execute(
                "SELECT payload_json FROM deferred_work_queue WHERE work_type='entity_adjudication'"
            )
        ]
    assert [(p["entity_id"], p["similar_entity_id"]) for p in payloads] == [("old", "new")]


def test_an_unreadable_alias_file_defers_instead_of_rekeying(dbpath, tmp_path):
    (tmp_path / "entity_aliases.yaml").write_text("aliases: [unclosed\n")
    with closing(sqlite3.connect(dbpath)) as con:
        _entity(con, "quota", "cc:quota_exhausted", "claude code:quota_exhausted")
        con.commit()

    with pytest.raises(MigrationDependencyUnavailable):
        mig.migrate()
    with pytest.raises(MigrationDependencyUnavailable):
        mig.verify()
    assert _keys(dbpath)["quota"] == "claude code:quota_exhausted"


def test_fresh_install_is_a_no_op(dbpath):
    assert mig.verify() is True
    assert mig.migrate()["planned"] == 0
