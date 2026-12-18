"""Per-memory-id async locks — serialize concurrent mutations of ONE memory.

SQLite and Qdrant share no transaction, so operations on the same memory can
interleave and leave the two stores disagreeing:

- ``MemoryStore.delete()`` removes the point then cascades the SQLite rows;
- ``EmbeddingRecoveryWorker`` re-embeds a pending row then upserts the point;
- the reconcile lane re-reads a lying mirror then re-queues it for re-embed.

A delete landing *between* another path's "is this memory still here?" check and
its point write resurrects a vector the user deleted as a metadata-less ghost —
and ghosts DO surface in recall (the retriever assembles raw Qdrant payloads
without a metadata-existence join) until the reconcile lane sweeps them. These
process-local per-id locks make each memory's delete atomic against its
re-embed/requeue, closing that window within one process.

Each lock covers one ``memory_id``. The registry is process-local: the recovery
worker and reconcile lane run in genesis-server, but ``MemoryStore.delete()`` also runs in
the separate genesis-memory MCP process (``reference_delete``; ingest stale-point
cleanup), which this lock cannot serialize against — that cross-process window
is closed by the delete-intent tombstones (PR-2), not this lock. A crash
*between* the point write and the SQLite commit is likewise a separate (rare)
window covered by the reconcile lane.

Covers the delete-vs-{re-embed, reconcile-requeue} triad — the paths that can
resurrect a deleted vector — plus the standalone ``MemoryStore.supersede()``,
which holds BOTH its ids from validation through the mirror writes so a
concurrent delete or supersession of the successor cannot commit between its
check and its write. Deduplicated stores use that same path. Fresh
``store(supersedes=...)`` takes both locks, so it sees a recovery's
committed embedding status and mirrors deprecation if the vector exists.
The recovery releases the lock after its upsert and status publication settle.

Dream synthesis takes its new ID and all original IDs for publication. Entity
retirement holds both original and successor through the metadata commit and
vector mirror. Rollback takes one lock
at a time when restoring an original or removing a synthesis and its queue
row. Multi-ID writers use a shared sorted order. No caller acquires another
memory lock while it holds a set. Recovery embeds before taking its lock.

What a lock IS held across is the Qdrant mirror call — ``delete()`` has always
done this (retrieve + delete inside its lock) and ``supersede()`` now does it
holding two. That is bounded by the client timeout rather than unbounded, but
it is not free: a hung Qdrant blocks deletes of both ids for that long. An
earlier version of this paragraph claimed no lock was ever held across an
unbounded wait, which read as a guarantee that neither function kept.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from weakref import WeakValueDictionary

from anyio.lowlevel import checkpoint, checkpoint_if_cancelled

from genesis.db.request_database import settle_resource_task

# Weak values: a lock is GC'd once no coroutine holds it, so the registry never
# grows unbounded across a long-lived process. While a critical section runs,
# the ``async with`` expression holds a strong reference, so the entry cannot be
# collected mid-use and two callers for the same id observe the SAME lock.
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def memory_id_lock(memory_id: str) -> asyncio.Lock:
    """Return the process-local ``asyncio.Lock`` for *memory_id* (created on demand).

    Safe without a registry guard: this function performs NO awaits, so on the
    single-threaded event loop the get-or-create is atomic — no two callers can
    race to create competing locks for the same id.
    """
    lock = _locks.get(memory_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[memory_id] = lock
    return lock


@asynccontextmanager
async def lock_memory_ids(*memory_ids: str):
    """Acquire a set of memory locks once each, in the shared sorted order."""
    async with AsyncExitStack() as stack:
        for memory_id in sorted(set(memory_ids)):
            await stack.enter_async_context(memory_id_lock(memory_id))
        yield


async def write_memory_ids(db, write: Callable[[], Awaitable[T]], *memory_ids: str, commit: bool = True) -> Any:
    """Keep the ID locks through an admitted mutation and its SQLite commit."""
    async def publish() -> Any:
        try:
            return await write()
        finally:
            if commit:
                await db.commit()

    async with lock_memory_ids(*memory_ids):
        await checkpoint()
        task = asyncio.current_task()
        cancellations = task.cancelling()
        try:
            result = await settle_resource_task(asyncio.create_task(publish()))
        except Exception as exc:
            if task.cancelling() > cancellations:
                raise asyncio.CancelledError from exc
            await checkpoint_if_cancelled()
            raise
        await checkpoint_if_cancelled()
        return result
