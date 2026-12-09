"""Entities keyed under the old alias rule move to today's key (prose-only aliases)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing

import aiosqlite
import pytest

import genesis.db.data_migrations.d20261209155417_rekey_alias_entities as mig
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
    return path


def _entity(con, eid, name, norm_name, etype="concept", status="active"):
    con.execute(
        "INSERT INTO entities (entity_id, name, norm_name, entity_type, status, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (eid, name, norm_name, etype, status, NOW, NOW),
    )


def _keys(path):
    with closing(sqlite3.connect(path)) as con:
        return dict(con.execute("SELECT entity_id, norm_name FROM entities"))


def test_moves_old_rule_keys_and_leaves_the_rest(dbpath):
    with closing(sqlite3.connect(dbpath)) as con:
        # the old rule rewrote an identifier; today's key keeps it literal
        _entity(con, "quota", "cc:quota_exhausted", "claude code:quota_exhausted")
        _entity(con, "sess", "CC-session", "claude code-session")  # prose: key unchanged
        # mechanical keys are literal lowercase (never aliased); norm() would differ
        _entity(con, "file", "CC-notes", "cc-notes", etype="code_file")
        _entity(con, "gone", "cc.old", "claude code.old", status="gone")
        # open proposals snapshot the keys they judged, on either side; one names a
        # merged-away id, so it must move by KEY, not by entity id
        for pid, a, b, na, nb in [
            ("p1", "quota", "sess", "claude code:quota_exhausted", "claude code-session"),
            ("p2", "sess", "merged-away", "claude code-session", "claude code:quota_exhausted"),
        ]:
            con.execute(
                "INSERT INTO entity_adjudications (id, pair_key, entity_a, entity_b, verdict,"
                " norm_a, norm_b, created_at) VALUES (?, ?, ?, ?, 'proposed_merge', ?, ?, ?)",
                (pid, f"{a}|{b}", a, b, na, nb, NOW),
            )
        con.commit()

    assert mig.verify() is False
    assert mig.migrate() == {"planned": 1, "moved": 1, "collisions_queued": 0}
    assert mig.verify() is True

    keys = _keys(dbpath)
    assert keys["quota"] == "cc:quota_exhausted"
    assert keys["sess"] == "claude code-session"
    assert keys["file"] == "cc-notes"  # mechanical types never re-keyed
    assert keys["gone"] == "claude code.old"  # inactive rows left alone
    with closing(sqlite3.connect(dbpath)) as con:
        snaps = {
            r[0]: r[1:] for r in con.execute("SELECT id, norm_a, norm_b FROM entity_adjudications")
        }
    assert snaps["p1"] == ("cc:quota_exhausted", "claude code-session")
    assert snaps["p2"] == ("claude code-session", "cc:quota_exhausted")
    assert mig.migrate() == {"planned": 0, "moved": 0, "collisions_queued": 0}  # idempotent


def test_a_collision_is_queued_for_adjudication_not_overwritten(dbpath, monkeypatch):
    monkeypatch.setattr("genesis.db.crud.entities._ADJUDICATION_ENQUEUE_ENABLED", True)
    with closing(sqlite3.connect(dbpath)) as con:
        _entity(con, "old", "cc:quota", "claude code:quota")
        _entity(con, "new", "cc:quota", "cc:quota", status="merged")  # holds the key in any status
        con.commit()

    assert mig.migrate() == {"planned": 1, "moved": 0, "collisions_queued": 1}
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


def test_fresh_install_is_a_no_op(dbpath):
    assert mig.verify() is True
    assert mig.migrate() == {"planned": 0, "moved": 0, "collisions_queued": 0}
