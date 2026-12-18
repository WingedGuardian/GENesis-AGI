"""Schema preparation in the extraction operator scripts (PR #5576 review).

``create_all_tables()`` on the base path replays data migrations (it rewrites
operator-tuned rows such as ``signal_weights``) and commits internally, so a
``--dry-run`` must never run it against the source database.  And the DML it
leaves uncommitted must be committed before the long mining phase, or the
script holds SQLite's sole writer lock across provider latency.
"""

from __future__ import annotations

import argparse
import importlib.util
import pathlib
import sqlite3
import sys
import types

import pytest

_SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / "scripts"
_SCRIPT_NAMES = ["backfill_session_memories", "mine_references_from_history"]


def _load_script(name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_db(path: pathlib.Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE signal_weights (signal_name TEXT PRIMARY KEY, current_weight REAL)")
    conn.execute("INSERT INTO signal_weights VALUES ('critical_failure', 0.93)")
    conn.commit()
    conn.close()


def _stored_weight(path: pathlib.Path) -> float:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT current_weight FROM signal_weights WHERE signal_name = 'critical_failure'"
        ).fetchone()[0]
    finally:
        conn.close()


class _SchemaStub:
    """Mimics the two base-path properties this PR must respect.

    The real ``create_all_tables`` replays data migrations (committing them
    internally) and leaves a write transaction open afterwards.
    """

    def __init__(self) -> None:
        self.calls = 0

    async def create_all_tables(self, db) -> None:  # noqa: ANN001
        self.calls += 1
        await db.execute(
            "UPDATE signal_weights SET current_weight = 0.70 WHERE signal_name = 'critical_failure'"
        )
        await db.commit()
        await db.execute("CREATE TABLE IF NOT EXISTS schema_probe (id INTEGER)")
        await db.execute("INSERT INTO schema_probe (id) VALUES (1)")


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    db_path = tmp_path / "genesis.db"
    _make_db(db_path)
    monkeypatch.setenv("GENESIS_DB_PATH", str(db_path))
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    # The suite-wide autouse fixture replaces genesis.env.genesis_db_path
    # with a lambda returning tmp_path/"isolated-genesis.db"; setting the
    # env var cannot change that lambda, and each script binds the resolver
    # at load time (`from genesis.env import genesis_db_path`). Patch the
    # resolver itself, before any _load_script call, to return this db.
    monkeypatch.setattr(
        "genesis.env.genesis_db_path",
        lambda: db_path,
    )

    schema_stub = _SchemaStub()
    schema_module = types.ModuleType("genesis.db.schema")
    schema_module.create_all_tables = schema_stub.create_all_tables
    monkeypatch.setitem(sys.modules, "genesis.db.schema", schema_module)

    lock_checks: list[bool] = []
    extraction_job = types.ModuleType("genesis.memory.extraction_job")
    extraction_job._TRANSCRIPT_DIR = tmp_path / "transcripts"

    async def _find_extractable_sessions(db, transcript_dir=None):  # noqa: ANN001
        lock_checks.append(db.in_transaction)
        return []

    async def run_extraction_cycle(**kwargs):  # noqa: ANN003
        raise AssertionError("extraction must not run after an empty session list")

    extraction_job._find_extractable_sessions = _find_extractable_sessions
    extraction_job.run_extraction_cycle = run_extraction_cycle
    monkeypatch.setitem(
        sys.modules,
        "genesis.memory.extraction_job",
        extraction_job,
    )
    return db_path, schema_stub, lock_checks


@pytest.mark.parametrize("script_name", _SCRIPT_NAMES)
async def test_dry_run_does_not_replay_data_migrations(scenario, script_name):
    db_path, schema_stub, lock_checks = scenario
    script = _load_script(script_name)

    await script.main(
        argparse.Namespace(
            dry_run=True,
            limit=None,
            sessions=None,
            days=14,
            start_line=0,
        )
    )

    assert schema_stub.calls == 0
    # Discovery must actually have run: an early return at the
    # database-existence check would otherwise satisfy the asserts above.
    assert len(lock_checks) == 1
    assert _stored_weight(db_path) == 0.93


@pytest.mark.parametrize("script_name", _SCRIPT_NAMES)
async def test_schema_prep_is_committed_before_mining(
    scenario,
    script_name,
    monkeypatch,
):
    _, schema_stub, lock_checks = scenario
    if script_name == "backfill_session_memories":
        # Empty session list still enters dependency setup in this script;
        # force the fail-soft ImportError path deterministically.
        monkeypatch.setitem(sys.modules, "qdrant_client", None)
    script = _load_script(script_name)

    await script.main(
        argparse.Namespace(
            dry_run=False,
            limit=None,
            sessions=None,
            days=14,
            start_line=0,
        )
    )

    assert schema_stub.calls == 1
    assert lock_checks == [False]
