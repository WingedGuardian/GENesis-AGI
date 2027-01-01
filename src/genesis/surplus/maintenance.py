"""Infrastructure maintenance surplus executors.

All Tier 1 — autonomous, observation-only, no side effects beyond cleanup
within a strict allowlist. Each executor produces an observation or alert;
the user decides what to act on.

Task types handled:
- DISK_CLEANUP: scan allowlisted paths, report reclaimable bytes
- BACKUP_VERIFICATION: check backup age, alert if stale
- DEAD_LETTER_REPLAY: retired; a task of this type completes as a no-op
- DB_MAINTENANCE: report DB size, row counts, table stats (advise only)
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.db import admission, integrity
from genesis.surplus.types import ExecutorResult, SurplusTask

if TYPE_CHECKING:
    import aiosqlite

logger = logging.getLogger(__name__)

# ─── Disk Cleanup ────────────────────────────────────────────────────────

# STRICT ALLOWLIST — only these patterns are eligible for cleanup.
# Never touches repo, data/, config/, or user files.
_CLEANUP_RULES: list[dict] = [
    {
        "description": "Genesis logs older than 7 days",
        "base": Path.home() / ".genesis" / "logs",
        "pattern": "*.log",
        "max_age_days": 7,
        "action": "report",  # Tier 1: report only, never delete
    },
    {
        "description": "Background session transcripts older than 30 days",
        "base": Path.home() / ".genesis" / "background-sessions",
        "pattern": "*.jsonl",
        "max_age_days": 30,
        "action": "report",
    },
]


class DiskCleanupExecutor:
    """Scan allowlisted paths and report reclaimable space.

    Tier 1 (observation-only): reports what COULD be cleaned, never deletes.
    A Tier 2 gate would be needed for actual deletion.
    """

    async def execute(self, task: SurplusTask) -> ExecutorResult:
        cutoff_now = datetime.now(UTC)
        total_bytes = 0
        file_count = 0
        lines: list[str] = ["Disk cleanup scan (observation only):"]

        for rule in _CLEANUP_RULES:
            base: Path = rule["base"]
            if not base.is_dir():
                continue

            pattern: str = rule["pattern"]
            max_age = timedelta(days=rule["max_age_days"])
            cutoff = cutoff_now - max_age
            rule_bytes = 0
            rule_files = 0

            for f in base.glob(pattern):
                if not f.is_file():
                    continue
                try:
                    mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=UTC)
                    if mtime < cutoff:
                        size = f.stat().st_size
                        rule_bytes += size
                        rule_files += 1
                except OSError:
                    continue

            if rule_files > 0:
                total_bytes += rule_bytes
                file_count += rule_files
                lines.append(
                    f"  {rule['description']}: {rule_files} files, "
                    f"{_fmt_bytes(rule_bytes)}"
                )

        if file_count == 0:
            lines.append("  Nothing to clean — all paths within retention.")

        lines.append(f"  Total reclaimable: {_fmt_bytes(total_bytes)} ({file_count} files)")
        content = "\n".join(lines)

        return ExecutorResult(
            success=True,
            content=content,
            insights=[{
                "content": content,
                "source_task_type": task.task_type,
                "generating_model": "maintenance",
                "drive_alignment": task.drive_alignment,
                "confidence": 1.0,
                "reclaimable_bytes": total_bytes,
                "reclaimable_files": file_count,
            }],
        )


# ─── Backup Verification ────────────────────────────────────────────────

class BackupVerificationExecutor:
    """Check backup recency and alert if stale.

    Looks at the backup script's last-run marker or the backup
    repo's most recent commit timestamp.
    """

    def __init__(self, *, max_age_hours: int = 24) -> None:
        self._max_age_hours = max_age_hours

    async def execute(self, task: SurplusTask) -> ExecutorResult:
        status_file = Path.home() / ".genesis" / "backup_status.json"
        lines: list[str] = ["Backup verification:"]
        stale = False

        if status_file.exists():
            try:
                data = json.loads(status_file.read_text())
                ts_str = data.get("timestamp", "")
                success = data.get("success", False)
                last_backup = datetime.fromisoformat(ts_str)
                age = datetime.now(UTC) - last_backup
                age_hours = age.total_seconds() / 3600

                lines.append(f"  Last backup: {ts_str} ({age_hours:.1f}h ago)")
                lines.append(f"  Success: {success}")

                if data.get("duration_s"):
                    lines.append(f"  Duration: {data['duration_s']}s")
                if data.get("sqlite_lines"):
                    lines.append(f"  SQLite rows: {data['sqlite_lines']:,}")
                if data.get("qdrant_collections") is not None:
                    lines.append(f"  Qdrant collections: {data['qdrant_collections']}")
                if data.get("secrets_encrypted") is not None:
                    lines.append(f"  Secrets encrypted: {data['secrets_encrypted']}")
                if data.get("payment_vault") is not None:
                    lines.append(f"  Payment vault: {data['payment_vault']}")

                if not success:
                    stale = True
                    reason = data.get("failure_reason") or "unknown"
                    lines.append(f"  WARNING: Last backup FAILED — {reason}")
                elif age_hours > self._max_age_hours:
                    stale = True
                    lines.append(
                        f"  WARNING: Backup is {age_hours:.0f}h old "
                        f"(threshold: {self._max_age_hours}h)"
                    )
                else:
                    lines.append("  Status: OK (within retention window)")
            except (ValueError, OSError, json.JSONDecodeError, KeyError) as e:
                lines.append(f"  Error reading backup status: {e}")
                stale = True
        else:
            lines.append(f"  Backup status file not found: {status_file}")
            stale = True

        content = "\n".join(lines)
        return ExecutorResult(
            success=True,
            content=content,
            insights=[{
                "content": content,
                "source_task_type": task.task_type,
                "generating_model": "maintenance",
                "drive_alignment": task.drive_alignment,
                "confidence": 1.0,
                "backup_stale": stale,
            }],
        )


# ─── Dead Letter Replay (retired) ───────────────────────────────────────

class DeadLetterReplayExecutor:
    """Completes a ``dead_letter_replay`` task without doing anything.

    Replay is retired: a replayed call's answer reached nobody, so it spent
    provider allowance for no result. Nothing schedules this task type any more,
    but one queued before the upgrade must still be completed by an executor
    registered for it; with none, dispatch falls back to the default executor,
    which makes a model call. It holds no queue and no router on purpose.
    """

    async def execute(self, task: SurplusTask) -> ExecutorResult:
        logger.info(
            "Dead-letter replay task %s completed as a no-op: replay is retired", task.id,
        )
        return ExecutorResult(
            success=True,
            content="Dead-letter replay is retired; nothing done.",
        )


# ─── DB Maintenance ──────────────────────────────────────────────────────

class DbMaintenanceExecutor:
    """Report database size, row counts, and health stats.

    Tier 3 for actual maintenance (VACUUM needs exclusive lock).
    This executor only REPORTS — never modifies the DB.
    """

    def __init__(self, *, db: aiosqlite.Connection) -> None:
        self._db = db

    @staticmethod
    def _file_report(db_path: Path) -> list[str]:
        lines: list[str] = []
        try:
            db_size = db_path.stat().st_size
            lines.append(f"  DB file size: {_fmt_bytes(db_size)}")
        except OSError:
            lines.append(f"  DB file: {db_path} (could not stat)")

        # WAL size
        wal_path = db_path.parent / (db_path.name + "-wal")
        if wal_path.exists():
            try:
                wal_size = wal_path.stat().st_size
                lines.append(f"  WAL size: {_fmt_bytes(wal_size)}")
            except OSError:
                pass

        try:
            admission.assert_admitted(db_path)
            result = integrity.quick_check(db_path)
            # A backup can quarantine the database while the scan is running.
            admission.assert_admitted(db_path)
            lines.append(f"  Integrity: {result.detail}")
        except Exception as e:
            lines.append(f"  Integrity check failed: {e}")
        return lines

    async def execute(self, task: SurplusTask) -> ExecutorResult:
        lines: list[str] = ["Database maintenance report:"]

        # Table row counts for key tables
        key_tables = [
            "observations", "memories", "surplus_queue", "surplus_insights",
            "dead_letter", "eval_runs", "eval_results", "cc_sessions",
            "provider_activity",
        ]
        lines.append("  Table row counts:")
        for table in key_tables:
            try:
                cursor = await self._db.execute(
                    f"SELECT COUNT(*) FROM main.{table}"  # noqa: S608 — table names from hardcoded list
                )
                row = await cursor.fetchone()
                count = row[0] if row else 0
                lines.append(f"    {table}: {count:,}")
            except Exception:
                # Table may not exist yet
                pass

        # Ask the shared connection only for its own filename. Keep the scan
        # off both the event loop and the connection's worker.
        try:
            databases = await self._db.execute_fetchall("PRAGMA database_list")
            filename = next((row[2] for row in databases if row[1] == "main"), "")
            if filename:
                lines.extend(await asyncio.to_thread(self._file_report, Path(filename)))
            else:
                lines.append("  Integrity check skipped: main database has no backing file")
        except Exception as e:
            lines.append(f"  Integrity check failed: {e}")

        content = "\n".join(lines)
        return ExecutorResult(
            success=True,
            content=content,
            insights=[{
                "content": content,
                "source_task_type": task.task_type,
                "generating_model": "maintenance",
                "drive_alignment": task.drive_alignment,
                "confidence": 1.0,
            }],
        )


def _admitted_integrity_check(db_path: Path, stop: threading.Event) -> integrity.IntegrityResult:
    admission.assert_admitted(db_path)
    result = integrity.integrity_check(db_path, stop=stop)
    # A backup can quarantine the database while the scan is running.
    admission.assert_admitted(db_path)
    return result


async def check_db_integrity(db_path: Path) -> integrity.IntegrityResult:
    """Run the full ``PRAGMA integrity_check`` on *db_path* and return its result.

    The THOROUGH check used by the deterministic weekly integrity job, distinct
    from the fast ``quick_check`` in :class:`DbMaintenanceExecutor`. It reads the
    file on its own read-only connection in a worker thread, never on the
    server's shared connection, which a full scan held for over ten minutes
    (#6191). A quarantined database is refused before and after the scan
    (``DatabaseIntegrityError``). When the job is cancelled (APScheduler cancels
    a running job at shutdown) the scan is told to stop and does within seconds.
    """
    stop = threading.Event()
    try:
        return await asyncio.to_thread(_admitted_integrity_check, Path(db_path), stop)
    except asyncio.CancelledError:
        stop.set()
        raise


# ─── Transcript Archival ────────────────────────────────────────────────


async def archive_old_transcripts(
    base_dir: Path,
    *,
    older_than_days: int = 90,
) -> int:
    """Gzip .jsonl transcript files older than *older_than_days*.

    Lossless and reversible — originals are deleted only after a
    successful gzip write with size verification. Returns count of
    files archived.
    """
    import gzip

    cutoff = datetime.now(UTC) - timedelta(days=older_than_days)
    archived = 0

    if not base_dir.is_dir():
        return 0

    for f in base_dir.glob("*.jsonl"):
        if not f.is_file():
            continue
        try:
            mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=UTC)
            if mtime >= cutoff:
                continue

            gz_path = f.with_suffix(".jsonl.gz")
            original_size = f.stat().st_size

            # Write compressed
            with f.open("rb") as src, gzip.open(gz_path, "wb") as dst:
                while chunk := src.read(65536):
                    dst.write(chunk)

            # Verify gzip wrote something reasonable
            if gz_path.stat().st_size == 0 and original_size > 0:
                gz_path.unlink(missing_ok=True)
                logger.warning("Gzip produced empty file for %s — skipped", f.name)
                continue

            # Safe to remove original
            f.unlink()
            archived += 1
        except OSError:
            logger.warning("Failed to archive %s", f.name, exc_info=True)
            continue

    return archived


# ─── Helpers ─────────────────────────────────────────────────────────────

def _fmt_bytes(n: int) -> str:
    """Human-readable byte size."""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"
