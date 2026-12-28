"""Tests for infrastructure maintenance surplus executors."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.surplus.maintenance import (
    BackupVerificationExecutor,
    DbMaintenanceExecutor,
    DeadLetterReplayExecutor,
    DiskCleanupExecutor,
    _fmt_bytes,
)
from genesis.surplus.types import ComputeTier, SurplusTask, TaskStatus, TaskType


def _make_task(task_type: TaskType) -> SurplusTask:
    return SurplusTask(
        id="test-task-001",
        task_type=task_type,
        compute_tier=ComputeTier.FREE_API,
        priority=0.5,
        drive_alignment="preservation",
        status=TaskStatus.RUNNING,
        created_at=datetime.now(UTC).isoformat(),
    )


# ── DiskCleanupExecutor ─────────────────────────────────────────────────

class TestDiskCleanup:
    @pytest.mark.asyncio
    async def test_empty_dirs(self, tmp_path, monkeypatch):
        """When allowlisted dirs don't exist, reports nothing to clean."""
        import genesis.surplus.maintenance as maint
        # Patch _CLEANUP_RULES to use tmp_path
        monkeypatch.setattr(maint, "_CLEANUP_RULES", [
            {
                "description": "Test logs",
                "base": tmp_path / "nonexistent",
                "pattern": "*.log",
                "max_age_days": 7,
                "action": "report",
            },
        ])
        executor = DiskCleanupExecutor()
        result = await executor.execute(_make_task(TaskType.DISK_CLEANUP))
        assert result.success is True
        assert "Nothing to clean" in result.content

    @pytest.mark.asyncio
    async def test_finds_old_files(self, tmp_path, monkeypatch):
        """Detects files older than max_age_days."""
        import genesis.surplus.maintenance as maint
        log_dir = tmp_path / "logs"
        log_dir.mkdir()

        # Create an old file
        old_file = log_dir / "old.log"
        old_file.write_text("old log content")
        import os
        old_mtime = (datetime.now(UTC) - timedelta(days=10)).timestamp()
        os.utime(old_file, (old_mtime, old_mtime))

        # Create a recent file
        new_file = log_dir / "new.log"
        new_file.write_text("recent")

        monkeypatch.setattr(maint, "_CLEANUP_RULES", [
            {
                "description": "Test logs",
                "base": log_dir,
                "pattern": "*.log",
                "max_age_days": 7,
                "action": "report",
            },
        ])
        executor = DiskCleanupExecutor()
        result = await executor.execute(_make_task(TaskType.DISK_CLEANUP))
        assert result.success is True
        assert "1 files" in result.content
        assert result.insights[0]["reclaimable_files"] == 1


# ── BackupVerificationExecutor ───────────────────────────────────────────

class TestBackupVerification:
    @pytest.mark.asyncio
    async def test_no_status_file(self, tmp_path, monkeypatch):
        """Reports stale when backup_status.json doesn't exist."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        executor = BackupVerificationExecutor()
        result = await executor.execute(_make_task(TaskType.BACKUP_VERIFICATION))
        assert result.success is True
        assert result.insights[0]["backup_stale"] is True

    @pytest.mark.asyncio
    async def test_fresh_backup(self, tmp_path, monkeypatch):
        """Reports OK when backup_status.json shows recent success."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        genesis_dir = tmp_path / ".genesis"
        genesis_dir.mkdir(parents=True)
        status = {
            "timestamp": datetime.now(UTC).isoformat(),
            "success": True,
            "duration_s": 120,
            "sqlite_lines": 300000,
            "qdrant_collections": 2,
            "secrets_encrypted": True,
            "payment_vault": "ok",
        }
        (genesis_dir / "backup_status.json").write_text(json.dumps(status))

        executor = BackupVerificationExecutor()
        result = await executor.execute(_make_task(TaskType.BACKUP_VERIFICATION))
        assert result.success is True
        assert result.insights[0]["backup_stale"] is False
        assert "OK" in result.content
        assert "300,000" in result.content  # sqlite_lines formatted
        assert "Payment vault: ok" in result.content

    @pytest.mark.asyncio
    async def test_stale_backup(self, tmp_path, monkeypatch):
        """Reports stale when backup is older than threshold."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        genesis_dir = tmp_path / ".genesis"
        genesis_dir.mkdir(parents=True)
        old_time = datetime.now(UTC) - timedelta(hours=48)
        status = {
            "timestamp": old_time.isoformat(),
            "success": True,
            "duration_s": 120,
        }
        (genesis_dir / "backup_status.json").write_text(json.dumps(status))

        executor = BackupVerificationExecutor(max_age_hours=24)
        result = await executor.execute(_make_task(TaskType.BACKUP_VERIFICATION))
        assert result.success is True
        assert result.insights[0]["backup_stale"] is True
        assert "WARNING" in result.content

    @pytest.mark.asyncio
    async def test_failed_backup(self, tmp_path, monkeypatch):
        """Reports stale when last backup failed."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        genesis_dir = tmp_path / ".genesis"
        genesis_dir.mkdir(parents=True)
        status = {
            "timestamp": datetime.now(UTC).isoformat(),
            "success": False,
            "failure_reason": "qdrant dump failed",
        }
        (genesis_dir / "backup_status.json").write_text(json.dumps(status))

        executor = BackupVerificationExecutor()
        result = await executor.execute(_make_task(TaskType.BACKUP_VERIFICATION))
        assert result.success is True
        assert result.insights[0]["backup_stale"] is True
        assert "FAILED" in result.content


# ── DeadLetterReplayExecutor ─────────────────────────────────────────────

class TestDeadLetterReplay:
    @pytest.mark.asyncio
    async def test_empty_queue(self):
        """Reports empty when no pending items."""
        dlq = AsyncMock()
        dlq.get_pending_count = AsyncMock(return_value=0)
        router = MagicMock()

        executor = DeadLetterReplayExecutor(dead_letter=dlq, router=router)
        result = await executor.execute(_make_task(TaskType.DEAD_LETTER_REPLAY))
        assert result.success is True
        assert "empty" in result.content.lower()

    @pytest.mark.asyncio
    async def test_replays_pending(self):
        """Replays pending items and reports results."""
        dlq = AsyncMock()
        dlq.get_pending_count = AsyncMock(side_effect=[3, 1])
        dlq.expire_old = AsyncMock(return_value=1)
        dlq.redispatch = AsyncMock(return_value=(1, 1))
        router = MagicMock()

        executor = DeadLetterReplayExecutor(dead_letter=dlq, router=router)
        result = await executor.execute(_make_task(TaskType.DEAD_LETTER_REPLAY))
        assert result.success is True
        assert "1 succeeded" in result.content
        assert "1 failed" in result.content
        assert result.insights[0]["dlq_succeeded"] == 1


# ── DbMaintenanceExecutor ───────────────────────────────────────────────

class TestDbMaintenance:
    @pytest.mark.asyncio
    async def test_check_does_not_hold_the_shared_connection(self, tmp_path, monkeypatch):
        import asyncio
        import threading

        import aiosqlite

        from genesis.db import integrity

        path = tmp_path / "test.db"
        started = threading.Event()
        release = threading.Event()
        check = integrity.quick_check

        def slow_check(db_path):
            assert db_path == path.resolve()
            started.set()
            assert release.wait(5)
            return check(db_path)

        monkeypatch.setattr(integrity, "quick_check", slow_check)
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE observations (id INTEGER)")
            await db.commit()
            executor = DbMaintenanceExecutor(db=db)
            task = asyncio.create_task(executor.execute(_make_task(TaskType.DB_MAINTENANCE)))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                rows = await asyncio.wait_for(db.execute_fetchall("SELECT 1"), timeout=1)
                assert rows == [(1,)]
                assert not task.done()
            finally:
                release.set()
                result = await task
            assert "Integrity: ok" in result.content

    @pytest.mark.asyncio
    async def test_checks_the_connected_main_database(self, tmp_path, monkeypatch):
        import aiosqlite

        from genesis import env
        from genesis.db import integrity

        path = tmp_path / "runtime.db"
        other = tmp_path / "configured.db"
        monkeypatch.setattr(env, "genesis_db_path", lambda: other)
        scan = MagicMock(wraps=integrity.quick_check)
        monkeypatch.setattr(integrity, "quick_check", scan)
        async with aiosqlite.connect(path) as db:
            await db.execute("ATTACH DATABASE ? AS other", (str(other),))
            await db.execute("CREATE TABLE other.memories (id INTEGER)")
            await db.execute("CREATE TABLE main.observations (id INTEGER)")
            await db.commit()
            result = await DbMaintenanceExecutor(db=db).execute(_make_task(TaskType.DB_MAINTENANCE))

        scan.assert_called_once_with(path.resolve())
        assert "memories:" not in result.content
        assert "observations: 0" in result.content
        assert "Integrity: ok" in result.content

    @pytest.mark.asyncio
    async def test_memory_database_does_not_scan_configured_file(self, tmp_path, monkeypatch):
        import aiosqlite

        from genesis import env
        from genesis.db import integrity

        monkeypatch.setattr(env, "genesis_db_path", lambda: tmp_path / "configured.db")
        scan = MagicMock()
        monkeypatch.setattr(integrity, "quick_check", scan)
        async with aiosqlite.connect(":memory:") as db:
            await db.execute("CREATE TABLE observations (id INTEGER)")
            result = await DbMaintenanceExecutor(db=db).execute(_make_task(TaskType.DB_MAINTENANCE))

        scan.assert_not_called()
        assert "observations: 0" in result.content
        assert "Integrity check skipped" in result.content

    @pytest.mark.asyncio
    @pytest.mark.parametrize("when", ["before", "during"])
    async def test_quarantine_prevents_a_clean_report(self, tmp_path, monkeypatch, when):
        import aiosqlite

        from genesis.db import integrity

        path = tmp_path / "runtime.db"
        monkeypatch.setattr(integrity, "genesis_home", lambda: tmp_path)

        def mark():
            integrity.quarantine_database(path, source="test", detail="after open")

        def scan_and_quarantine(db_path):
            mark()
            return integrity.IntegrityResult(True, "ok")

        scan = MagicMock(side_effect=scan_and_quarantine)
        monkeypatch.setattr(integrity, "quick_check", scan)
        async with aiosqlite.connect(path) as db:
            if when == "before":
                mark()
            result = await DbMaintenanceExecutor(db=db).execute(_make_task(TaskType.DB_MAINTENANCE))

        if when == "before":
            scan.assert_not_called()
        else:
            scan.assert_called_once_with(path.resolve())
        assert "database quarantined" in result.content
        assert "Integrity: ok" not in result.content
        assert integrity.database_is_quarantined(path)

    @pytest.mark.asyncio
    async def test_reports_stats(self, tmp_path):
        """Generates a DB health report."""
        import aiosqlite

        db_path = tmp_path / "test.db"
        async with aiosqlite.connect(str(db_path)) as db:
            # Create a table so there's something to report
            await db.execute("CREATE TABLE observations (id TEXT PRIMARY KEY)")
            await db.execute("INSERT INTO observations VALUES ('test1')")
            await db.commit()

            # Monkey-patch genesis_db_path to return our test db
            import genesis.env
            orig = genesis.env.genesis_db_path

            def _test_db_path():
                return db_path

            genesis.env.genesis_db_path = _test_db_path
            try:
                executor = DbMaintenanceExecutor(db=db)
                result = await executor.execute(_make_task(TaskType.DB_MAINTENANCE))
            finally:
                genesis.env.genesis_db_path = orig

        assert result.success is True
        assert "observations: 1" in result.content
        assert "Integrity: ok" in result.content


# ── Helpers ──────────────────────────────────────────────────────────────

class TestFmtBytes:
    def test_bytes(self):
        assert _fmt_bytes(500) == "500 B"

    def test_kilobytes(self):
        assert "KB" in _fmt_bytes(2048)

    def test_megabytes(self):
        assert "MB" in _fmt_bytes(5 * 1024 * 1024)

    def test_gigabytes(self):
        assert "GB" in _fmt_bytes(2 * 1024 * 1024 * 1024)


# ── check_db_integrity ──────────────────────────────────────────────────

class TestCheckDbIntegrity:
    @pytest.mark.asyncio
    async def test_healthy_db_returns_ok(self):
        """A real, healthy SQLite DB passes the full integrity_check."""
        import aiosqlite

        from genesis.surplus.maintenance import check_db_integrity

        async with aiosqlite.connect(":memory:") as db:
            await db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
            await db.execute("INSERT INTO t (v) VALUES ('x')")
            await db.commit()
            assert await check_db_integrity(db) == "ok"

    @pytest.mark.asyncio
    async def test_empty_result_returns_unknown(self):
        """No rows back (shouldn't happen, but guard) → 'unknown', not 'ok'."""
        from genesis.surplus.maintenance import check_db_integrity

        cursor = AsyncMock()
        cursor.fetchall = AsyncMock(return_value=[])
        db = MagicMock()
        db.execute = AsyncMock(return_value=cursor)
        assert await check_db_integrity(db) == "unknown"

    @pytest.mark.asyncio
    async def test_corruption_joins_problem_rows(self):
        """Multiple problem rows are joined into a non-'ok' summary."""
        from genesis.surplus.maintenance import check_db_integrity

        cursor = AsyncMock()
        cursor.fetchall = AsyncMock(return_value=[
            ("row 5 missing from index idx_x",),
            ("wrong # of entries in index idx_y",),
        ])
        db = MagicMock()
        db.execute = AsyncMock(return_value=cursor)
        result = await check_db_integrity(db)
        assert result != "ok"
        assert "idx_x" in result and "idx_y" in result and "; " in result

    @pytest.mark.asyncio
    async def test_single_problem_row_is_not_ok(self):
        """A single non-'ok' problem row is a failure, not 'ok'."""
        from genesis.surplus.maintenance import check_db_integrity

        cursor = AsyncMock()
        cursor.fetchall = AsyncMock(return_value=[("database disk image is malformed",)])
        db = MagicMock()
        db.execute = AsyncMock(return_value=cursor)
        result = await check_db_integrity(db)
        assert result != "ok"
        assert "malformed" in result
