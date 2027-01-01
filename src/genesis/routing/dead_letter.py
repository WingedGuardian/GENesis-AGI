"""Dead-letter queue for failed routing operations.

A record of failures, not a retry mechanism: rows are written when a provider
chain is exhausted, counted by the health snapshot and its alerts, and expired
by TTL. A row that is no longer pending is deleted ``FINISHED_RETENTION_DAYS``
days after it was written. Nothing re-dispatches a row. A replayed call's answer had no route back
to the caller that wanted it, so a caller that needs a retry keeps its own.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import aiosqlite

from genesis.db.crud import dead_letter as dl_crud
from genesis.observability.events import GenesisEventBus
from genesis.observability.types import Severity, Subsystem

# Sentinel status-reason suffix used when the orphan scan marks an item
# expired because its target_provider was dropped from config on reload.
# Kept distinct from the 72h age-based expiry reason so operators can tell
# the two apart in logs and audits.
ORPHAN_REASON_PROVIDER_REMOVED = "provider_removed_on_reload"

# Days a finished (expired or replayed) row is kept before it is deleted.
# Must be at least the widest range the dashboard's Errors view offers
# (genesis_errors.html, "7d"), or that view would lose rows it shows today.
FINISHED_RETENTION_DAYS = 7

logger = logging.getLogger(__name__)


class DeadLetterQueue:
    def __init__(self, db: aiosqlite.Connection, *, clock=None, event_bus: GenesisEventBus | None = None):
        self.db = db
        self._clock = clock or (lambda: datetime.now(UTC))
        self._event_bus = event_bus

    async def enqueue(
        self,
        operation_type: str,
        payload: str | dict,
        target_provider: str,
        failure_reason: str,
    ) -> str:
        """Add a failed operation to the dead-letter queue. Returns the ID."""
        item_id = str(uuid.uuid4())
        if isinstance(payload, dict):
            payload = json.dumps(payload)
        try:
            await dl_crud.create(
                self.db,
                id=item_id,
                operation_type=operation_type,
                payload=payload,
                target_provider=target_provider,
                failure_reason=failure_reason,
                created_at=self._clock().isoformat(),
            )
        except Exception:
            logger.error(
                "Dead letter enqueue FAILED — operation lost: type=%s provider=%s reason=%s",
                operation_type, target_provider, failure_reason, exc_info=True,
            )
            raise
        if self._event_bus:
            await self._event_bus.emit(
                Subsystem.ROUTING, Severity.WARNING,
                "dead_letter.enqueued",
                f"Dead-lettered {operation_type} for {target_provider}: {failure_reason}",
                item_id=item_id, provider=target_provider,
                operation=operation_type, reason=failure_reason,
            )
        return item_id

    async def scan_orphans_by_provider(
        self, active_providers: Iterable[str],
    ) -> int:
        """Expire pending items whose target_provider is no longer in config.

        When routing config is hot-reloaded and a provider is removed
        (contract ended, key rotated out, etc.), every pending DLQ item
        targeting that provider would otherwise sit pending until the
        age-based ``expire_old`` sweep catches it (up to 72h for a type with
        no shorter TTL). This method short-circuits that wait: on every
        config reload, run a single atomic SQL UPDATE that marks every
        pending item whose ``target_provider`` is not in the active provider
        set as expired in one round-trip, and returns the affected rows via
        ``RETURNING``.

        The SQL-side filter is deliberate: paginating via ``query_pending``
        would cap the scan at 50 items per call, silently leaving larger
        orphan batches to wait 72h for ``expire_old``. That defeats the
        whole purpose of the proactive feature.

        Args:
            active_providers: iterable of provider names currently in config.

        Returns:
            Count of orphans expired on this scan.
        """
        # Materialize once — used only for the SQL IN-list.
        active = list(set(active_providers))
        expired = await dl_crud.expire_orphans_by_provider(
            self.db, active_providers=active,
        )
        for item_id, target in expired:
            logger.info(
                "Expired dead letter %s: target_provider %r no longer "
                "in active config (%s)",
                item_id, target, ORPHAN_REASON_PROVIDER_REMOVED,
            )
        if expired and self._event_bus:
            await self._event_bus.emit(
                Subsystem.ROUTING, Severity.INFO,
                "dead_letter.orphans_expired",
                f"Expired {len(expired)} DLQ orphan(s) after config reload",
                count=len(expired), reason=ORPHAN_REASON_PROVIDER_REMOVED,
                orphan_ids=[item_id for item_id, _ in expired],
            )
        return len(expired)

    # Per-operation-type TTLs. Patterns matched against operation_type field.
    # More specific patterns checked first; fallback is the default max_age_hours.
    _OPERATION_TTL_HOURS: dict[str, int] = {
        "chain_exhausted:judge": 1,  # Stale scoring requests — worthless after minutes
        "chain_exhausted:": 6,       # Other chain exhaustions — moderate staleness
    }

    async def expire_old(self, max_age_hours: int = 72) -> int:
        """Mark pending items older than their TTL as 'expired'. Returns count.

        Uses per-operation-type TTLs where configured, falling back to
        max_age_hours for operations without a specific TTL. Loops through
        all pending items (query_pending returns paginated batches of 50).
        """
        now = self._clock()
        count = 0
        # Use a high limit to fetch all pending items at once.
        # Dead letter counts are bounded (~hundreds) so this is safe.
        # Avoids pagination issues with mixed per-type TTLs where fresh
        # long-TTL items on early pages could prevent reaching stale
        # short-TTL items on later pages.
        items = await dl_crud.query_pending(self.db, limit=10000)
        for item in items:
            op_type = item.get("operation_type", "")
            # Find matching TTL — longest prefix match
            ttl_hours = max_age_hours
            for pattern, hours in self._OPERATION_TTL_HOURS.items():
                if op_type.startswith(pattern):
                    ttl_hours = hours
                    break
            cutoff_iso = (now - timedelta(hours=ttl_hours)).isoformat()
            if item["created_at"] < cutoff_iso:
                await dl_crud.update_status(self.db, item["id"], status="expired")
                count += 1
        return count

    async def prune_finished(
        self, retention_days: int = FINISHED_RETENTION_DAYS
    ) -> dl_crud.PruneResult:
        """Delete finished rows created more than ``retention_days`` ago.

        Pending rows are never deleted: they leave ``pending`` only through
        ``expire_old`` or the orphan scan, and are deleted a retention period
        after they were written.
        """
        cutoff = (self._clock() - timedelta(days=retention_days)).isoformat()
        return await dl_crud.prune_finished(self.db, created_before=cutoff)

    async def get_pending_count(self, *, target_provider: str | None = None) -> int:
        """Count pending items, optionally filtered by provider."""
        return await dl_crud.count_pending(self.db, target_provider=target_provider)

    def _short_ttl_hours_for(self, operation_type: str) -> int | None:
        """The short self-heal TTL (hours) for an op_type, or None if it has none.

        Longest-prefix match against :attr:`_OPERATION_TTL_HOURS` — the SAME map
        ``expire_old`` uses. ``None`` means the type carries no short TTL, so for
        stuck-counting it is countable immediately (the 72h ``expire_old`` default
        is deliberately NOT treated as a short window here).
        """
        for pattern, hours in self._OPERATION_TTL_HOURS.items():
            if operation_type.startswith(pattern):
                return hours
        return None

    async def get_stuck_count(self) -> int:
        """Count pending items that are GENUINELY STUCK (for alerting).

        A pending item counts iff it is NOT a short-TTL self-healing type still
        inside its window: an item whose operation_type has a short TTL in
        ``_OPERATION_TTL_HOURS`` counts only once it is OLDER than that TTL (past
        its designed self-heal window ⇒ the expiry job is failing to clear it); an
        item with no short-TTL entry counts immediately (unchanged from the raw
        pending count — the 72h default is NOT applied as a gate, so long-lived
        types never regress). This stops a fresh burst of short-TTL, self-healing
        items (e.g. a ``chain_exhausted:judge`` batch, 1h TTL) from crying wolf on
        the critical DLQ-accumulation alert, while a genuine accumulation — or an
        aged, un-drained backlog — still trips it.
        """
        rows = await dl_crud.list_pending_type_age(self.db)
        now = self._clock()
        stuck = 0
        for op_type, created_at in rows:
            ttl_hours = self._short_ttl_hours_for(op_type or "")
            if ttl_hours is None:
                stuck += 1  # no short TTL → genuinely stuck from the moment pending
                continue
            cutoff = (now - timedelta(hours=ttl_hours)).isoformat()
            if (created_at or "") < cutoff:
                stuck += 1  # short-TTL type past its self-heal window → stuck
        return stuck
