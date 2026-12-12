"""Graph expansion at the MCP recall surfaces (compact / full / proactive).

The graph_expansion module's own behavior (config layering, primitive,
maybe_expand modes) is covered in ``tests/test_memory/test_graph_expansion.py``.
This file pins the WIRING: each surface merges neighbors at the right point so
they flow through the existing provenance/label/wrap/count/drop machinery —
an expanded neighbor must be indistinguishable from an organic result to
WS-3's defenses.

Harness follows ``test_memory_mcp.py``: real in-memory DB (``db`` fixture),
mocked retriever returning canned RetrievalResults, module state swapped on
``genesis.mcp.memory_mcp``. Config redirected into tmp dirs so tests control
the expansion mode (the repo ships ``mode: shadow``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from genesis.db.crud import memory as memory_crud
from genesis.db.crud import memory_links as memory_links_crud
from genesis.mcp.memory_mcp import mcp
from genesis.memory import graph_expansion
from genesis.memory.types import RetrievalResult
from genesis.security import immunity_shadow
from tests.vector_store_fake import FakeVectorStore, point_id


async def _get_tools():
    return {tool.name: tool for tool in await mcp.list_tools()}


@pytest.fixture
def expansion_config(tmp_path, monkeypatch):
    """Redirect memory_recall config into tmp dirs; write via returned fn."""
    repo_dir = tmp_path / "repo"
    (repo_dir / "config").mkdir(parents=True)
    user_dir = tmp_path / "user_config"
    user_dir.mkdir()
    monkeypatch.setattr(graph_expansion, "repo_root", lambda: repo_dir)
    monkeypatch.setattr("genesis._config_overlay._user_config_dir", lambda: user_dir)

    def _set(mode: str, **kwargs) -> None:
        (repo_dir / "config" / "memory_recall.yaml").write_text(
            yaml.safe_dump({"graph_expansion": {"mode": mode, **kwargs}}),
        )

    return _set


@pytest.fixture
def record_spy(monkeypatch):
    """Capture immunity_shadow.record_would_block calls (core.py namespace)."""
    calls: list[dict] = []

    async def _spy(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(immunity_shadow, "record_would_block", _spy)
    return calls


def _rr(
    mid: str, *, collection: str = "episodic_memory", origin_class: str | None = "owner"
) -> RetrievalResult:
    return RetrievalResult(
        memory_id=mid,
        content=f"content of {mid}",
        source="memory",
        memory_type=collection,
        score=0.9,
        vector_rank=1,
        fts_rank=None,
        activation_score=0.2,
        payload={"tags": []},
        source_pipeline="hybrid",
        origin_class=origin_class,
        collection=collection,
    )


@pytest.fixture
def qdrant() -> FakeVectorStore:
    return FakeVectorStore()


async def _seed_neighbor(
    db,
    qdrant,
    seed_id: str,
    nbr_id: str,
    *,
    strength: float = 0.8,
    collection: str = "episodic_memory",
    origin_class: str | None = "owner",
    tags: tuple[str, ...] = (),
) -> None:
    """Stored rows and points for the SEED (links only resolve via
    memory_links) + neighbor."""
    for mid, coll, oc in (
        (seed_id, "episodic_memory", "owner"),
        (nbr_id, collection, origin_class),
    ):
        exists = await memory_crud.get_by_id(db, mid)
        if not exists:
            mid_tags = list(tags) if mid == nbr_id else []
            await memory_crud.create(
                db,
                memory_id=mid,
                content=f"content of {mid}",
                tags=" ".join(mid_tags),
                collection=coll,
            )
            qdrant.put(coll, mid, content=f"content of {mid}", source_type="memory", tags=mid_tags)
            await memory_crud.create_metadata(
                db,
                memory_id=mid,
                created_at="2026-07-01T00:00:00Z",
                collection=coll,
                origin_class=oc,
            )
    await memory_links_crud.create(
        db,
        source_id=seed_id,
        target_id=nbr_id,
        link_type="supports",
        strength=strength,
        created_at="2026-07-01T00:00:00Z",
    )


class _SwappedState:
    """Context manager swapping memory_mcp module state (store/db/retriever)."""

    def __init__(self, db, qdrant, results: list[RetrievalResult]):
        import genesis.mcp.memory_mcp as mod

        self.mod = mod
        self.db = db
        self.qdrant = qdrant
        self.results = results

    def __enter__(self):
        mod = self.mod
        self.old = (mod._store, mod._db, mod._retriever, mod._qdrant)
        retriever = AsyncMock()

        async def _recall(*_a, event_id_sink=None, **_k):
            return list(self.results)

        retriever.recall = _recall
        retriever._embeddings = MagicMock()
        mod._store = MagicMock()
        mod._db = self.db
        mod._retriever = retriever
        mod._qdrant = self.qdrant
        return mod

    def __exit__(self, *exc):
        (self.mod._store, self.mod._db, self.mod._retriever, self.mod._qdrant) = self.old
        return False


# ─── compact surface ─────────────────────────────────────────────────────────


async def test_compact_live_appends_neighbor_preview_with_via_graph(
    db,
    qdrant,
    expansion_config,
    record_spy,
):
    expansion_config("live")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_recall"].fn(query="q", compact=True)

    assert [d["memory_id"] for d in out] == [point_id("seed-1"), point_id("nbr-1")]
    assert out[1]["via_graph"] is True
    assert "via_graph" not in out[0]
    assert out[1]["preview"].startswith(f"content of {point_id('nbr-1')}")


async def test_compact_live_counts_external_neighbor_blockable(
    db,
    qdrant,
    expansion_config,
    record_spy,
):
    expansion_config("live")
    await _seed_neighbor(
        db,
        qdrant,
        point_id("seed-1"),
        point_id("nbr-ext"),
        collection="knowledge_base",
        origin_class="external_untrusted",
    )
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        await tools["memory_recall"].fn(query="q", compact=True)

    compact_calls = [c for c in record_spy if c.get("detail") == {"path": "compact"}]
    assert len(compact_calls) == 1
    assert compact_calls[0]["blockable_count"] == 1  # the neighbor, not the seed


async def test_compact_shadow_output_unchanged(db, qdrant, expansion_config, record_spy):
    expansion_config("shadow")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_recall"].fn(query="q", compact=True)

    assert [d["memory_id"] for d in out] == [point_id("seed-1")]
    rows = await db.execute_fetchall(
        "SELECT event_type FROM eval_events WHERE event_type LIKE 'graph_expansion_%'",
    )
    assert [r[0] for r in rows] == ["graph_expansion_shadow"]


# ─── full surface ────────────────────────────────────────────────────────────


async def test_full_live_merges_neighbor_dict_wrapped_and_counted(
    db,
    qdrant,
    expansion_config,
    record_spy,
):
    expansion_config("live")
    await _seed_neighbor(
        db,
        qdrant,
        point_id("seed-1"),
        point_id("nbr-ext"),
        collection="knowledge_base",
        origin_class="external_untrusted",
    )
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_recall"].fn(
            query="q",
            compact=False,
            include_graph=False,
            corrective=False,
        )

    by_id = {d["memory_id"]: d for d in out}
    assert set(by_id) == {point_id("seed-1"), point_id("nbr-ext")}
    nbr = by_id[point_id("nbr-ext")]
    assert nbr["via_graph"] is True
    # went through label_result_dicts (provenance) AND the wrap loop
    assert nbr.get("provenance")
    assert nbr["content"] != f"content of {point_id('nbr-ext')}"  # wrapped external
    assert f"content of {point_id('nbr-ext')}" in nbr["content"]
    full_calls = [c for c in record_spy if c.get("detail") is None]
    assert len(full_calls) == 1
    assert full_calls[0]["blockable_count"] == 1


async def test_full_shadow_output_unchanged_and_emits(db, qdrant, expansion_config, record_spy):
    expansion_config("shadow")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_recall"].fn(
            query="q",
            compact=False,
            include_graph=False,
            corrective=False,
        )

    assert [d["memory_id"] for d in out] == [point_id("seed-1")]
    rows = await db.execute_fetchall(
        "SELECT event_type FROM eval_events WHERE event_type LIKE 'graph_expansion_%'",
    )
    assert [r[0] for r in rows] == ["graph_expansion_shadow"]


async def test_full_off_no_expansion_no_event(db, qdrant, expansion_config, record_spy):
    expansion_config("off")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_recall"].fn(
            query="q",
            compact=False,
            include_graph=False,
            corrective=False,
        )

    assert [d["memory_id"] for d in out] == [point_id("seed-1")]
    rows = await db.execute_fetchall(
        "SELECT event_type FROM eval_events WHERE event_type LIKE 'graph_expansion_%'",
    )
    assert rows == []


# ─── proactive surface ───────────────────────────────────────────────────────


async def test_proactive_live_appends_defended_neighbor(
    db,
    qdrant,
    expansion_config,
    record_spy,
):
    expansion_config("live")
    await _seed_neighbor(
        db,
        qdrant,
        point_id("seed-1"),
        point_id("nbr-ext"),
        collection="knowledge_base",
        origin_class="external_untrusted",
    )
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_proactive"].fn(current_message="hello")

    assert [d["memory_id"] for d in out] == [point_id("seed-1"), point_id("nbr-ext")]
    nbr = out[1]
    assert nbr["via_graph"] is True
    assert nbr["content"] != f"content of {point_id('nbr-ext')}"  # wrapped external
    assert f"content of {point_id('nbr-ext')}" in nbr["content"]
    assert len(record_spy) == 1
    assert record_spy[0]["blockable_count"] == 1  # neighbor counted


async def test_proactive_live_respects_proactive_cap(db, qdrant, expansion_config, record_spy):
    expansion_config("live", proactive_max_neighbors=2)
    for i, s in enumerate((0.9, 0.8, 0.7)):
        await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id(f"nbr-{i}"), strength=s)
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_proactive"].fn(current_message="hello")

    assert [d["memory_id"] for d in out] == [point_id("seed-1"), point_id("nbr-0"), point_id("nbr-1")]


async def test_proactive_neighbor_memory_operation_tag_filtered(
    db,
    qdrant,
    expansion_config,
    record_spy,
):
    """The organic pool filters memory_operation-tagged items — a neighbor
    carrying that tag (one space-separated string) must be filtered too."""
    expansion_config("live")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-memop"), tags=("memory_operation", "foo"))
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_proactive"].fn(current_message="hello")

    assert [d["memory_id"] for d in out] == [point_id("seed-1")]


async def test_proactive_neighbor_runs_enforce_drop(
    db,
    qdrant,
    expansion_config,
    record_spy,
    monkeypatch,
):
    """A neighbor the enforce branch would drop must be dropped (and counted
    in enforced_drops), exactly like an organic item — expansion must not be
    a bypass around the gate-4 pushed-surface cut."""
    expansion_config("live")
    await _seed_neighbor(
        db,
        qdrant,
        point_id("seed-1"),
        point_id("nbr-ext"),
        collection="knowledge_base",
        origin_class="external_untrusted",
    )

    def _drop_external(**kwargs):
        return kwargs.get("origin_class") == "external_untrusted"

    monkeypatch.setattr(immunity_shadow, "should_enforce_drop", _drop_external)
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_proactive"].fn(current_message="hello")

    assert [d["memory_id"] for d in out] == [point_id("seed-1")]
    assert record_spy[0]["detail"] == {"enforced_drops": 1}


async def test_proactive_shadow_output_unchanged_and_emits(
    db, qdrant, expansion_config, record_spy
):
    expansion_config("shadow")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_proactive"].fn(current_message="hello")

    assert [d["memory_id"] for d in out] == [point_id("seed-1")]
    rows = await db.execute_fetchall(
        "SELECT event_type FROM eval_events WHERE event_type LIKE 'graph_expansion_%'",
    )
    assert [r[0] for r in rows] == ["graph_expansion_shadow"]


async def test_full_live_dedups_neighbor_crag_already_added(
    db, qdrant, expansion_config, record_spy, monkeypatch,
):
    """CRAG's corrective augmentation can independently re-add an item that
    is also a 1-hop neighbor — the expansion merge must not duplicate it in
    the model-facing output."""
    import genesis.memory.corrective as corrective_mod

    expansion_config("live")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))

    async def _fake_correct(*, results, **_k):
        # CRAG re-adds the neighbor as its own augmentation
        return [*results, {"memory_id": point_id("nbr-1"), "content": "crag copy of nbr-1"}]

    monkeypatch.setattr(corrective_mod, "maybe_correct_recall", _fake_correct)
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        out = await tools["memory_recall"].fn(
            query="q", compact=False, include_graph=False, corrective=True,
        )

    ids = [d["memory_id"] for d in out]
    assert ids.count(point_id("nbr-1")) == 1  # CRAG's copy kept, expansion did not duplicate
    assert set(ids) == {point_id("seed-1"), point_id("nbr-1")}
async def test_budgeted_path_defers_the_expansion_metric_and_the_tool_does_not(
    db, qdrant, expansion_config, record_spy, monkeypatch
):
    """Only the latency-budgeted caller (``defer_side_effects=True``) asks
    ``maybe_expand`` to write its metric off the request path."""
    from genesis.mcp.memory import core
    from genesis.memory import graph_expansion

    expansion_config("shadow")
    await _seed_neighbor(db, qdrant, point_id("seed-1"), point_id("nbr-1"))
    seen: list[dict] = []
    real = graph_expansion.maybe_expand

    async def _spy(*args, **kwargs):
        seen.append(kwargs)
        return await real(*args, **kwargs)

    monkeypatch.setattr(graph_expansion, "maybe_expand", _spy)
    stats: dict = {}
    with _SwappedState(db, qdrant, [_rr(point_id("seed-1"))]):
        tools = await _get_tools()
        await tools["memory_proactive"].fn(current_message="hello")
        await core._proactive_impl("hello", defer_side_effects=True, stats=stats)

    assert [k.get("defer_metric") for k in seen] == [False, True]
    assert seen[1]["stats"] is stats
    assert "graph_ms" in stats
    # The deferred metric write must not outlive the db fixture.
    import asyncio

    from genesis.memory import retrieval

    for _ in range(100):
        if retrieval._deferred_side_effects_inflight() == 0:
            break
        await asyncio.sleep(0.02)
    assert retrieval._deferred_side_effects_inflight() == 0
