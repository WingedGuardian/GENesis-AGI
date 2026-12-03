"""DeferredWorkQueue — high-level interface for deferring and draining work items."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta

import aiosqlite

from genesis.db.crud import deferred_work as crud

logger = logging.getLogger(__name__)

# ── Priority constants ───────────────────────────────────────────────────────

FOREGROUND = 10
URGENT_OUTREACH = 20
REFLECTION = 30
SCHEDULED = 40
MEMORY_OPS = 50
OUTREACH_DRAFT = 60
MORNING_REPORT = 70
SURPLUS = 80

# ── Staleness policy constants ───────────────────────────────────────────────

DRAIN = "drain"
REFRESH = "refresh"
DISCARD = "discard"
TTL = "ttl"

# ── Batch-worklist work types ────────────────────────────────────────────────
#
# Work types that are *scheduled bulk worklists*, not resilience-recovery work.
# The dream-cycle synthesis worklist (``dream_synthesis_slice``) enqueues ~500
# value-ranked slices weekly and drains a bounded budget PER DAY — so hundreds
# sit pending for days by design. That must NOT trip the ``queue:deferred_work``
# recovery-backlog depth alarm (which exists to catch genuinely-stuck recovery
# work), or the Sentinel fires a Tier-3 alarm on every awareness tick.
#
# Kept here (low-level) rather than in ``memory/dream_cycle`` so the observability
# snapshot can import it without a memory→observability dependency inversion.
# A drift-guard test pins this against ``dream_cycle.WORKLIST_WORK_TYPE``.
#
# ``entity_adjudication``: the reconcile sweep enqueues bursts of near-duplicate
# pairs (hundreds on first pass) that the hourly drainer works through at
# ~20/run by design — a deep-but-healthy backlog, not stuck recovery work.
# Excluded so those bursts don't page the deferred_recovery depth alarm.
BATCH_WORK_TYPES: frozenset[str] = frozenset({"dream_synthesis_slice", "entity_adjudication"})

# A batch worklist item pending longer than this is treated as genuinely stalled
# (the daily drain has broken) and folded BACK into the recovery-backlog count so
# it re-trips the depth alarm. One full weekly drain cycle (~5 days at 100/day for
# a 500-slice worklist) plus slack.
STALE_WORKLIST_DAYS: int = 8


class DeferredWorkQueue:
    """Queue for work items deferred due to degraded resilience state."""

    def __init__(
        self,
        db: aiosqlite.Connection,
        event_bus=None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._event_bus = event_bus
        self._clock = clock or (lambda: datetime.now(UTC))

    async def enqueue(
        self,
        work_type: str,
        call_site_id: str | None,
        priority: int,
        payload: str,
        reason: str,
        staleness_policy: str = DRAIN,
        staleness_ttl_s: int | None = None,
    ) -> str:
        """Enqueue a deferred work item. Returns the item ID."""
        now = self._clock().isoformat()
        item_id = str(uuid.uuid4())
        try:
            await crud.create(
                self._db,
                id=item_id,
                work_type=work_type,
                call_site_id=call_site_id,
                priority=priority,
                payload_json=payload,
                deferred_at=now,
                deferred_reason=reason,
                staleness_policy=staleness_policy,
                staleness_ttl_s=staleness_ttl_s,
                created_at=now,
            )
        except Exception:
            logger.error(
                "Deferred work enqueue FAILED — work lost: type=%s priority=%d reason=%s",
                work_type,
                priority,
                reason,
                exc_info=True,
            )
            return None
        logger.info(
            "Deferred work enqueued: type=%s priority=%d reason=%s id=%s",
            work_type,
            priority,
            reason,
            item_id,
        )
        return item_id

    async def next_pending(
        self, work_type: str | None = None, max_priority: int = 100
    ) -> dict | None:
        """Return the highest-priority pending item, or None.

        Pass ``work_type`` to filter to a single type — without it, a higher-priority
        item of another type head-of-line-blocks the caller (WS-6: a failed outreach
        item at priority 20 was blocking reflection retries at priority 30).
        """
        items = await crud.query_pending(
            self._db,
            work_type=work_type,
            max_priority=max_priority,
            limit=1,
        )
        return items[0] if items else None

    async def claim_pending(self, id: str) -> bool:
        """Claim a still-pending item and count one attempt."""
        return await crud.claim_pending(self._db, id, last_attempt_at=self._clock().isoformat())

    async def mark_processing(self, id: str) -> bool:
        """Mark an item as being processed."""
        now = self._clock().isoformat()
        return await crud.update_status(
            self._db,
            id,
            status="processing",
            last_attempt_at=now,
        )

    async def mark_completed(self, id: str) -> bool:
        """Mark an item as completed."""
        now = self._clock().isoformat()
        return await crud.update_status(
            self._db,
            id,
            status="completed",
            completed_at=now,
        )

    async def mark_discarded(self, id: str, reason: str) -> bool:
        """Mark an item as discarded."""
        now = self._clock().isoformat()
        return await crud.update_status(
            self._db,
            id,
            status="discarded",
            error_message=reason,
            completed_at=now,
        )

    async def expire_stuck_processing(self, max_age_hours: int = 2) -> int:
        """Reset items stuck in 'processing' back to 'pending'.

        Items get orphaned when the process is killed mid-execution
        (e.g., bridge restart). Returns count reset.
        """
        count = await crud.expire_stuck_processing(
            self._db,
            max_age_hours=max_age_hours,
        )
        if count > 0:
            logger.info(
                "Reset %d stuck processing items to pending (age > %dh)",
                count,
                max_age_hours,
            )
        return count

    async def expire_stale(self) -> int:
        """Apply staleness policies and expire stale items. Returns count expired."""
        now = self._clock().isoformat()
        count = await crud.expire_by_policy(self._db, now_iso=now)
        if count > 0:
            logger.info("Expired %d stale deferred work items", count)
        return count

    async def reset_to_pending(self, id: str) -> bool:
        """Reset an item back to pending after a failed processing attempt."""
        return await crud.update_status(self._db, id, status="pending")

    async def count_pending(self, work_type: str | None = None) -> int:
        """Count pending items, optionally filtered by work_type."""
        return await crud.count_pending(self._db, work_type=work_type)

    async def has_open(
        self, work_type: str, topic: str, category: str, signal_type: str | None
    ) -> bool:
        """True if an OPEN (pending/processing) item already exists for this FULL
        outreach identity (work_type, topic, category, signal_type). Dedup-at-defer
        guard — see ``crud.count_open_by_identity``.
        """
        return (
            await crud.count_open_by_identity(
                self._db,
                work_type=work_type,
                topic=topic,
                category=category,
                signal_type=signal_type,
            )
            > 0
        )

    async def count_worklist_pending(self) -> int:
        """Count pending batch-worklist items (dream synthesis etc.).

        The honest total of scheduled bulk work parked in the queue — exposed for
        display, deliberately NOT summed into the recovery-backlog depth alarm.
        """
        return await crud.count_pending_in(self._db, work_types=BATCH_WORK_TYPES)

    async def count_pending_split(
        self, stale_worklist_days: int = STALE_WORKLIST_DAYS
    ) -> dict[str, int]:
        """Measure total/recovery/worklist/stalled together using one clock read."""
        from datetime import timedelta

        cutoff = (self._clock() - timedelta(days=stale_worklist_days)).isoformat()
        return await crud.count_pending_split(
            self._db, work_types=BATCH_WORK_TYPES, stale_cutoff_iso=cutoff
        )

    async def count_recovery_pending(self, stale_worklist_days: int = STALE_WORKLIST_DAYS) -> int:
        """Count pending items that should trip the recovery-backlog depth alarm.

        Genuine resilience-recovery work always counts; batch worklist items are
        excluded unless they've been pending past ``stale_worklist_days`` (drain
        stalled → real backlog). See ``BATCH_WORK_TYPES``.
        """
        from datetime import timedelta

        cutoff = (self._clock() - timedelta(days=stale_worklist_days)).isoformat()
        return await crud.count_recovery_pending(
            self._db,
            batch_work_types=BATCH_WORK_TYPES,
            stale_cutoff_iso=cutoff,
        )

    async def supersede(self, work_type: str) -> int:
        """Delete all non-in-flight rows for a work_type (supersede a batch).

        Removes pending/completed/discarded/expired rows for ``work_type`` but
        leaves any ``processing`` item alone. For ephemeral batch worklists that
        a fresh producer run fully replaces (e.g. the weekly dream-cycle synthesis
        worklist). Returns the count removed.
        """
        return await crud.delete_by_work_type(
            self._db,
            work_type=work_type,
            exclude_status="processing",
        )

    async def replace_worklist(
        self,
        work_type: str,
        *,
        priority: int,
        payloads: Sequence[str],
        reason: str,
    ) -> tuple[int, Exception | None]:
        """Replace a worklist while preserving its claims and order.

        Returns the superseded count and any writer close error after commit.
        """
        now = self._clock()
        entries = [
            (str(uuid.uuid4()), payload, (now + timedelta(microseconds=rank)).isoformat())
            for rank, payload in enumerate(payloads)
        ]
        return await crud.replace_worklist(
            self._db, work_type=work_type, priority=priority, entries=entries,
            reason=reason, staleness_policy=DRAIN,
        )

    async def drain_by_priority(self, limit: int = 10) -> list[dict]:
        """Return up to `limit` pending items ordered by priority."""
        return await crud.drain_by_priority(self._db, limit=limit)
