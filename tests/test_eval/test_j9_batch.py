"""Tests for the J-9 eval batch executor (J9EvalBatchExecutor).

Covers the resumability/concurrency hardening: checkpoint-based dedup so a
reaper-retried run resumes instead of restarting, and the internal deadline
that returns a graceful partial instead of tripping the 2h surplus reaper.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from genesis.db.crud import j9_eval, pending_embeddings
from genesis.eval.j9_batch import J9EvalBatchExecutor
from genesis.eval.j9_hooks import RECALL_QUERY_CAP, emit_recall_fired
from genesis.memory.knowledge_ingest import ingest_knowledge_unit


class _FakeRouter:
    """Minimal router: records call count, returns a fixed relevance verdict."""

    def __init__(self, relevance: float = 0.9) -> None:
        self.calls = 0
        self.chain_offsets: list[int] = []
        self.prompts: list[str] = []
        self._relevance = relevance

    async def route_call(self, call_site_id, messages, *, chain_offset=0, **kwargs):
        self.calls += 1
        self.chain_offsets.append(chain_offset)
        self.prompts.append(messages[0]["content"])
        return SimpleNamespace(
            success=True,
            provider_used="fake",
            model_id="fake-judge",
            content=json.dumps({"relevance": self._relevance, "rationale": "ok"}),
            error=None,
        )


def _task():
    return SimpleNamespace(task_type="j9_eval_batch")


async def _seed_recall(db, *, query, memory_ids, session_id=None):
    """Insert a recall_fired event plus memory_fts content for each memory."""
    for mid in memory_ids:
        await db.execute(
            "INSERT INTO memory_fts (memory_id, content) VALUES (?, ?)",
            (mid, f"content for {mid}"),
        )
    await db.commit()
    return await j9_eval.insert_event(
        db,
        dimension="memory",
        event_type="recall_fired",
        session_id=session_id,
        metrics={"query": query, "memory_ids": memory_ids},
    )


async def _relevance_pairs(db) -> set[tuple[str, str]]:
    events = await j9_eval.get_events(
        db, dimension="memory", event_type="recall_relevance", limit=1000,
    )
    return {
        (e["metrics"]["recall_event_id"], e["metrics"]["memory_id"])
        for e in events
    }


async def test_no_recall_events_returns_success(db):
    ex = J9EvalBatchExecutor(db=db, router=_FakeRouter())
    result = await ex.execute(_task())
    assert result.success
    assert "no recall events" in result.content


async def test_judges_all_memories_happy_path(db):
    eid = await _seed_recall(db, query="what is X", memory_ids=["m1", "m2", "m3"])
    router = _FakeRouter()
    ex = J9EvalBatchExecutor(db=db, router=router)

    result = await ex.execute(_task())

    assert result.success
    assert router.calls == 3  # one judge call per memory
    assert await _relevance_pairs(db) == {(eid, "m1"), (eid, "m2"), (eid, "m3")}


async def test_clipped_query_and_full_held_memory_skip_only_external_judging(db):
    planted = "fake-lab-fob-7342wm"
    store = SimpleNamespace(
        store=AsyncMock(return_value="fob-vector"),
        delete=AsyncMock(),
        _embeddings=SimpleNamespace(model_name="fixture-model"),
    )
    await ingest_knowledge_unit(
        db=db, store=store,
        content=f"[reference.credentials] lab fob\n\nValue: {planted}",
        project="reference", domain="reference.credentials", concept="fake fob",
    )
    short_value = "nzx"
    await ingest_knowledge_unit(
        db=db, store=store,
        content=f"[reference.credentials] short fixture\n\nValue: {short_value}",
        project="reference", domain="reference.credentials", concept="short fixture",
    )
    eligible = await _seed_recall(
        db, query="Where is the common phrase?", memory_ids=["held", "ok", "clip-edge"],
    )
    hidden = ("ordinary notes " * 80) + planted
    await db.execute("UPDATE memory_fts SET content = ? WHERE memory_id = 'held'", (hidden,))
    await db.execute(
        "UPDATE memory_fts SET content = ? WHERE memory_id = 'clip-edge'",
        ("x" * 996 + " " + short_value + "Z",),
    )
    local_text = "local usage phrase continues"
    await db.execute("INSERT INTO memory_fts (memory_id, content) VALUES ('local', ?)", (local_text,))
    await pending_embeddings.create(
        db, id="local-queue", memory_id="local", content=local_text,
        collection="episodic_memory", memory_type="episodic", created_at="2026-12-08T12:00:00+00:00",
        source_session_id="fixture",
    )
    await pending_embeddings.mark_embedded(db, "local-queue", embedded_at="2026-12-08T12:00:00+00:00")
    clipped = await emit_recall_fired(
        db, query="x" * (RECALL_QUERY_CAP - 3) + planted, memory_ids=["local"],
        result_count=1, top_scores=[0.5], latency_ms=5, source="test", session_id="fixture",
    )

    router = _FakeRouter()
    result = await J9EvalBatchExecutor(db=db, router=router).execute(_task())
    assert result.success
    assert "1 capped-query skips" in result.content
    assert "2 held-out items" in result.content
    assert len(router.prompts) == 1
    assert planted not in router.prompts[0]
    event, = await j9_eval.get_events(db, dimension="memory", event_type="recall_relevance")
    assert event["metrics"]["recall_event_id"] == eligible
    assert event["metrics"]["rank"] == 2
    usage, = await j9_eval.get_events(db, dimension="memory", event_type="recall_used")
    assert usage["metrics"]["recall_event_id"] == clipped
    assert usage["metrics"]["used"] is True


@pytest.mark.parametrize("has_served_model", [False, True])
async def test_relevance_events_distinguish_observed_and_fallback_models(db, has_served_model):
    router = _FakeRouter()
    original = router.route_call

    async def route(*args, **kwargs):
        response = await original(*args, **kwargs)
        if has_served_model:
            response.served_model = "fake-observed-model"
        return response

    router.route_call = route
    await _seed_recall(db, query="q", memory_ids=["m1"])
    await J9EvalBatchExecutor(db=db, router=router).execute(_task())
    event, = await j9_eval.get_events(db, dimension="memory", event_type="recall_relevance")
    assert event["metrics"]["judge_model"] == (
        "fake-observed-model" if has_served_model else "fake-judge"
    )
    assert event["metrics"]["judge_served_model"] == (
        "fake-observed-model" if has_served_model else None
    )


async def test_missing_relevance_key_not_stored_as_zero(db):
    """A judge response that is valid JSON but LACKS the 'relevance' key must be
    treated as an ERROR (not stored), NOT recorded as a fake relevance=0.0
    event that silently pollutes precision@5 / MRR with a false 'irrelevant'.
    """
    class _NoRelevanceRouter:
        async def route_call(self, call_site_id, messages, *, chain_offset=0, **kwargs):
            return SimpleNamespace(
                success=True, provider_used="fake", model_id="fake-judge",
                content=json.dumps({"rationale": "forgot the relevance field"}),
                error=None, served_model="fake-observed-model",
            )

    await _seed_recall(db, query="q", memory_ids=["m1"])
    ex = J9EvalBatchExecutor(db=db, router=_NoRelevanceRouter())

    result = await ex.execute(_task())

    assert result.success
    grade, _, model, observed = await ex._judge_relevance("q", "content")
    assert grade is None
    assert model == observed == "fake-observed-model"
    # Missing key → judge error → the pair is NOT stored (no fake 0.0 event).
    assert await _relevance_pairs(db) == set()


async def test_malformed_grade_does_not_log_unusable_model_identity(caplog):
    marker = "sk-" + "x" * 24

    class _InvalidResponseRouter:
        async def route_call(self, **kwargs):
            return SimpleNamespace(
                success=True, provider_used="fake", model_id="fake-judge",
                served_model=marker, content="{}",
            )

    with caplog.at_level("DEBUG", logger="genesis.eval.j9_batch"):
        grade, _, model, observed = await J9EvalBatchExecutor(
            router=_InvalidResponseRouter()
        )._judge_relevance("q", "content")
    assert marker not in caplog.text
    assert grade is None
    assert model == "fake-judge"
    assert observed is None


async def test_checkpoint_skips_already_judged(db):
    eid = await _seed_recall(db, query="q", memory_ids=["m1", "m2"])
    # Pre-existing judgment for (eid, m1) — simulates a prior partial/retry.
    await j9_eval.insert_event(
        db,
        dimension="memory",
        event_type="recall_relevance",
        subject_id="m1",
        metrics={"recall_event_id": eid, "memory_id": "m1", "relevance": 0.5},
    )
    router = _FakeRouter()
    ex = J9EvalBatchExecutor(db=db, router=router)

    result = await ex.execute(_task())

    assert result.success
    assert router.calls == 1  # only m2 judged; m1 skipped via checkpoint
    pairs = await _relevance_pairs(db)
    assert (eid, "m1") in pairs and (eid, "m2") in pairs
    assert len(pairs) == 2  # no duplicate for m1


async def test_deadline_defers_remaining(db, monkeypatch):
    await _seed_recall(db, query="q", memory_ids=["m1", "m2"])
    router = _FakeRouter()
    ex = J9EvalBatchExecutor(db=db, router=router)

    # First monotonic() call sets the deadline; all later checks read past it.
    state = {"n": 0}

    def fake_monotonic():
        state["n"] += 1
        return 0.0 if state["n"] == 1 else 1e9

    monkeypatch.setattr("genesis.eval.j9_batch.time.monotonic", fake_monotonic)

    result = await ex.execute(_task())

    assert result.success  # graceful partial, NOT a failure
    assert "PARTIAL" in result.content
    assert router.calls == 0  # everything deferred to next run
    assert len(await _relevance_pairs(db)) == 0


async def test_stored_events_carry_rank_and_judge_prompt_version(db):
    """Each stored recall_relevance event must carry the retrieval rank AND
    the judge-prompt version stamp — the aggregator's series-break marker
    (judge_prompt_versions) reads this exact key; without it every event
    reports as 'unversioned' and a judge change becomes invisible."""
    from genesis.eval.j9_batch import _RELEVANCE_PROMPT_VERSION

    eid = await _seed_recall(db, query="q", memory_ids=["m1", "m2"])
    ex = J9EvalBatchExecutor(db=db, router=_FakeRouter())
    result = await ex.execute(_task())
    assert result.success

    events = await j9_eval.get_events(
        db, dimension="memory", event_type="recall_relevance", limit=10,
    )
    assert len(events) == 2
    by_mid = {e["metrics"]["memory_id"]: e["metrics"] for e in events}
    assert by_mid["m1"]["recall_event_id"] == eid
    assert {by_mid["m1"]["rank"], by_mid["m2"]["rank"]} == {1, 2}
    for m in by_mid.values():
        assert m["judge_prompt_version"] == _RELEVANCE_PROMPT_VERSION
