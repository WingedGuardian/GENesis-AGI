"""ProviderActivityTracker — rolling-window call counters per provider.

Tracks call counts, latency, error rates, and cache hit rates for any
provider (embedding, TTS, STT, etc.).  In-memory rolling window with
optional DB persistence for cross-restart survival.

Thread safety note: record() is synchronous with no awaits, so asyncio's
cooperative scheduling makes it effectively atomic within the event loop.
Do NOT call record() from ThreadPoolExecutor or outside the event loop thread.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, defaultdict, deque
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    import aiosqlite

logger = logging.getLogger(__name__)

_SUPPRESS_ACTIVITY_PERSISTENCE: ContextVar[bool] = ContextVar(
    "genesis_suppress_activity_persistence", default=False,
)


@contextmanager
def suppress_activity_persistence() -> Iterator[None]:
    """Retain counters while declining this scope's automatic row admission.

    Already queued work and explicit writes/reap retain their existing behavior.
    The construction-time persist_activity flag remains an independent opt-out.
    """
    token = _SUPPRESS_ACTIVITY_PERSISTENCE.set(True)
    try:
        yield
    finally:
        _SUPPRESS_ACTIVITY_PERSISTENCE.reset(token)


class CallRecord(NamedTuple):
    """Single provider call record."""

    timestamp: float  # time.monotonic()
    latency_ms: float
    success: bool
    cache_hit: bool


class ProviderActivityTracker:
    """Rolling-window call counters per provider with optional DB persistence."""

    def __init__(self, window_seconds: int = 3600) -> None:
        self.persist_activity = True
        self._window = window_seconds
        self._calls: dict[str, deque[CallRecord]] = defaultdict(deque)
        self._db: aiosqlite.Connection | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._write_batch: list[tuple[str, float, bool, bool, str | None]] = []
        self._flush_task: asyncio.Task | None = None

    def set_db(self, db: aiosqlite.Connection) -> None:
        """Inject DB connection for persistence.  Called once during bootstrap."""
        self._db = db
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    def record(
        self,
        provider: str,
        *,
        latency_ms: float,
        success: bool,
        cache_hit: bool = False,
        error_message: str | None = None,
    ) -> None:
        """Record a single call. Auto-evicts entries older than window."""
        self._calls[provider].append(
            CallRecord(
                timestamp=time.monotonic(),
                latency_ms=latency_ms,
                success=success,
                cache_hit=cache_hit,
            )
        )
        self._evict(provider)

        # Queue for DB persistence (fire-and-forget)
        if self._db is not None and self.persist_activity and not _SUPPRESS_ACTIVITY_PERSISTENCE.get():
            self._write_batch.append(
                (provider, latency_ms, success, cache_hit, error_message),
            )
            self._schedule_flush()

    def _schedule_flush(self) -> None:
        """Schedule a batched DB flush if not already pending."""
        if self._flush_task and not self._flush_task.done():
            return
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        try:
            from genesis.db.request_database import DatabaseScopeError, spawn_database_task
            from genesis.observability.types import Subsystem

            self._flush_task = spawn_database_task(
                self._db, self._flush_to_db(),
                name="activity-log-flush",
                subsystem=Subsystem.OBSERVABILITY,
            )
        except ImportError:
            # tracked_task not available (e.g., minimal test env)
            try:
                self._flush_task = self._loop.create_task(self._flush_to_db())
            except RuntimeError:
                logger.debug("Cannot schedule activity flush — event loop closed")

        except DatabaseScopeError:
            # Refusal closes the coroutine before it can consume the batch.
            logger.debug("Activity flush refused by database admission; batch retained")
        except RuntimeError:
            logger.debug("Cannot schedule activity flush — event loop closed")

    async def _flush_to_db(self) -> None:
        """Write batched records to activity_log table."""
        if not self._db or not self._write_batch:
            return
        batch = self._write_batch[:]
        self._write_batch.clear()
        now = datetime.now(UTC).isoformat()
        try:
            await self._db.executemany(
                "INSERT INTO activity_log "
                "(provider, latency_ms, success, cache_hit, error_message, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (p, lat, int(s), int(c), err, now)
                    for p, lat, s, c, err in batch
                ],
            )
            await self._db.commit()
        except Exception:
            logger.debug("activity_log flush failed", exc_info=True)

    async def warm_from_db(self) -> None:
        """Load recent activity from DB into in-memory tracker on bootstrap."""
        if not self._db:
            return
        try:
            cutoff = (datetime.now(UTC) - timedelta(seconds=self._window)).isoformat()
            # julianday() on both operands: rows written without an explicit
            # created_at carry the schema default datetime('now')
            # ('YYYY-MM-DD HH:MM:SS'), while this tracker writes ISO-8601
            # ('...T...+00:00'); ' ' sorts before 'T', so a lexical compare
            # would drop same-day space-format rows regardless of time.
            cursor = await self._db.execute(
                "SELECT provider, latency_ms, success, cache_hit, created_at "
                "FROM activity_log "
                "WHERE julianday(created_at) >= julianday(?) "
                "ORDER BY julianday(created_at) ASC",
                (cutoff,),
            )
            rows = await cursor.fetchall()
            now_mono = time.monotonic()
            now_wall = datetime.now(UTC)
            for row in rows:
                provider, latency_ms, success, cache_hit, created_at_str = row
                # Approximate monotonic timestamp from wall-clock age so older
                # records get evicted sooner (instead of all surviving the full window).
                try:
                    created_at = datetime.fromisoformat(created_at_str)
                    if created_at.tzinfo is None:
                        # Schema-default rows (datetime('now')) are naive UTC.
                        created_at = created_at.replace(tzinfo=UTC)
                    age_s = (now_wall - created_at).total_seconds()
                    mono_ts = now_mono - max(0, age_s)
                except (ValueError, TypeError):
                    mono_ts = now_mono  # fallback: treat as fresh
                self._calls[provider].append(
                    CallRecord(
                        timestamp=mono_ts,
                        latency_ms=latency_ms,
                        success=bool(success),
                        cache_hit=bool(cache_hit),
                    )
                )
            if rows:
                logger.info("Warmed activity tracker with %d records from DB", len(rows))
        except Exception:
            logger.debug("activity_log warm-up failed (table may not exist)", exc_info=True)

    async def reap_old_records(self) -> int:
        """Delete activity_log records older than 24 hours.  Returns count deleted."""
        if not self._db:
            return 0
        try:
            cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
            # julianday() both sides — see warm_from_db: a lexical compare
            # deletes space-format rows from the cutoff calendar day even
            # when they are still inside the 24-hour retention span.
            cursor = await self._db.execute(
                "DELETE FROM activity_log WHERE julianday(created_at) < julianday(?)",
                (cutoff,),
            )
            await self._db.commit()
            return cursor.rowcount
        except Exception:
            logger.debug("activity_log reap failed", exc_info=True)
            return 0

    def summary(self, provider: str | None = None) -> dict | list[dict]:
        """Return activity summary for one or all providers.

        Single provider returns a dict.  None returns list of dicts for all.
        """
        if provider is not None:
            return self._provider_summary(provider)
        return [self._provider_summary(p) for p in sorted(self._calls)]

    async def summary_with_db_fallback(self, *, db_window_hours: int | None = None) -> list[dict]:
        """Return summary, merging in-memory and DB data over one window.

        Contract (#4183): RAM and DB rows are read over the SAME window —
        the tracker's rolling window unless ``db_window_hours`` overrides
        it — so a provider's counts never depend on which source happened
        to answer.  The result is the union of both sources: a DB row
        already represented in RAM (warmed at bootstrap or flushed by
        ``record``) is counted once, matched on its
        ``(latency_ms, success, cache_hit)`` signature, and every other
        DB row in the window is counted alongside the RAM records.  A
        local call therefore cannot hide stored activity — for a
        different provider, or for the same one.

        Signature matching is exact for warmed/flushed rows (the DB
        stores the same float/int values ``record`` was given); two
        distinct calls with identical signatures can collapse into one
        match, which under-counts by that overlap rather than
        double-counting or dropping a whole provider.
        """
        # Exact-second window: truncating to whole hours made any
        # sub-hour tracker window a zero-width DB window.
        window_seconds = (
            self._window if db_window_hours is None else db_window_hours * 3600
        )
        window_hours: int | float = (
            window_seconds // 3600 if window_seconds % 3600 == 0 else window_seconds / 3600
        )

        def ram_rows(records_by_provider: dict[str, list[CallRecord]]) -> list[dict]:
            return [
                {**self._summarize_records(p, recs), "window_hours": window_hours}
                for p, recs in sorted(records_by_provider.items())
            ]

        ram_records: dict[str, list[CallRecord]] = {}
        # Apply the requested cutoff to a COPY of the RAM records instead
        # of evicting with it: a db_window_hours narrower than the
        # tracker's retention window must only bound this response, not
        # destructively drop records that are still inside retention
        # (a RAM-only call has no DB copy to recover from, and a later
        # retention-wide summary must still see it). Eviction here is
        # therefore limited to records older than BOTH windows, which
        # keeps the lazy cleanup without letting a narrow query shrink
        # the tracker. Providers with no in-window records are dropped
        # from this answer: a list-for-all answer must not gain
        # zero-call providers.
        cutoff = time.monotonic() - window_seconds
        evict_window = max(window_seconds, self._window)
        for provider in list(self._calls):
            self._evict(provider, evict_window)
            recs = [
                r
                for r in self._calls.get(provider, deque())
                if r.timestamp >= cutoff
            ]
            if recs:
                ram_records[provider] = recs

        if not self._db:
            return ram_rows(ram_records)

        try:
            cutoff = (datetime.now(UTC) - timedelta(seconds=window_seconds)).isoformat()
            # julianday() both sides — see warm_from_db: space-format rows
            # (schema default datetime('now'), e.g. proactive_memory_hook
            # inserts that omit created_at) must not sort below the ISO
            # cutoff on the same calendar day.
            cursor = await self._db.execute(
                "SELECT provider, latency_ms, success, cache_hit "
                "FROM activity_log WHERE julianday(created_at) >= julianday(?) "
                "ORDER BY provider, julianday(created_at)",
                (cutoff,),
            )
            db_rows = await cursor.fetchall()
        except Exception:
            logger.debug("activity_log DB fallback query failed", exc_info=True)
            return ram_rows(ram_records)

        # DB rows already represented in RAM (one signature slot each)
        # are skipped; the rest belong to the union.
        ram_signatures: dict[str, Counter] = {
            provider: Counter(
                (r.latency_ms, r.success, r.cache_hit) for r in recs
            )
            for provider, recs in ram_records.items()
        }
        db_only: dict[str, list[CallRecord]] = defaultdict(list)
        for prov, latency_ms, success, cache_hit in db_rows:
            signature = (latency_ms, bool(success), bool(cache_hit))
            counter = ram_signatures.get(prov)
            if counter is not None and counter[signature] > 0:
                counter[signature] -= 1
                continue
            db_only[prov].append(
                CallRecord(0.0, latency_ms, bool(success), bool(cache_hit))
            )

        result: list[dict] = []
        for provider in sorted(set(ram_records) | set(db_only)):
            records = ram_records.get(provider, []) + db_only.get(provider, [])
            result.append(
                {**self._summarize_records(provider, records), "window_hours": window_hours}
            )
        return result

    def _provider_summary(self, provider: str) -> dict:
        self._evict(provider)
        return self._summarize_records(provider, self._calls.get(provider, deque()))

    @staticmethod
    def _summarize_records(provider: str, records) -> dict:
        total = len(records)
        if total == 0:
            return {
                "provider": provider,
                "calls": 0,
                "errors": 0,
                "error_rate": 0.0,
                "avg_latency_ms": 0.0,
                "p95_latency_ms": 0.0,
                "cache_hits": 0,
                "cache_hit_rate": 0.0,
            }

        errors = sum(1 for r in records if not r.success)
        cache_hits = sum(1 for r in records if r.cache_hit)

        # Latency stats — exclude cache hits (latency=0) for meaningful numbers
        latencies = sorted(r.latency_ms for r in records if not r.cache_hit)
        if latencies:
            avg_latency = sum(latencies) / len(latencies)
            p95_idx = max(0, int(len(latencies) * 0.95) - 1)
            p95_latency = latencies[p95_idx]
        else:
            avg_latency = 0.0
            p95_latency = 0.0

        return {
            "provider": provider,
            "calls": total,
            "errors": errors,
            "error_rate": round(errors / total, 4) if total else 0.0,
            "avg_latency_ms": round(avg_latency, 2),
            "p95_latency_ms": round(p95_latency, 2),
            "cache_hits": cache_hits,
            "cache_hit_rate": round(cache_hits / total, 4) if total else 0.0,
        }

    def _evict(self, provider: str, window_seconds: int | float | None = None) -> None:
        """Remove entries older than the window (default: the tracker's)."""
        window = self._window if window_seconds is None else window_seconds
        cutoff = time.monotonic() - window
        q = self._calls.get(provider)
        if q is None:
            return
        while q and q[0].timestamp < cutoff:
            q.popleft()
        if not q:
            del self._calls[provider]


# ---------------------------------------------------------------------------
# Instrumentation helpers — wrap any operation with timing + error tracking.
# These NEVER propagate tracker errors to the caller.
# ---------------------------------------------------------------------------


@contextmanager
def track_operation(
    tracker: ProviderActivityTracker | None,
    provider: str,
):
    """Sync context manager that times an operation and records it.

    Safe to use even if tracker is None (no-op). If tracker.record() itself
    raises, the error is logged at WARNING and swallowed — the caller's
    operation is never affected by tracker bugs.
    """
    if tracker is None:
        yield
        return
    t0 = time.monotonic()
    success = True
    try:
        yield
    except Exception:
        success = False
        raise
    finally:
        try:
            tracker.record(
                provider,
                latency_ms=(time.monotonic() - t0) * 1000,
                success=success,
            )
        except Exception:
            logger.warning(
                "ProviderActivityTracker.record() failed for %s",
                provider,
                exc_info=True,
            )


# GROUNDWORK(async-instrumentation): async callers (e.g., httpx-based
# providers, async DB operations) will use this when instrumented.
@asynccontextmanager
async def async_track_operation(
    tracker: ProviderActivityTracker | None,
    provider: str,
):
    """Async context manager that times an operation and records it.

    Same safety guarantees as track_operation — tracker errors never
    propagate to the caller.
    """
    if tracker is None:
        yield
        return
    t0 = time.monotonic()
    success = True
    try:
        yield
    except Exception:
        success = False
        raise
    finally:
        try:
            tracker.record(
                provider,
                latency_ms=(time.monotonic() - t0) * 1000,
                success=success,
            )
        except Exception:
            logger.warning(
                "ProviderActivityTracker.record() failed for %s",
                provider,
                exc_info=True,
            )
