"""P9 at the prompt-recall layer: the budget, the notice line, the trace reasons.

``proactive_context(budget_s=..., started_at=...)`` is what the route calls when
``proactive.partial_results`` is on. These tests fake ``_proactive_impl`` (the
engine) and drive what it reports through ``stats``; the lane mechanics
themselves are pinned in test_recall_deadline.py.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from genesis.memory import proactive as P
from genesis.memory import recall_trace as RT
from genesis.memory.retrieval import RecallDeadlines

_PROMPT = "what did we decide about voice STT"


class _FakeDB:
    async def execute_fetchall(self, sql, params=()):
        return []


_DB = _FakeDB()


class _FakeRetriever:
    _db = _DB

    def __init__(self):
        self.embed_calls = 0
        self.ro_delay = 0.0

    async def _embed_query(self, _q):
        self.embed_calls += 1
        return ([0.1] * 8, True)

    async def _ro_read(self, fn, *args, **kwargs):
        if self.ro_delay:
            await asyncio.sleep(self.ro_delay)
        return await fn(self._db, *args, **kwargs)


class _FakeMod:
    def __init__(self):
        self._retriever = _FakeRetriever()
        self._db = _DB

    @staticmethod
    def _require_init():
        return None


_ROW = {
    "memory_id": "aaaaaaaa1111",
    "content": "We decided to swap ambient STT.",
    "collection": "episodic_memory",
    "memory_class": "fact",
    "origin_class": None,
    "source_pipeline": None,
    "score": 0.03,
    "payload": {"retrieved_count": 0},
    "via_graph": False,
}


def _engine(flags: dict | None = None, *, seen: list | None = None):
    """A strict fake: the signature is _proactive_impl's on main plus ``deadlines``."""

    async def _impl(
        current_message,
        limit=5,
        *,
        rerank=False,
        extra_fts_terms=None,
        filter_noise=False,
        kb_slots=None,
        rerank_timeout_s=None,
        stats=None,
        defer_side_effects=False,
        trace=None,
        prepared=None,
        deadlines=None,
    ):
        if seen is not None:
            seen.append({"deadlines": deadlines, "prepared": prepared})
        if stats is not None:
            stats.update(flags or {})
        if trace is not None:
            trace["embedding_available"] = (flags or {}).get("embedding_available", True)
        return [dict(_ROW)]

    return _impl


def _strict_main_engine():
    """Exactly main's signature: no ``deadlines`` (the lever-off contract)."""

    async def _impl(
        current_message,
        limit=5,
        *,
        rerank=False,
        extra_fts_terms=None,
        filter_noise=False,
        kb_slots=None,
        rerank_timeout_s=None,
        stats=None,
        defer_side_effects=False,
        trace=None,
        prepared=None,
    ):
        return [dict(_ROW)]

    return _impl


_WARM = False


async def _warm_up():
    """The first ``proactive_context`` call in a process pays its lazy imports
    (the MCP core, numpy, the label helpers), which can take seconds on a loaded
    box. Pay them once, outside every timed window, so a test that happens to
    run first is not timed on them and its route stamp is not stale by then."""
    global _WARM
    if _WARM:
        return
    _WARM = True

    async def _drop(db, trace, *, session_id=None):
        return None

    with (
        patch("genesis.mcp.memory.core._memory_mod", return_value=_FakeMod()),
        patch("genesis.mcp.memory.core._proactive_impl", new=_engine(_DONE)),
        patch.object(RT, "write_trace", new=_drop),
    ):
        await P.proactive_context(prompt=_PROMPT, session_id="warm")


async def _run(engine, *, budget=True, started_at=None, stamp_age=None, mod=None, write=None, **kw):
    """``stamp_age`` makes the route stamp that many seconds old at the moment of
    the call (read back as ``mod.started_at``); ``started_at`` passes a fixed one.
    ``mod.call_s`` is how long the call itself took."""
    await _warm_up()
    mod = mod or _FakeMod()
    written = write if write is not None else []

    async def _write(db, trace, *, session_id=None):
        written.append(trace)

    with (
        patch("genesis.mcp.memory.core._memory_mod", return_value=mod),
        patch("genesis.mcp.memory.core._proactive_impl", new=engine),
        patch.object(RT, "write_trace", new=_write),
    ):
        if stamp_age is not None:
            started_at = time.monotonic() - stamp_age
        mod.started_at = started_at
        extra = {"budget_s": 4.5, "started_at": started_at} if budget else {}
        called = time.monotonic()
        try:
            resp = await P.proactive_context(prompt=_PROMPT, session_id="s", **extra, **kw)
        finally:
            mod.call_s = time.monotonic() - called
    for _ in range(50):
        if written:
            break
        await asyncio.sleep(0.01)
    return resp, written, mod


_DONE = {"embed_done": True, "embedding_available": True, "query_vector": [0.2] * 8}


@pytest.fixture(autouse=True)
def _graph_live():
    """Linked memories are shown only in live mode, so a cut graph lookup is a
    degradation only there; the repo config ships shadow."""
    with patch("genesis.memory.graph_expansion.expansion_mode", return_value="live"):
        yield


# --- the lever ----------------------------------------------------------------


def test_partial_results_lever_defaults_off():
    with patch.object(P, "_proactive_config", return_value={}):
        assert P.partial_results_enabled() is False
    for on in ("on", True, "true", "yes"):
        with patch.object(P, "_proactive_config", return_value={"partial_results": on}):
            assert P.partial_results_enabled() is True, on
    for off in ("off", False, "no", "maybe", 1, None):
        with patch.object(P, "_proactive_config", return_value={"partial_results": off}):
            assert P.partial_results_enabled() is False, off


async def test_without_a_budget_the_engine_call_is_todays():
    resp, written, mod = await _run(_strict_main_engine(), budget=False)
    assert resp["status"] == "ok"
    assert mod._retriever.embed_calls == 1  # today's pre-embed
    assert not any(line.startswith("[Recall partial") for line in resp["lines"])


# --- deadlines and the single embed --------------------------------------------


async def test_budget_mode_skips_the_pre_embed_and_passes_deadlines():
    seen: list = []
    resp, written, mod = await _run(_engine(_DONE, seen=seen), stamp_age=0.5)
    start = mod.started_at
    assert mod._retriever.embed_calls == 0
    d = seen[0]["deadlines"]
    assert isinstance(d, RecallDeadlines)
    # Absolute tolerance: approx's default is relative, and a monotonic clock of
    # a million seconds would then accept a deadline counted from the call.
    assert d.lanes == pytest.approx(start + 4.5 - P._LANES_RESERVE_S, rel=0, abs=1e-3)
    assert d.final == pytest.approx(start + 4.5 - P._REPLY_RESERVE_S, rel=0, abs=1e-3)
    assert seen[0]["prepared"] is not None
    assert resp["embedding"] == [0.2] * 8  # the lane's vector, for the ambient fold


async def test_a_stamp_outside_the_budget_falls_back_to_the_call_time():
    seen: list = []
    before = time.monotonic()
    await _run(_engine(_DONE, seen=seen), started_at=before - 60.0)
    assert seen[0]["deadlines"].final >= before + 4.5 - P._REPLY_RESERVE_S - 0.05


async def test_budget_mode_folds_the_lane_embed_into_the_embed_timing():
    flags = dict(_DONE, reembed_ms=300.0, lanes_wait_ms=310.0)
    resp, written, _ = await _run(_engine(flags))
    t = resp["timings_ms"]
    assert "reembed" not in t
    assert t["embed"] >= 300.0
    assert t["lanes_wait"] == 310.0


# --- the notice line ------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "part"),
    [
        ({"vector_lane_missing": True}, "semantic search (ran out of time)"),
        (dict(_DONE, vector_lane_missing=True), "semantic search (ran out of time)"),
        (
            {"embed_done": True, "embedding_available": False, "embed_deadline_hit": True},
            "semantic search (ran out of time)",
        ),
        (dict(_DONE, fts_lane_missing=True), "keyword search (ran out of time)"),
        (dict(_DONE, graph_timed_out=True), "linked memories (ran out of time)"),
        (
            {"embed_done": True, "embedding_available": False, "withheld_reason": "query_too_long"},
            "semantic search (prompt over 4,096 characters)",
        ),
    ],
)
async def test_notice_names_what_was_skipped(flags, part):
    resp, written, _ = await _run(_engine(flags))
    assert resp["lines"][0].startswith("[Recall partial — skipped: ")
    assert part in resp["lines"][0]
    assert "use memory_recall if prior context matters]" in resp["lines"][0]
    assert any("aaaaaaaa" in line for line in resp["lines"][1:])


@pytest.mark.parametrize(
    "code",
    [
        "stored_credential",
        "query_scrub_unavailable",
        "protected_query",
        "credential_snapshot_unavailable",
        "privacy_check_busy",
        "privacy_check_timed_out",
        "privacy_check_unavailable",
        "withheld",
    ],
)
async def test_every_other_withheld_reason_reads_privacy_check(code):
    flags = {"embed_done": True, "embedding_available": False, "withheld_reason": code}
    resp, written, _ = await _run(_engine(flags))
    assert "semantic search (privacy check)" in resp["lines"][0]
    assert code not in resp["lines"][0]
    reasons = written[0]["degraded_reasons"]
    assert f"withheld:{code}" in reasons and "no_embedding" in reasons


async def test_no_notice_when_nothing_was_skipped():
    resp, written, _ = await _run(_engine(_DONE))
    assert not resp["lines"][0].startswith("[Recall partial")
    p9 = {"no_embedding", "embed_timed_out", "vector_timed_out", "fts_timed_out",
          "graph_timed_out", "enrich_timed_out", "procedure_timed_out", "rerank_no_time"}
    assert not p9 & set(written[0]["degraded_reasons"])


async def test_without_a_budget_flags_neither_print_nor_add_reasons():
    flags = dict(_DONE, withheld_reason="query_too_long", fts_lane_missing=True)

    async def _impl(current_message, limit=5, *, stats=None, trace=None, **kw):
        stats.update(flags)
        return [dict(_ROW)]

    resp, written, _ = await _run(_impl, budget=False)
    assert not resp["lines"][0].startswith("[Recall partial")
    assert not any(
        r.startswith("withheld:") or r == "fts_timed_out" for r in written[0]["degraded_reasons"]
    )


# --- trace reasons ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("flags", "want", "unwanted"),
    [
        ({"vector_lane_missing": True}, {"embed_timed_out"}, {"no_embedding", "vector_timed_out"}),
        (dict(_DONE, vector_lane_missing=True), {"vector_timed_out"}, {"no_embedding"}),
        (dict(_DONE, fts_lane_missing=True), {"fts_timed_out"}, {"no_embedding"}),
        (dict(_DONE, graph_timed_out=True), {"graph_timed_out"}, set()),
        ({"embed_done": True, "embedding_available": False}, {"no_embedding"}, set()),
    ],
)
async def test_trace_reasons_follow_the_lane_flags(flags, want, unwanted):
    resp, written, _ = await _run(_engine(flags))
    reasons = set(written[0]["degraded_reasons"])
    assert want <= reasons, reasons
    assert not (unwanted & reasons), reasons
    assert written[0]["outcome"] == "ok"


async def test_rerank_no_time_is_specific_and_not_reported_as_not_executed():
    resp, written, _ = await _run(_engine(dict(_DONE, rerank_no_time=True)))
    reasons = written[0]["degraded_reasons"]
    if P._rerank_for("cc_hook"):
        assert "rerank_no_time" in reasons
        assert "rerank_not_executed" not in reasons


async def test_cancel_during_the_lanes_does_not_report_a_false_no_embedding():
    written: list = []

    async def _cancel(current_message, *, stats=None, **kw):
        stats.update({"lanes_started": True})
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _run(_cancel, write=written)
    for _ in range(50):
        if written:
            break
        await asyncio.sleep(0.01)
    reasons = written[0]["degraded_reasons"]
    assert written[0]["outcome"] == "cancelled:recall"
    assert "no_embedding" not in reasons
    assert "embed_timed_out" in reasons


@pytest.mark.parametrize("flag", ["rerank_no_time", "enrich_timed_out", "procedure_timed_out"])
async def test_a_cut_that_removes_no_memory_is_in_the_trace_and_not_announced(flag):
    """Reranking, hints and the procedure line: skipping one changes order or
    decoration, not which memories are shown, so the session gets no notice."""
    resp, written, _ = await _run(_engine(dict(_DONE, **{flag: True})))
    assert not any(line.startswith("[Recall partial") for line in resp["lines"])
    assert flag in written[0]["degraded_reasons"]


async def test_an_embed_cut_by_its_own_deadline_is_timed_out_not_unavailable():
    flags = {"embed_done": True, "embedding_available": False, "embed_deadline_hit": True}
    resp, written, _ = await _run(_engine(flags))
    reasons = written[0]["degraded_reasons"]
    assert "embed_timed_out" in reasons and "no_embedding" not in reasons


async def test_the_embeds_sub_timers_are_in_the_timings():
    flags = dict(_DONE, embed_cache_get_ms=40.0, embed_remote_ms=250.0, embed_cache_put_ms=15.0)
    resp, written, _ = await _run(_engine(flags))
    t = resp["timings_ms"]
    assert (t["embed_cache_get"], t["embed_remote"], t["embed_cache_put"]) == (40.0, 250.0, 15.0)


# --- the steps after recall are cut at the final deadline ------------------------


async def test_enrichment_is_cut_at_the_final_deadline():
    mod = _FakeMod()
    mod._retriever.ro_delay = 2.0
    resp, written, _ = await _run(_engine(_DONE), mod=mod, stamp_age=3.8)
    assert mod.call_s < 1.9  # cut at ~0.4 s; the uncut read alone takes 2.0 s
    assert "enrich_timed_out" in written[0]["degraded_reasons"]
    assert any("aaaaaaaa" in line for line in resp["lines"])


async def test_procedure_surfacing_is_cut_at_the_final_deadline():
    async def _slow(db, vector):
        await asyncio.sleep(2.0)
        return {"id": "p1", "task_type": "t", "principle": "x", "tier": "proven"}

    with patch.object(P, "_surface_procedure", new=_slow):
        resp, written, mod = await _run(_engine(_DONE), stamp_age=3.6)
    assert mod.call_s < 1.9  # cut at ~0.6 s; the uncut step alone takes 2.0 s
    assert resp["procedure"] is None
    assert "procedure_timed_out" in written[0]["degraded_reasons"]


async def test_without_a_budget_slow_enrichment_is_waited_for():
    mod = _FakeMod()
    mod._retriever.ro_delay = 0.3
    resp, written, _ = await _run(_engine(_DONE), mod=mod, budget=False)
    assert "enrich_timed_out" not in written[0]["degraded_reasons"]


async def test_a_graph_cut_in_shadow_mode_is_not_reported():
    with patch("genesis.memory.graph_expansion.expansion_mode", return_value="shadow"):
        resp, written, _ = await _run(_engine(dict(_DONE, graph_timed_out=True)))
    assert not resp["lines"][0].startswith("[Recall partial")
    assert "graph_timed_out" not in written[0]["degraded_reasons"]
