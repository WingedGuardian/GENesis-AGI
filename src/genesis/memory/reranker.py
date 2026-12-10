"""Voyage AI rerank-2.5 — post-retrieval cross-encoder reranker.

Reranks memory candidates after RRF fusion using Voyage's cross-encoder
model, which scores (query, document) pairs by semantic relevance.
Operates on raw text — no embedding compatibility needed.

Graceful degradation: if the API is unavailable, unconfigured, or errors,
returns an empty list and the caller keeps original RRF scores.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from contextlib import suppress
from weakref import WeakValueDictionary

import httpx

from genesis.db.physical_work import PhysicalWork
from genesis.db.request_database import (
    BackgroundTaskCapacityError,
    RequestDatabase,
    spawn_database_task,
)

logger = logging.getLogger(__name__)

_VOYAGE_RERANK_URL = "https://api.voyageai.com/v1/rerank"
_DEFAULT_MODEL = "rerank-2.5"
_scrub_slots: WeakValueDictionary = WeakValueDictionary()


class ScrubberUnavailable(Exception):
    """The credential scrubber could not be loaded: nothing may be sent."""


def outbound_text(text: str, values: frozenset[str], *, limit: int | None = None) -> tuple[str | None, bool]:
    """Return scrubbed text, and whether a stored value caused a hold."""
    from genesis.memory.neighbour_labels import carries_value
    from genesis.transcript_analytics import scrub

    if carries_value(text, values):
        return None, True
    if not scrub.available():
        raise ScrubberUnavailable
    cleaned, failed = scrub.scrub_text(text)
    if failed or cleaned is None:
        return None, False
    # Redacting an unrelated field can reserialize structured text and turn an
    # escaped value into literal text. Check the actual outbound representation.
    if carries_value(cleaned, values):
        return None, True
    wire = cleaned[:limit]
    if len(wire) != len(cleaned) and carries_value(wire, values):
        return None, True
    return wire, False


async def run_outbound_scrub[T](db, scrub: Callable[[], T]) -> T:
    """Bound pure scrub work through physical completion, including timeouts."""
    loop = asyncio.get_running_loop()
    slots = _scrub_slots.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(4)
        _scrub_slots[loop] = slots
    if isinstance(db, RequestDatabase):
        async with slots:
            return await db.run_in_thread(scrub)

    await slots.acquire()
    work = PhysicalWork(scrub, (), {})
    # Keep admission if submission raises after starting the physical work.
    with suppress(Exception):
        work.submit()
    result = asyncio.create_task(work.result())

    def release(done: asyncio.Future) -> None:
        slots.release()
        if not done.cancelled():
            done.exception()  # the request may have timed out

    result.add_done_callback(release)
    return await asyncio.shield(result)


async def run_outbound_preparation(db, slots: asyncio.Semaphore, prepare, /, *args, **kwargs):
    """Admit optional work once and keep its lease until the task settles."""
    if slots.locked():
        raise BackgroundTaskCapacityError("outbound preparation is saturated")
    await slots.acquire()
    try:
        task = spawn_database_task(db, prepare(*args, **kwargs), name="recall-outbound-holdout")
    except BaseException:
        slots.release()
        raise
    task.add_done_callback(lambda _: slots.release())
    return await asyncio.shield(task)


def merged_order(candidates: list[str], reranked: list[str], held: set[str]) -> list[str]:
    """The rank order after a rerank that some candidates were held out of.

    Walks *candidates* in their original order: a held-out id stays where it
    is, every other slot takes the next id the reranker returned. Once those
    run out, only held-out ids continue; a sent candidate the reranker did not
    return is dropped, as it always was. With nothing held out the result is
    exactly *reranked*.
    """
    queue = [r for r in reranked if r not in held]
    out: list[str] = []
    for cid in candidates:
        if cid in held:
            out.append(cid)
        elif queue:
            out.append(queue.pop(0))
    out.extend(queue)  # a returned id outside *candidates*: keep it, as before
    return out


class VoyageReranker:
    """Post-retrieval reranker using Voyage AI rerank-2.5."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str = _DEFAULT_MODEL,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key or os.environ.get("API_KEY_VOYAGE")
        self._model = model
        self._client = client or httpx.AsyncClient(timeout=10.0)

    @property
    def enabled(self) -> bool:
        return bool(self._api_key)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def rerank(
        self,
        query: str,
        documents: list[dict[str, str]],
        *,
        top_k: int = 10,
    ) -> list[dict]:
        """Rerank documents by query relevance.

        Parameters
        ----------
        query:
            The search query.
        documents:
            List of ``{"id": memory_id, "text": content}`` dicts.
        top_k:
            Max results to return.

        Returns
        -------
        Sorted list of ``{"id": memory_id, "score": float}`` or
        empty list on any failure (caller should keep original order).
        """
        if not self._api_key or not documents:
            return []

        # Extract text for the API; preserve ID mapping by index
        texts = [d["text"] for d in documents]
        id_by_index = {i: d["id"] for i, d in enumerate(documents)}

        t0 = time.monotonic()
        try:
            resp = await self._client.post(
                _VOYAGE_RERANK_URL,
                json={
                    "model": self._model,
                    "query": query,
                    "documents": texts,
                    "top_k": top_k,
                },
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, dict) or not isinstance(data.get("data"), list):
                return []
            results = [
                {"id": id_by_index[item["index"]], "score": item["relevance_score"]}
                for item in data["data"]
                if item["index"] in id_by_index
            ]
        except httpx.HTTPStatusError as e:
            logger.warning(
                "Voyage rerank HTTP %d — degrading to RRF order",
                e.response.status_code,
            )
            return []
        except Exception:
            logger.warning(
                "Voyage rerank unavailable — degrading to RRF order",
                exc_info=True,
            )
            return []

        latency_ms = (time.monotonic() - t0) * 1000
        logger.debug(
            "Voyage rerank: %d docs → %d results in %.0fms",
            len(documents),
            len(results),
            latency_ms,
        )

        return results
