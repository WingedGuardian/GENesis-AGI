"""J-9 daily eval batch — LLM-judged memory relevance scoring.

Runs as a surplus task. For each recall_fired event from the past 24h,
asks a cheap model to judge whether each recalled memory was relevant
to the query. Stores recall_relevance events.

Routes through the Genesis LLM router (call site "judge") to use whatever
provider is available — no hardcoded model dependency.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from genesis.db.credential_index import contains_credential_tag, tag_values
from genesis.db.crud import j9_eval
from genesis.eval.j9_hooks import RECALL_QUERY_CAP
from genesis.eval.scorers import judge_served_model
from genesis.qdrant.collections import COLLECTIONS
from genesis.routing.types import BeforeAttemptError
from genesis.surplus.types import ExecutorResult, SurplusTask

if TYPE_CHECKING:
    import aiosqlite
    from qdrant_client import QdrantClient

    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# Max concurrent judge calls. Mirrors knowledge.distillation's
# _MAX_CONCURRENT_CHUNKS=4. The real throughput cap is the per-provider rate
# gate (judge chain → openrouter-deepseek-v4 @ 20 RPM = 3s/dispatch); the
# semaphore just bounds in-flight coroutines (≈ response_latency/interval),
# so going higher only queues on the rate-gate lock.
_MAX_CONCURRENT_JUDGES = 4
_RELEVANCE_DOCUMENT_CAP = 1000

# Internal wall-clock budget for one batch run. Chosen to sit comfortably below
# the surplus "running" reaper threshold (2h, surplus/queue.py:recover_stuck
# older_than_hours=2) so a slow run returns a graceful partial instead of being
# killed and retried-from-scratch. A healthy run finishes in ~25 min (rate-gate
# bound), so this only bites under a degraded provider — exactly when a partial
# (resumed next run via checkpointing) beats a hard kill.
_BATCH_DEADLINE_S = 90 * 60

# Upper bound for the checkpoint lookback query. Generous so historical
# duplicates from prior failed attempts are all captured and skipped.
_CHECKPOINT_QUERY_LIMIT = 10000

def _text_overlap(memory_text: str, reference_text: str, min_phrases: int = 2) -> bool:
    """Check if memory content appears in reference text via trigram overlap.

    Extracts 3-word phrases from memory_text and checks if at least
    min_phrases appear in reference_text. This is a cheap proxy for
    "was this memory used?" without LLM judgment.
    """
    words = memory_text.split()
    if len(words) < 3:
        # Short memory: check if the whole thing appears
        return memory_text.strip() in reference_text

    trigrams = [" ".join(words[i:i + 3]) for i in range(len(words) - 2)]
    matches = sum(1 for t in trigrams if t in reference_text)
    return matches >= min_phrases


# Version of the relevance-judge prompt below, stamped into every
# recall_relevance event so the aggregator can mark a judge change as a
# series break (precision@k is judge-rated — a reworded prompt shifts the
# series without any retrieval change). BUMP THIS whenever _RELEVANCE_PROMPT
# changes materially. Events predating this stamp read as "unversioned".
_RELEVANCE_PROMPT_VERSION = "1"

_RELEVANCE_PROMPT = """\
You are judging whether a recalled memory is relevant to a query.

Query: {query}

Memory content: {memory_content}

Rate the relevance from 0.0 (completely irrelevant) to 1.0 (highly relevant).
A memory is relevant if it provides useful context, background, or information
that would help someone respond to the query.

Respond with ONLY a JSON object: {{"relevance": <float>, "rationale": "<brief reason>"}}"""


class J9EvalBatchExecutor:
    """Surplus executor for J9_EVAL_BATCH tasks.

    Scores memory recall relevance for the past 24 hours.
    """

    def __init__(
        self,
        *,
        db: aiosqlite.Connection | None = None,
        router: Router | None = None,
        qdrant: QdrantClient | None = None,
    ) -> None:
        self._db = db
        self._router = router
        self._qdrant = qdrant

    async def execute(self, task: SurplusTask) -> ExecutorResult:
        if self._db is None:
            return ExecutorResult(success=False, error="no db connection")

        now = datetime.now(UTC)
        since = (now - timedelta(hours=24)).isoformat()
        until = now.isoformat()
        deadline = time.monotonic() + _BATCH_DEADLINE_S

        recall_events = await j9_eval.get_events(
            self._db,
            dimension="memory",
            event_type="recall_fired",
            since=since,
            until=until,
            limit=200,
        )

        if not recall_events:
            return ExecutorResult(
                success=True,
                content="J9 eval batch: no recall events in past 24h",
            )

        # Checkpoint: skip (recall_event, memory) pairs already judged in this
        # window. Makes a reaper-retried run RESUME instead of restarting from
        # scratch, and eliminates the duplicate recall_relevance events that
        # prior restart-from-scratch retries produced.
        already_judged = await self._judged_pairs(
            since, until, event_type="recall_relevance",
        )

        # Build the judgment worklist (skipping already-judged pairs).
        worklist: list[tuple[dict, str, str, int]] = []
        for event in recall_events:
            metrics = event.get("metrics", {})
            query = metrics.get("query", "")
            memory_ids = metrics.get("memory_ids", [])
            if not query or not memory_ids:
                continue
            # rank = the memory's position in this recall's memory_ids[:5] (1-5),
            # persisted per relevance event so the aggregator computes MRR by
            # retrieval rank — not by concurrent-insert / DB (timestamp DESC) order.
            for rank, mid in enumerate(memory_ids[:5], 1):  # Cap at top-5 per recall
                if (event["id"], mid) in already_judged:
                    continue
                worklist.append((event, query, mid, rank))

        scored = 0
        errors = 0
        deferred = 0
        clipped_queries = 0
        held_out = 0
        check_failed = 0
        sem = asyncio.Semaphore(_MAX_CONCURRENT_JUDGES)

        async def _judge_and_store(
            index: int, event: dict, query: str, mid: str, rank: int,
        ) -> None:
            from genesis.memory.corrective import (
                OutboundRejected,
                prepare_outbound,
                require_prepared_outbound,
            )

            nonlocal scored, errors, deferred, clipped_queries, held_out, check_failed
            # Deadline check before acquiring a slot — past the budget, defer
            # the rest to the next (checkpointed) run rather than risk the
            # 2h reaper.
            if time.monotonic() > deadline:
                deferred += 1
                return
            async with sem:
                if time.monotonic() > deadline:
                    deferred += 1
                    return
                # The stored prefix cannot distinguish a complete query from
                # a credential value cut in half at recording time.
                if len(query) >= RECALL_QUERY_CAP:
                    clipped_queries += 1
                    return
                content = await self._get_memory_content(mid)
                if not content:
                    return
                item = {"memory_id": mid, "content": content}
                outbound = await prepare_outbound(
                    self._db, query, [item],
                    query_cap=RECALL_QUERY_CAP, document_cap=_RELEVANCE_DOCUMENT_CAP,
                    vector_tag_hold=self._vector_has_credential_tag,
                )
                if outbound is None:
                    check_failed += 1
                    return
                query_out, (text,) = outbound
                if text is None:
                    held_out += 1
                    return
                if time.monotonic() > deadline:
                    deferred += 1
                    return
                # chain_offset rotates the judge provider chain per item so
                # concurrent calls spread across providers (same pattern as
                # knowledge.distillation).
                async def authorize(prompt: tuple[str, str]) -> None:
                    await require_prepared_outbound(
                        self._db, query, item, query_out, text,
                        query_cap=RECALL_QUERY_CAP, document_cap=_RELEVANCE_DOCUMENT_CAP, wire_prompt=prompt,
                        vector_tag_hold=self._vector_has_credential_tag,
                    )

                try:
                    relevance, rationale, model_used, served_model = await self._judge_relevance(
                        query_out, text, chain_offset=index, before_attempt=authorize,
                    )
                except (OutboundRejected, BeforeAttemptError) as exc:
                    if isinstance(exc, OutboundRejected) and exc.held:
                        held_out += 1
                    else:
                        check_failed += 1
                    return
                if relevance is not None:
                    await j9_eval.insert_event(
                        self._db,
                        dimension="memory",
                        event_type="recall_relevance",
                        subject_id=mid,
                        session_id=event.get("session_id"),
                        metrics={
                            "recall_event_id": event["id"],
                            "memory_id": mid,
                            "rank": rank,
                            "relevance": relevance,
                            "judge_rationale": rationale,
                            "judge_model": model_used,
                            "judge_served_model": served_model,
                            "judge_prompt_version": _RELEVANCE_PROMPT_VERSION,
                        },
                    )
                    scored += 1
                else:
                    errors += 1

        results = await asyncio.gather(
            *(
                _judge_and_store(i, event, query, mid, rank)
                for i, (event, query, mid, rank) in enumerate(worklist)
            ),
            return_exceptions=True,
        )
        # return_exceptions=True turns a raised coroutine into a returned value;
        # surface it instead of silently dropping it.
        for r in results:
            if isinstance(r, Exception):
                logger.warning("J9 judge coroutine raised: %s", r)
                errors += 1

        # Pass 2: recall_used — check if recalled memories were referenced
        # in session-extracted content (text overlap, no LLM needed).
        used_count, used_cut_short = await self._compute_recall_used(
            since, until, recall_events, deadline,
        )

        partial = deferred > 0 or used_cut_short
        content = (
            f"J9 eval batch: scored {scored} memory-query pairs "
            f"({errors} errors, {len(already_judged)} already-judged skipped, "
            f"{clipped_queries} capped-query skips, {held_out} held-out items, "
            f"{check_failed} outbound-check skips, "
            f"{deferred} deferred to next run), {used_count} recall_used events"
            + (" [PARTIAL — resumes next run]" if partial else "")
        )
        return ExecutorResult(
            success=True,
            content=content,
            insights=[{
                "content": content,
                "source_task_type": task.task_type,
                "generating_model": "router:judge",
                "drive_alignment": "competence",
                "confidence": 0.8 if errors == 0 else 0.6,
            }],
        )

    async def _judged_pairs(
        self, since: str, until: str, *, event_type: str,
    ) -> set[tuple[str, str]]:
        """Return the set of (recall_event_id, memory_id) pairs already emitted
        for *event_type* in the window — the checkpoint for resume/dedup."""
        if self._db is None:
            return set()
        events = await j9_eval.get_events(
            self._db,
            dimension="memory",
            event_type=event_type,
            since=since,
            until=until,
            limit=_CHECKPOINT_QUERY_LIMIT,
        )
        if len(events) >= _CHECKPOINT_QUERY_LIMIT:
            # Checkpoint may be incomplete → some pairs could be re-judged.
            # Loud rather than silent (the very backlog this fix prevents).
            logger.warning(
                "J9 checkpoint query for %s hit limit %d — checkpoint may be "
                "incomplete; some pairs may be re-judged this run",
                event_type, _CHECKPOINT_QUERY_LIMIT,
            )
        pairs: set[tuple[str, str]] = set()
        for ev in events:
            m = ev.get("metrics", {})
            rid = m.get("recall_event_id")
            mid = m.get("memory_id")
            if rid and mid:
                pairs.add((rid, mid))
        return pairs

    async def _compute_recall_used(
        self, since: str, until: str, recall_events: list[dict],
        deadline: float,
    ) -> tuple[int, bool]:
        """Check if recalled memories were referenced in session-extracted content.

        Uses text overlap (trigram similarity) between recalled memory content
        and memories extracted from the same session. No LLM calls needed.
        Checkpointed (skips already-emitted pairs) and deadline-aware so a
        retried run resumes rather than re-emitting duplicates.

        Returns ``(used_count, cut_short)`` — ``cut_short`` is True if the
        deadline interrupted pass 2 (remaining sessions resume next run).
        """
        if self._db is None:
            return 0, False

        already_used = await self._judged_pairs(
            since, until, event_type="recall_used",
        )

        # Group recall events by session
        by_session: dict[str, list[dict]] = {}
        for ev in recall_events:
            sid = ev.get("session_id")
            if sid:
                by_session.setdefault(sid, []).append(ev)

        used_count = 0
        cut_short = False
        for session_id, events in by_session.items():
            if not session_id:
                continue  # Skip events without session attribution
            if time.monotonic() > deadline:
                cut_short = True
                break  # Out of budget — remaining sessions resume next run
            # Get memories extracted FROM this session via pending_embeddings
            # which tracks source_session_id for each extracted memory.
            try:
                cursor = await self._db.execute(
                    """SELECT content FROM memory_fts
                       WHERE memory_id IN (
                           SELECT memory_id FROM pending_embeddings
                           WHERE source_session_id = ?
                             AND status = 'embedded'
                           LIMIT 100
                       )""",
                    (session_id,),
                )
                session_content = " ".join(
                    (row[0] if isinstance(row, tuple) else row["content"])
                    for row in await cursor.fetchall()
                )
            except Exception:
                continue

            if not session_content:
                continue

            session_lower = session_content.lower()

            # Check each recalled memory against session content
            for ev in events:
                memory_ids = ev.get("metrics", {}).get("memory_ids", [])
                for mid in memory_ids[:5]:
                    if (ev["id"], mid) in already_used:
                        continue  # Checkpoint: already emitted in this window
                    mem_content = await self._get_memory_content(mid)
                    if not mem_content:
                        continue

                    # Trigram overlap: extract 3-word phrases from memory,
                    # check if any appear in session content
                    used = _text_overlap(mem_content.lower(), session_lower)

                    try:
                        await j9_eval.insert_event(
                            self._db,
                            dimension="memory",
                            event_type="recall_used",
                            subject_id=mid,
                            session_id=session_id,
                            metrics={
                                "recall_event_id": ev["id"],
                                "memory_id": mid,
                                "used": used,
                                "method": "trigram_overlap",
                            },
                        )
                        if used:
                            used_count += 1
                    except Exception:
                        logger.debug("Failed to emit recall_used for %s", mid)

        return used_count, cut_short

    def _vector_has_credential_tag(self, memory_id: str) -> bool:
        """Read exact payload tags in both memory collections."""
        point_id: str | int
        try:
            point_id = str(UUID(memory_id))
        except ValueError:
            if len(memory_id) > 20 or not (memory_id.isascii() and memory_id.isdecimal()):
                return False  # a legacy FTS-only ID cannot identify a Qdrant point
            point_id = int(memory_id)
            if point_id >= 2**64:
                return False
        if self._qdrant is None:
            raise RuntimeError("Vector tags unavailable for daily judge")
        for collection in COLLECTIONS:
            points = self._qdrant.retrieve(collection, [point_id], with_payload=["tags"], with_vectors=False)
            for point in points:
                tags = tag_values((point.payload or {}).get("tags"))
                if tags is None:
                    raise ValueError("Unrecognized vector tag representation")
                if contains_credential_tag(tags):
                    return True
        return False

    async def _get_memory_content(self, memory_id: str) -> str | None:
        """Fetch full available memory content from FTS5."""
        if self._db is None:
            return None
        try:
            cursor = await self._db.execute(
                "SELECT content FROM memory_fts WHERE memory_id = ? LIMIT 1",
                (memory_id,),
            )
            row = await cursor.fetchone()
            if row:
                return row[0] if isinstance(row, tuple) else row["content"]
        except Exception:
            logger.debug("Failed to fetch memory %s from FTS5", memory_id)
        return None

    async def _judge_relevance(
        self, query: str, memory_content: str, *, chain_offset: int = 0,
        before_attempt: Callable[[tuple[str, str]], Awaitable[None]] | None = None,
    ) -> tuple[float | None, str, str, str | None]:
        """Ask the judge model to score relevance via the router.

        Returns (relevance_score, rationale_or_error, model_label, served_model).
        The label falls back to configured identity when served_model is absent.
        The daily batch supplies checked text. The qualification runner supplies
        fixtures from its separately approved reference corpus.
        ``chain_offset`` rotates the provider chain so concurrent callers
        spread across the judge chain's providers.
        """
        from genesis.memory.corrective import OutboundRejected

        if self._router is None:
            return (None, "no router configured", "none", None)

        prompt = _RELEVANCE_PROMPT.format(
            query=query[:RECALL_QUERY_CAP],
            memory_content=memory_content[:_RELEVANCE_DOCUMENT_CAP],
        )
        model_used = "router:judge"
        served_model = None
        dispatch = {} if before_attempt is None else {
            "before_attempt": lambda: before_attempt((prompt, _RELEVANCE_PROMPT.format(query="", memory_content=""))),
        }
        try:
            result = await self._router.route_call(
                call_site_id="judge",
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
                max_tokens=150,
                chain_offset=chain_offset,
                **dispatch,
            )
            model_used = result.model_id or result.provider_used or "router:judge"
            if not result.success:
                logger.debug("J9 relevance routing failed: %s", result.error)
                return (None, result.error or "routing failed", model_used, None)
            served_model = judge_served_model(getattr(result, "served_model", None))
            model_used = served_model or model_used
            text = result.content or ""
            # Parse JSON response
            parsed = json.loads(text.strip())
            if "relevance" not in parsed:
                # Valid JSON but no 'relevance' — route to the error path (None)
                # so it is NOT stored as a fake relevance=0.0 event that would
                # silently pollute precision@5 / MRR.
                raise ValueError("judge response missing required 'relevance' key")
            relevance = float(parsed["relevance"])
            rationale = parsed.get("rationale", "")
            return (max(0.0, min(1.0, relevance)), rationale, model_used, served_model)
        except (OutboundRejected, BeforeAttemptError):
            raise
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            logger.debug("J9 relevance parse error (model observed=%s): %s", served_model is not None, exc)
            return (None, str(exc), model_used, served_model)
        except Exception as exc:
            logger.debug("J9 relevance LLM error (model observed=%s): %s", served_model is not None, exc)
            return (None, str(exc), model_used, served_model)
