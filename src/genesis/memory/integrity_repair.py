"""Periodic cross-store reconcile — Phase 1 memory-integrity repair lane.

Phase 0 (``memory/integrity.py``) detects cross-store drift; the d0008 data
migration repaired what had accumulated, once. The residual lock-free
dual-write windows between SQLite and Qdrant mean drift slowly recurs — this
module is the recurring repair that makes the whole class self-healing,
regardless of which race/crash/legacy path produced an offender. It implements
the ``active`` mode that ``integrity_config`` reserved for Phase 1.

Repairs (d0008 semantics, ported to the runtime's async plane):

- **ghost point** (Qdrant point, no ``memory_metadata`` row): deleted ONLY when
  a completed delete of that id is on record (``delete_tombstones``) — a
  confirmed leftover. Its payload is exported to a date-stamped JSONL under
  ``~/.genesis/output/`` as a recovery net, then the point is deleted from the
  collection it actually lives in, then any stray SQLite rows keyed by the id
  are swept. A ghost with no delete on record may be a save whose metadata
  write was lost: it is kept and listed (``lost_save_candidates``), and takes
  none of the per-run repair budget. An open delete intent is left alone.
- **lying mirror** (``embedding_status='embedded'``, no point): re-queued for
  re-embedding via ``pending_embeddings.requeue_for_reembed`` so the existing
  ``EmbeddingRecoveryWorker`` rebuilds the real vector on its normal cycle
  (repair restores the vector — never relabels). A mirror with no recoverable
  FTS content is marked ``'failed'`` (honest vectorless state).

Safety rails:

- **Own, never-sampled enumeration.** Phase 0's report may be sampled or
  truncated; repair re-enumerates exactly (same set algebra) and acts only on
  what it proved itself.
- **Truncation asymmetry.** If the point scroll hits its budget, every scanned
  point is still genuinely present, so ghost classification (needs the
  COMPLETE ``memory_metadata`` id set — a full SQLite read) stays sound and
  ghost repair proceeds on the partial set. Mirror classification needs the
  COMPLETE point set (it proves vector ABSENCE), so mirror repair is SKIPPED
  under truncation — mirroring ``run_consistency_check``'s ``lying_mirror=-1``
  sentinel.
- **Min-age floor** (default 1h): the write path makes the point durable before
  its metadata row commits, and a delete is multi-step — a young offender is
  indistinguishable from an in-flight write/delete, so only offenders older
  than the floor are touched. A point with no ``created_at`` cannot be aged →
  never touched.
- **Per-run cap**: bounds nightly work; hitting it sets ``capped`` and logs
  loudly (no silent truncation of the work list).
- **Shared-connection writes.** All SQLite writes go through the runtime's
  serialized async connection — cooperative with live writers by construction
  (d0008's separate sync connection starved runtime writers for ~35s at boot;
  this lane must never do that). NEVER ``rollback()`` on the shared connection.
- **Dependency outage → ``skipped``**, touching nothing — an unreachable
  vector store must never read as "nothing needed repair".

The lane runs as the ``memory_reconcile`` job (04:40 local, see
``runtime/init/memory_integrity.py``) only when ``effective_mode() ==
'active'``; each run persists a ``memory_reconcile_runs`` audit row.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.db.connection import open_ro_connection
from genesis.db.crud import deferred_work as deferred_crud
from genesis.db.crud import pending_embeddings as pending_crud
from genesis.memory import delete_tombstones
from genesis.memory._locks import memory_id_lock
from genesis.memory.integrity import _scroll_all_points
from genesis.qdrant import collections as qdrant_ops

logger = logging.getLogger(__name__)

_SAMPLE_CAP = 25  # offender-id samples kept in the run details
_SWEEP_COMMIT_EVERY = 50  # ghost stray-row sweep: commit cadence on the shared conn


@dataclass
class ReconcileResult:
    """One reconcile run's outcome — persisted by the job as an audit row."""

    status: str  # ok | partial | skipped
    ghosts_deleted: int = 0
    ghost_delete_failed: int = 0
    mirrors_requeued: int = 0
    mirrors_skipped_no_content: int = 0
    tombstones_drained: int = 0  # populated by the tombstone drain (PR-2)
    truncated: bool = False
    capped: bool = False
    duration_ms: int = 0
    details: dict = field(default_factory=dict)
    unknown_reason: str | None = None


def _export_path(export_dir: Path, now: datetime) -> Path:
    # Date-stamped (NOT append-forever): a single append-only file refreshes its
    # mtime on every run, so disk_hygiene's age-based prune would never fire.
    return export_dir / f"memory_reconcile_ghost_export-{now.strftime('%Y%m%d')}.jsonl"


def _export_ghosts(
    qdrant_client, ghosts: list[tuple[str, str]], path: Path, now_iso: str
) -> set[str]:
    """Append each ghost's full payload to the export JSONL before deletion.

    Sync (runs via to_thread). Returns the set of point ids whose payload was
    SUCCESSFULLY captured — the export is the recovery net for an irreversible
    point delete, so a ghost whose ``retrieve`` raised (or returned nothing) is
    NOT in the returned set and the caller must NOT delete it: deleting content
    we failed to preserve would silently destroy the only copy. A skipped ghost
    is simply retried on the next run.
    """
    exported_ok: set[str] = set()
    if not ghosts:
        return exported_ok
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for pid, coll in ghosts:
            try:
                got = qdrant_client.retrieve(
                    collection_name=coll, ids=[pid], with_payload=True, with_vectors=False
                )
            except Exception:
                logger.warning("reconcile: ghost export retrieve failed for %s", pid, exc_info=True)
                continue  # not exported → caller leaves it for next run
            if not got:
                # Point vanished between enumeration and export — the export would
                # capture only a null. Treat as an export failure: do NOT authorize
                # the delete+sweep (which could still destroy stray FTS/pending
                # content that IS present). Leave it for the next run.
                logger.warning("reconcile: ghost %s absent at export time — deferring", pid)
                continue
            payload = got[0].payload
            fh.write(
                json.dumps(
                    {
                        "exported_at": now_iso,
                        "point_id": pid,
                        "collection": coll,
                        "action": "confirmed_delete_leftover",
                        "payload": payload,
                    }
                )
                + "\n"
            )
            exported_ok.add(pid)
    return exported_ok


async def _delete_record(db, pid: str) -> str:
    """The delete record for *pid*: ``open``, ``completed`` or ``none``."""
    if await delete_tombstones.has_open_tombstone(db, memory_id=pid):
        return "open"
    if await delete_tombstones.has_completed_tombstone(db, memory_id=pid):
        return "completed"
    return "none"


async def _full_text_present(db, pid: str) -> bool:
    cursor = await db.execute("SELECT 1 FROM memory_fts WHERE memory_id = ? LIMIT 1", (pid,))
    return await cursor.fetchone() is not None


async def _ids_with_full_text(db, ids: list[str]) -> set[str]:
    """The subset of *ids* that still have a memory_fts row (one scan per chunk)."""
    found: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        cursor = await db.execute(
            f"SELECT DISTINCT memory_id FROM memory_fts WHERE memory_id IN ({','.join('?' * len(chunk))})",  # noqa: S608 - placeholders only
            chunk,
        )
        found.update(str(r[0]) for r in await cursor.fetchall())
    return found


async def _ids_with_metadata(db, ids: list[str]) -> set[str]:
    """The subset of *ids* that have a memory_metadata row."""
    found: set[str] = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        cursor = await db.execute(
            f"SELECT memory_id FROM memory_metadata WHERE memory_id IN ({','.join('?' * len(chunk))})",  # noqa: S608 - placeholders only
            chunk,
        )
        found.update(str(r[0]) for r in await cursor.fetchall())
    return found


async def _metadata_present(db, pid: str) -> bool:
    cursor = await db.execute("SELECT 1 FROM memory_metadata WHERE memory_id = ?", (pid,))
    return await cursor.fetchone() is not None


async def _confirmed_leftover(db, pid: str) -> bool:
    """Re-check, under the id lock, that *pid* is still a licensed delete: no
    metadata, no full text (the memory may have been saved again), and a
    completed record."""
    if await _metadata_present(db, pid) or await _full_text_present(db, pid):
        return False
    return await _delete_record(db, pid) == "completed"


async def run_reconcile(
    *,
    db,
    qdrant_client,
    db_path: str | None = None,
    min_age_seconds: int = 3600,
    max_repairs_per_run: int = 500,
    max_points: int = 500_000,
    export_dir: Path | None = None,
    now: datetime | None = None,
    delete_memory=None,
) -> ReconcileResult:
    """Enumerate and repair aged cross-store offenders. Returns the run outcome.

    ``db`` is the runtime's shared serialized aiosqlite connection (all writes);
    enumeration reads go through a WAL-aware read-only connection so the write
    lock is never held across the scan. ``now`` is injectable for tests.

    ``delete_memory`` is an async callable ``(memory_id) -> dict`` — in
    production ``rt.memory_store.delete`` — used to DRAIN open delete-intent
    tombstones (``memory/delete_tombstones.py``) before classification: each
    open tombstone's delete is re-attempted through the full store cascade
    (which takes the per-id lock itself). Ids attempted this run are EXCLUDED
    from the ghost/mirror sets — a memory whose delete is in flight must never
    be re-embedded, and its just-deleted point must not be double-processed.
    None (store unavailable on a degraded boot) skips the drain loudly.
    """
    start = time.monotonic()
    now_dt = now or datetime.now(UTC)
    cutoff = (now_dt - timedelta(seconds=min_age_seconds)).isoformat()
    export_dir = export_dir or (Path.home() / ".genesis" / "output")

    # ── Drain delete-intent tombstones FIRST (before any classification) ──
    tombstones_drained = 0
    tombstones_failed = 0
    tombstones_skipped_no_deleter = 0
    tombstone_attempted: set[str] = set()
    tombstone_query_failed = False
    try:
        tombstone_rows = await deferred_crud.query_pending(
            db, work_type=delete_tombstones.WORK_TYPE, limit=max(1, int(max_repairs_per_run))
        )
    except Exception:
        # Must NOT read as a healthy run (Codex #1270 P2): with an empty
        # worklist substituted silently, a persistent queue/schema problem
        # would leave requested deletions pending forever while every audit
        # row says ok. Flag it → status becomes partial.
        logger.warning("reconcile: tombstone query failed — skipping drain", exc_info=True)
        tombstone_query_failed = True
        tombstone_rows = []
    now_iso_drain = now_dt.isoformat()
    for row in tombstone_rows:
        mid = delete_tombstones.memory_id_from_row(row)
        if not mid:
            # completed_at makes the terminal row prunable (prune_terminal
            # skips NULL-completed_at rows — they'd accumulate forever).
            await deferred_crud.update_status(
                db,
                row["id"],
                status="discarded",
                error_message="corrupt payload_json",
                completed_at=now_iso_drain,
            )
            continue
        if mid in tombstone_attempted:
            # Duplicate open row for an id already handled THIS run (the
            # multi-process enqueue dedup is best-effort, so dups can exist).
            # If the attempt succeeded, complete_open_tombstones below already
            # closed this row — re-processing would re-open a completed row
            # and double-count the drain; if it failed, retrying now would
            # fail identically. Skip either way.
            continue
        if delete_memory is None:
            tombstones_skipped_no_deleter += 1
            tombstone_attempted.add(mid)  # still never classify an intent-marked id
            continue
        tombstone_attempted.add(mid)
        await deferred_crud.update_status(
            db, row["id"], status="processing", last_attempt_at=now_iso_drain
        )
        outcome: dict | None = None
        try:
            outcome = await delete_memory(mid)
        except Exception:
            logger.warning("reconcile: tombstone delete raised for %s", mid, exc_info=True)
        if outcome is not None and not outcome.get("deferred"):
            # Full cascade completed — close EVERY open row for this id (this
            # one is 'processing', duplicates are 'pending'; both close here).
            # In production store.delete's own close-out (step 7) already did
            # this; repeating it covers test doubles and mid-loop races, and
            # is idempotent.
            await delete_tombstones.complete_open_tombstones(db, memory_id=mid)
            tombstones_drained += 1
        else:
            # Qdrant still unreachable (deferred again) or the delete raised —
            # back to pending so the next run retries; attempts was already
            # bumped by the processing transition. DELIBERATELY no attempts
            # cap: a delete intent must never be silently dropped (the memory
            # would survive its own deletion). A poisoned intent stays visible
            # as status=partial + tombstones_failed with a growing attempts
            # count — that is the operator signal to intervene.
            await deferred_crud.update_status(
                db,
                row["id"],
                status="pending",
                error_message="drain re-attempt did not complete",
            )
            tombstones_failed += 1
    if tombstones_skipped_no_deleter:
        logger.warning(
            "reconcile: %d open tombstone(s) but no delete callable (degraded boot?) — "
            "drain deferred to next run",
            tombstones_skipped_no_deleter,
        )

    # ── Enumerate: Qdrant point set (with ages) across both collections ──
    points: dict[str, tuple[str, str]] = {}  # pid -> (created_at, collection)
    truncated = False
    try:
        for collection in qdrant_ops.COLLECTIONS:
            present, _dep, trunc, ages = await _scroll_all_points(
                qdrant_client,
                collection=collection,
                max_points=max_points,
                collect_created_at=True,
            )
            for pid in present:
                points[pid] = (ages.get(pid, ""), collection)
            truncated = truncated or trunc
    except Exception as exc:
        logger.warning("reconcile: Qdrant enumeration failed — skipping run", exc_info=True)
        return ReconcileResult(
            status="skipped",
            unknown_reason=f"qdrant_unavailable: {type(exc).__name__}",
            duration_ms=int((time.monotonic() - start) * 1000),
        )

    # ── Enumerate: metadata (complete, read-only connection) ──
    ro = await open_ro_connection(db_path) if db_path else await open_ro_connection()
    try:
        cursor = await ro.execute(
            "SELECT memory_id, created_at, embedding_status, collection FROM memory_metadata"
        )
        meta_rows = await cursor.fetchall()
    finally:
        await ro.close()
    meta_ids = {str(r[0]) for r in meta_rows}

    # tombstone_attempted ids are excluded from BOTH sets: their delete was
    # (re-)attempted this run, so a lingering point is mid-cascade (not a
    # ghost verdict) and a lingering metadata row must never be re-embedded.
    ghosts = [
        (pid, coll)
        for pid, (created, coll) in points.items()
        if pid not in meta_ids and pid not in tombstone_attempted and created and created < cutoff
    ]
    if truncated:
        # Vector ABSENCE cannot be proven from a partial point set — a mirror
        # verdict would be unsound. Ghosts stay sound (meta_ids is complete).
        mirrors: list[tuple[str, str]] = []
    else:
        mirrors = [
            (str(mid), str(coll) if coll else "episodic_memory")
            for mid, created, status, coll in meta_rows
            if status == "embedded"
            and str(mid) not in points
            and str(mid) not in tombstone_attempted
            and created
            and str(created) < cutoff
        ]

    # ── Classify ghosts by the delete record: only a completed delete licenses
    # removing a point. No record → a possible lost save, kept and listed.
    # Each record set is read once, whatever the ghost count. ──
    tombstone_lookup_failed = False
    try:
        open_ids = await delete_tombstones.open_tombstone_ids(db)
        done_ids = await delete_tombstones.completed_tombstone_ids(db)
        records = {
            pid: "open" if pid in open_ids else "completed" if pid in done_ids else "none"
            for pid, _ in ghosts
        }
    except Exception:
        logger.warning("reconcile: delete-record lookup failed — no ghost deleted", exc_info=True)
        tombstone_lookup_failed = True
        records = {}
    candidates = [pid for pid, _ in ghosts if records.get(pid) == "none"]
    open_record_ghosts = sum(1 for r in records.values() if r == "open")
    ghosts = [(pid, coll) for pid, coll in ghosts if records.get(pid) == "completed"]
    # A licensed leftover whose full text is still there is kept and listed
    # (it may have come back); sorting it out BEFORE the budget means kept
    # leftovers can never take the slots mirror repair needs. The under-lock
    # re-check below stays the final guard.
    leftover_kept_fts: list[str] = []
    full_text_lookup_failed = False
    if ghosts:
        try:
            with_text = await _ids_with_full_text(db, [pid for pid, _ in ghosts])
            # Metadata back as well means an ordinary memory, not a leftover:
            # neither listed nor deleted (the snapshot above may be stale).
            kept = [pid for pid, _ in ghosts if pid in with_text]
            back = await _ids_with_metadata(db, kept) if kept else set()
        except Exception:
            logger.warning("reconcile: full-text lookup failed — no ghost deleted", exc_info=True)
            full_text_lookup_failed = True
            ghosts = []
        else:
            leftover_kept_fts = [pid for pid in kept if pid not in back]
            ghosts = [(pid, coll) for pid, coll in ghosts if pid not in with_text]
    if candidates:
        logger.warning(
            "reconcile: kept %d metadata-less point(s) with no delete on record "
            "(possible lost saves)",
            len(candidates),
        )

    # ── Per-run cap (leftovers first — pure cleanup; mirrors restore recall;
    # listed candidates take none of it) ──
    capped = False
    work_budget = max(1, int(max_repairs_per_run))
    if len(ghosts) + len(mirrors) > work_budget:
        capped = True
        logger.warning(
            "reconcile: work list capped at %d (found %d ghosts + %d mirrors) — "
            "remainder left for the next run",
            work_budget,
            len(ghosts),
            len(mirrors),
        )
        if len(ghosts) >= work_budget:
            ghosts, mirrors = ghosts[:work_budget], []
        else:
            mirrors = mirrors[: work_budget - len(ghosts)]

    details: dict = {
        "ghost_sample": [pid for pid, _ in ghosts[:_SAMPLE_CAP]],
        "mirror_sample": [mid for mid, _ in mirrors[:_SAMPLE_CAP]],
        # Full counts (the sample is capped); None = unknown, the lookup failed.
        "lost_save_candidates": None if tombstone_lookup_failed else len(candidates),
        "lost_save_sample": candidates[:_SAMPLE_CAP],
        "open_record_ghosts": None if tombstone_lookup_failed else open_record_ghosts,
    }
    if truncated:
        details["mirrors_skipped_truncated"] = True

    # ── Repair: ghosts (export → point delete + stray-row sweep, per id) ──
    ghost_delete_failed = 0
    ghost_export_skipped = 0
    deleted: list[str] = []
    if ghosts:
        now_iso = now_dt.isoformat()
        export_path = _export_path(export_dir, now_dt)

        # Each ghost's point delete + stray-row sweep runs UNDER the per-id lock,
        # so the recovery worker (which may hold a 'pending' queue row for this id
        # and takes the same lock) cannot upsert the point back between our delete
        # and our sweep — which would strand a vector-only ghost. A ghost has no
        # metadata row by definition, so the sweep is a completeness no-op in the
        # normal case. Shared serialized connection, periodic commit, never rollback.
        try:
            for i, (pid, coll) in enumerate(ghosts, 1):
                async with memory_id_lock(pid):
                    try:
                        if not await _confirmed_leftover(db, pid):
                            # metadata or full text came back, or the record changed.
                            # A licensed leftover kept only because its full text is
                            # still there is listed: it may be a deleted memory or one
                            # that came back, and someone has to decide.
                            if not await _metadata_present(db, pid) and await _full_text_present(
                                db, pid
                            ):
                                leftover_kept_fts.append(pid)
                            continue
                    except Exception:
                        logger.warning(
                            "reconcile: delete-record re-check failed for %s", pid, exc_info=True
                        )
                        tombstone_lookup_failed = True
                        continue
                    # Export is a PRECONDITION for deletion, written only for a
                    # point about to go: one whose payload could not be captured
                    # keeps its point (the only copy) and is retried next run.
                    if pid not in await asyncio.to_thread(
                        _export_ghosts, qdrant_client, [(pid, coll)], export_path, now_iso
                    ):
                        ghost_export_skipped += 1
                        continue
                    try:
                        await asyncio.to_thread(
                            qdrant_ops.delete_point, qdrant_client, collection=coll, point_id=pid
                        )
                    except Exception:
                        logger.warning(
                            "reconcile: ghost point delete failed for %s — left for next run",
                            pid,
                            exc_info=True,
                        )
                        ghost_delete_failed += 1
                        continue
                    await db.execute("DELETE FROM memory_fts WHERE memory_id = ?", (pid,))
                    await db.execute(
                        "DELETE FROM memory_links WHERE source_id = ? OR target_id = ?", (pid, pid)
                    )
                    await db.execute("DELETE FROM pending_embeddings WHERE memory_id = ?", (pid,))
                    await db.execute("DELETE FROM entity_mentions WHERE memory_id = ?", (pid,))
                    deleted.append(pid)
                if i % _SWEEP_COMMIT_EVERY == 0:
                    await db.commit()
            await db.commit()
        finally:
            if deleted:
                # This sweep deletes memory_links rows directly (no CRUD), and this
                # module previously contained zero invalidations — the cached graph
                # kept ghost edges until an unrelated write refreshed it. The other
                # of the two known invalidation gaps (issue #1641). Once per sweep,
                # not per row: invalidation is a flag flip, rebuild happens lazily.
                # finally-scoped: a raise mid-loop after a periodic commit leaves
                # earlier deletions DURABLE — the cache must go dirty even on a
                # partial sweep (CodeRabbit Major, PR #1725).
                try:
                    from genesis.memory.graph import invalidate_graph_cache

                    invalidate_graph_cache()
                except ImportError:
                    pass

    # ── Repair: mirrors (re-read → requeue for re-embed) ──
    mirrors_requeued = 0
    mirrors_skipped_no_content = 0
    for mid, coll in mirrors:
        # Hold the per-memory-id lock across the re-read → requeue so a
        # concurrent MemoryStore.delete() of this memory cannot land between the
        # status=='embedded' check and the requeue insert (which would resurrect
        # a memory the user just deleted). The re-read is still authoritative:
        # if the memory was deleted (row gone) or changed (status no longer
        # 'embedded') BEFORE we take the lock, we skip — never resurrect or
        # double-queue. Same lock the delete/re-embed paths take (memory/_locks).
        async with memory_id_lock(mid):
            cursor = await db.execute(
                "SELECT created_at, confidence, embedding_status FROM memory_metadata "
                "WHERE memory_id = ?",
                (mid,),
            )
            mrow = await cursor.fetchone()
            if mrow is None or mrow[2] != "embedded":
                continue
            meta_created_at, confidence = mrow[0], mrow[1]
            cursor = await db.execute(
                "SELECT content, tags FROM memory_fts WHERE memory_id = ?", (mid,)
            )
            frow = await cursor.fetchone()
            content = frow[0] if frow else None
            if not content:
                # No recoverable content → cannot re-embed. Stop the mirror lying
                # 'embedded' (honest vectorless state).
                await db.execute(
                    "UPDATE memory_metadata SET embedding_status = 'failed' WHERE memory_id = ?",
                    (mid,),
                )
                await db.commit()
                mirrors_skipped_no_content += 1
                continue
            # memory_fts stores tags space-separated; the queue stores them
            # comma-separated (the worker rebuilds facet payload keys from that).
            tags = ",".join((frow[1] or "").split()) or None
            requeued = await pending_crud.requeue_for_reembed(
                db,
                memory_id=mid,
                content=content,
                tags=tags,
                memory_type="knowledge" if coll == "knowledge_base" else "episodic",
                collection=coll,
                created_at=str(meta_created_at) if meta_created_at else now_dt.isoformat(),
                confidence=confidence,
            )
            # False = the statement's own metadata/tombstone guard refused (a
            # cross-process delete won the race after our re-read) — correctly
            # not requeued, don't count it as repaired.
            if requeued:
                mirrors_requeued += 1

    if ghost_export_skipped:
        # Ghosts whose export failed were left undeleted (retried next run) —
        # surface it so a persistent export failure is visible, not silent.
        details["ghost_export_skipped"] = ghost_export_skipped
    if tombstones_failed:
        details["tombstones_failed"] = tombstones_failed
    if tombstones_skipped_no_deleter:
        details["tombstones_skipped_no_deleter"] = tombstones_skipped_no_deleter
    if tombstone_query_failed:
        details["tombstone_query_failed"] = True
    details["leftover_kept_fts_present"] = None if full_text_lookup_failed else len(leftover_kept_fts)
    details["leftover_kept_sample"] = leftover_kept_fts[:_SAMPLE_CAP]
    if tombstone_lookup_failed:
        details["tombstone_lookup_failed"] = True
    if full_text_lookup_failed:
        details["full_text_lookup_failed"] = True
    status = (
        "partial"
        if (
            ghost_delete_failed
            or ghost_export_skipped
            or capped
            or truncated
            or tombstones_failed
            or tombstones_skipped_no_deleter
            or tombstone_query_failed
            or tombstone_lookup_failed
            or full_text_lookup_failed
        )
        else "ok"
    )
    result = ReconcileResult(
        status=status,
        ghosts_deleted=len(deleted),
        ghost_delete_failed=ghost_delete_failed,
        mirrors_requeued=mirrors_requeued,
        mirrors_skipped_no_content=mirrors_skipped_no_content,
        tombstones_drained=tombstones_drained,
        truncated=truncated,
        capped=capped,
        duration_ms=int((time.monotonic() - start) * 1000),
        details=details,
    )
    if deleted or mirrors_requeued or mirrors_skipped_no_content or ghost_delete_failed:
        logger.info(
            "reconcile: deleted %d ghost points (%d failures), re-queued %d mirrors, "
            "%d mirrors marked failed (no content)%s%s",
            len(deleted),
            ghost_delete_failed,
            mirrors_requeued,
            mirrors_skipped_no_content,
            " [truncated: mirrors skipped]" if truncated else "",
            " [capped]" if capped else "",
        )
    return result
