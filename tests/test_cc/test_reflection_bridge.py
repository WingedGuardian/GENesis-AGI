"""Tests for CCReflectionBridge."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from genesis.awareness.types import Depth, TickResult
from genesis.cc.reflection_bridge import CCReflectionBridge
from genesis.cc.types import CCModel, CCOutput, EffortLevel


@pytest.fixture
def mock_invoker():
    invoker = AsyncMock()
    invoker.run = AsyncMock(
        return_value=CCOutput(
            session_id="refl-1",
            text='{"observations":["test obs"],"patterns":[],"recommendations":[]}',
            model_used="sonnet",
            cost_usd=0.02,
            input_tokens=500,
            output_tokens=200,
            duration_ms=5000,
            exit_code=0,
        ),
    )
    return invoker


@pytest.fixture
def mock_session_mgr():
    mgr = AsyncMock()
    mgr.create_background = AsyncMock(return_value={"id": "bg-sess-1"})
    return mgr


@pytest.fixture
def tick():
    return TickResult(
        tick_id="tick-1",
        timestamp="2026-03-07T12:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.DEEP,
        trigger_reason="test",
    )


@pytest.fixture
def bridge(db, mock_invoker, mock_session_mgr):
    return CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=mock_invoker, db=db,
    )


def test_model_for_depth(bridge):
    assert bridge._model_for_depth(Depth.LIGHT) == CCModel.HAIKU
    assert bridge._model_for_depth(Depth.DEEP) == CCModel.SONNET
    assert bridge._model_for_depth(Depth.STRATEGIC) == CCModel.OPUS


def test_effort_for_context(bridge):
    # Config-driven defaults (reflection_models domain): LIGHT→LOW, DEEP→XHIGH,
    # STRATEGIC→XHIGH (Haiku ignores effort at dispatch; LOW is a harmless no-op).
    assert bridge._effort_for_context(Depth.LIGHT) == EffortLevel.LOW
    assert bridge._effort_for_context(Depth.DEEP) == EffortLevel.XHIGH
    assert bridge._effort_for_context(Depth.STRATEGIC) == EffortLevel.XHIGH
    # Deep effort is unchanged by escalation source — it's logged, not acted on
    # (escalation-driven effort is a V4 executor concern).
    assert bridge._effort_for_context(Depth.DEEP, escalation_source="critical_bypass") == EffortLevel.XHIGH
    assert bridge._effort_for_context(Depth.DEEP, escalation_source="light_escalation") == EffortLevel.XHIGH


async def test_reflect_deep(db, bridge, tick, mock_invoker):
    result = await bridge.reflect(Depth.DEEP, tick, db=db)
    assert result.success
    mock_invoker.run.assert_called_once()
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.model == CCModel.SONNET


async def test_reflect_strategic(db, bridge, tick, mock_invoker):
    result = await bridge.reflect(Depth.STRATEGIC, tick, db=db)
    assert result.success
    call_args = mock_invoker.run.call_args[0][0]
    assert call_args.model == CCModel.OPUS


async def test_reflect_handles_cc_error(db, mock_session_mgr):
    bad_invoker = AsyncMock()
    bad_invoker.run = AsyncMock(
        return_value=CCOutput(
            session_id="",
            text="",
            model_used="sonnet",
            cost_usd=0,
            input_tokens=0,
            output_tokens=0,
            duration_ms=100,
            exit_code=1,
            is_error=True,
            error_message="CLI crashed",
        ),
    )
    mock_session_mgr.create_background = AsyncMock(return_value={"id": "bg-fail"})
    b = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=bad_invoker, db=db,
    )
    t = TickResult(
        tick_id="t1",
        timestamp="2026-03-07T12:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.DEEP,
        trigger_reason="test",
    )
    result = await b.reflect(Depth.DEEP, t, db=db)
    assert not result.success
    assert result.reason == "CLI crashed"


async def test_reflect_handles_session_creation_failure(db):
    bad_mgr = AsyncMock()
    bad_mgr.create_background = AsyncMock(side_effect=RuntimeError("boom"))
    invoker = AsyncMock()
    b = CCReflectionBridge(
        session_manager=bad_mgr, invoker=invoker, db=db,
    )
    t = TickResult(
        tick_id="t2",
        timestamp="2026-03-07T12:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.DEEP,
        trigger_reason="test",
    )
    result = await b.reflect(Depth.DEEP, t, db=db)
    assert not result.success
    assert result.reason == "Session creation failed"
    invoker.run.assert_not_called()


def test_system_prompt_loads_from_file(tmp_path, db, mock_invoker, mock_session_mgr):
    deep_file = tmp_path / "REFLECTION_DEEP.md"
    deep_file.write_text("Deep prompt content here")
    strategic_file = tmp_path / "REFLECTION_STRATEGIC.md"
    strategic_file.write_text("Strategic prompt content here")

    b = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=mock_invoker, db=db,
        prompt_dir=tmp_path,
    )
    assert "Deep prompt content" in b._system_prompt_for_depth(Depth.DEEP)
    assert "Strategic prompt content" in b._system_prompt_for_depth(Depth.STRATEGIC)


def test_system_prompt_falls_back_when_file_missing(db, mock_invoker, mock_session_mgr):
    b = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=mock_invoker, db=db,
        prompt_dir=Path("/nonexistent"),
    )
    prompt = b._system_prompt_for_depth(Depth.DEEP)
    assert "Genesis" in prompt


async def test_reflection_prompt_includes_cognitive_state(db, bridge, tick):
    from genesis.db.crud import cognitive_state

    now = datetime.now(UTC).isoformat()
    await cognitive_state.create(
        db, id=str(uuid.uuid4()), content="Currently researching vehicles",
        section="active_context", generated_by="test", created_at=now,
    )
    from genesis.cc.reflection_bridge._prompts import build_reflection_prompt
    prompt, _obs_ids, _surplus_ids = await build_reflection_prompt(
        depth=Depth.DEEP, tick=tick, db=db,
        context_gatherer=None, context_assembler=None,
        prompt_dir=Path("/nonexistent"),
    )
    assert "vehicles" in prompt.lower()


def test_awareness_loop_accepts_bridge_param(db):
    from genesis.awareness.loop import AwarenessLoop

    mock_bridge = AsyncMock()
    loop = AwarenessLoop(db, [], cc_reflection_bridge=mock_bridge)
    assert loop._cc_reflection_bridge is mock_bridge


def test_awareness_loop_set_cc_reflection_bridge(db):
    from genesis.awareness.loop import AwarenessLoop

    loop = AwarenessLoop(db, [])
    assert loop._cc_reflection_bridge is None
    mock_bridge = AsyncMock()
    loop.set_cc_reflection_bridge(mock_bridge)
    assert loop._cc_reflection_bridge is mock_bridge


@pytest.mark.asyncio
async def test_route_deep_output_failure_falls_back_to_legacy(db, bridge, tick):
    """When route_deep_output raises, store_reflection_output must be called."""
    from unittest.mock import patch
    bridge._output_router = AsyncMock()  # enable deep routing path

    mock_route = AsyncMock(side_effect=RuntimeError("routing broke"))
    mock_store = AsyncMock()

    with patch("genesis.cc.reflection_bridge._bridge.route_deep_output", mock_route), \
         patch("genesis.cc.reflection_bridge._bridge.store_reflection_output", mock_store):
        result = await bridge.reflect(depth=Depth.DEEP, tick=tick, db=db)

    assert result.success
    mock_route.assert_awaited_once()
    mock_store.assert_awaited_once()


@pytest.mark.asyncio
async def test_route_deep_output_success_skips_legacy(db, bridge, tick):
    """When route_deep_output succeeds, store_reflection_output must NOT be called."""
    from unittest.mock import patch
    bridge._output_router = AsyncMock()  # enable deep routing path

    mock_route = AsyncMock(return_value={"observations_written": 1})
    mock_store = AsyncMock()

    with patch("genesis.cc.reflection_bridge._bridge.route_deep_output", mock_route), \
         patch("genesis.cc.reflection_bridge._bridge.store_reflection_output", mock_store):
        result = await bridge.reflect(depth=Depth.DEEP, tick=tick, db=db)

    assert result.success
    mock_route.assert_awaited_once()
    mock_store.assert_not_awaited()


# ── Per-model prompt loading ──────────────────────────────────────────


def test_model_specific_prompt_loaded(tmp_path):
    """When REFLECTION_LIGHT_HAIKU.md exists, it's loaded for LIGHT depth."""
    (tmp_path / "REFLECTION_LIGHT.md").write_text("generic prompt")
    (tmp_path / "REFLECTION_LIGHT_HAIKU.md").write_text("haiku-optimized prompt")
    bridge = CCReflectionBridge(
        session_manager=AsyncMock(),
        invoker=AsyncMock(),
        db=AsyncMock(),
        prompt_dir=tmp_path,
    )
    result = bridge._system_prompt_for_depth(Depth.LIGHT)
    # Light gets condensed identity prefix + depth-specific prompt
    assert "haiku-optimized prompt" in result
    assert "Genesis" in result  # condensed identity present


def test_fallback_to_generic_prompt(tmp_path):
    """When no model-specific file exists, falls back to generic."""
    (tmp_path / "REFLECTION_LIGHT.md").write_text("generic prompt")
    bridge = CCReflectionBridge(
        session_manager=AsyncMock(),
        invoker=AsyncMock(),
        db=AsyncMock(),
        prompt_dir=tmp_path,
    )
    result = bridge._system_prompt_for_depth(Depth.LIGHT)
    assert "generic prompt" in result


def test_deep_prompt_includes_identity_when_files_exist(tmp_path):
    """Deep/Strategic system prompt includes SOUL + USER + STEERING when present."""
    (tmp_path / "SOUL.md").write_text("I am Genesis.")
    (tmp_path / "USER.md").write_text("User context.")
    (tmp_path / "STEERING.md").write_text("Hard constraints.")
    (tmp_path / "REFLECTION_DEEP.md").write_text("Deep prompt content")
    bridge = CCReflectionBridge(
        session_manager=AsyncMock(),
        invoker=AsyncMock(),
        db=AsyncMock(),
        prompt_dir=tmp_path,
    )
    result = bridge._system_prompt_for_depth(Depth.DEEP)
    assert "I am Genesis." in result
    assert "User context." in result
    assert "Hard constraints." in result
    assert "Deep prompt content" in result
    # Identity comes before depth-specific prompt
    assert result.index("I am Genesis.") < result.index("Deep prompt content")


# ── Observation truncation fix ──────────────────────────────────────


def test_data_pointers_section_exists():
    """build_data_pointers returns a non-empty string with key resources."""
    from genesis.cc.reflection_bridge._prompts import build_data_pointers
    result = build_data_pointers()
    assert "Available Data Sources" in result
    assert "health_status" in result
    assert "memory_recall" in result
    assert "genesis.db" in result
    assert "transcripts" in result.lower() or "jsonl" in result.lower()


async def test_strategic_enriched_path_includes_observations_and_pointers(db, mock_invoker, mock_session_mgr):
    """Strategic reflection with context_gatherer uses enriched path with observations."""
    from genesis.reflection.types import (
        ContextBundle,
        PendingWorkSummary,
        ProcedureStats,
    )

    mock_gatherer = AsyncMock()
    mock_gatherer.gather = AsyncMock(return_value=ContextBundle(
        cognitive_state="test cognitive state",
        recent_observations=[
            {"id": "obs-1", "type": "test", "source": "test", "priority": "medium",
             "content": "Observation content here", "created_at": "2026-04-02T12:00:00"},
        ],
        intelligence_digest="",
        pending_work=PendingWorkSummary(memory_consolidation=False),
        procedure_stats=ProcedureStats(total_active=0, total_quarantined=0, avg_success_rate=0, low_performers=[]),
        recent_conversations=[],
        gathered_observation_ids=("obs-1",),
    ))

    bridge = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=mock_invoker, db=db,
    )
    bridge._context_gatherer = mock_gatherer

    tick = TickResult(
        tick_id="tick-strat", timestamp="2026-04-02T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.STRATEGIC, trigger_reason="test",
    )

    from genesis.cc.reflection_bridge._prompts import build_reflection_prompt
    prompt, obs_ids, _surplus_ids = await build_reflection_prompt(
        depth=Depth.STRATEGIC, tick=tick, db=db,
        context_gatherer=mock_gatherer, context_assembler=None,
        prompt_dir=Path("/nonexistent"),
    )

    assert "Observation content here" in prompt
    assert "Available Data Sources" in prompt
    assert "Strategic" in prompt
    assert "obs-1" in obs_ids


# ── Model downgrade response (Layer 2) ────────────────────────────


@pytest.mark.asyncio
async def test_strategic_retries_on_downgrade(db, mock_session_mgr):
    """Strategic reflection retries once when model is downgraded."""
    downgraded_output = CCOutput(
        session_id="refl-1",
        text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
        model_used="claude-sonnet-4-6",
        cost_usd=0.02, input_tokens=500, output_tokens=200,
        duration_ms=5000, exit_code=0,
        model_requested="opus", downgraded=True,
    )
    normal_output = CCOutput(
        session_id="refl-1",
        text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
        model_used="claude-opus-4-6",
        cost_usd=0.05, input_tokens=500, output_tokens=200,
        duration_ms=8000, exit_code=0,
        model_requested="opus", downgraded=False,
    )
    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=[downgraded_output, normal_output])
    bridge = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=invoker, db=db,
    )
    tick = TickResult(
        tick_id="t1", timestamp="2026-04-02T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.STRATEGIC, trigger_reason="test",
    )
    with patch("genesis.cc.reflection_bridge._bridge.asyncio.sleep", new_callable=AsyncMock):
        result = await bridge.reflect(Depth.STRATEGIC, tick, db=db)
    assert result.success
    assert invoker.run.call_count == 2


@pytest.mark.asyncio
async def test_strategic_proceeds_on_double_downgrade(db, mock_session_mgr):
    """Strategic reflection completes even if retry is also downgraded."""
    downgraded_output = CCOutput(
        session_id="refl-1",
        text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
        model_used="claude-sonnet-4-6",
        cost_usd=0.02, input_tokens=500, output_tokens=200,
        duration_ms=5000, exit_code=0,
        model_requested="opus", downgraded=True,
    )
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=downgraded_output)
    bridge = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=invoker, db=db,
    )
    tick = TickResult(
        tick_id="t2", timestamp="2026-04-02T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.STRATEGIC, trigger_reason="test",
    )
    with patch("genesis.cc.reflection_bridge._bridge.asyncio.sleep", new_callable=AsyncMock):
        result = await bridge.reflect(Depth.STRATEGIC, tick, db=db)
    assert result.success
    assert invoker.run.call_count == 2  # original + 1 retry


@pytest.mark.asyncio
async def test_deep_no_retry_on_downgrade(db, mock_session_mgr):
    """Deep reflection does NOT retry on downgrade."""
    downgraded_output = CCOutput(
        session_id="refl-1",
        text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
        model_used="claude-haiku-4-5",
        cost_usd=0.01, input_tokens=500, output_tokens=200,
        duration_ms=3000, exit_code=0,
        model_requested="sonnet", downgraded=True,
    )
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=downgraded_output)
    bridge = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=invoker, db=db,
    )
    tick = TickResult(
        tick_id="t3", timestamp="2026-04-02T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.DEEP, trigger_reason="test",
    )
    result = await bridge.reflect(Depth.DEEP, tick, db=db)
    assert result.success
    assert invoker.run.call_count == 1  # no retry


@pytest.mark.asyncio
async def test_strategic_retry_failure_uses_original_output(db, mock_session_mgr):
    """If strategic retry raises, the original downgraded output is kept."""
    from genesis.cc.exceptions import CCTimeoutError

    downgraded_output = CCOutput(
        session_id="refl-1",
        text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
        model_used="claude-sonnet-4-6",
        cost_usd=0.02, input_tokens=500, output_tokens=200,
        duration_ms=5000, exit_code=0,
        model_requested="opus", downgraded=True,
    )
    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=[downgraded_output, CCTimeoutError("timeout")])
    bridge = CCReflectionBridge(
        session_manager=mock_session_mgr, invoker=invoker, db=db,
    )
    tick = TickResult(
        tick_id="t4", timestamp="2026-04-02T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.STRATEGIC, trigger_reason="test",
    )
    with patch("genesis.cc.reflection_bridge._bridge.asyncio.sleep", new_callable=AsyncMock):
        result = await bridge.reflect(Depth.STRATEGIC, tick, db=db)
    assert result.success  # original downgraded output still usable
    assert invoker.run.call_count == 2


# ── F3+F4: pid, cc_session_id, and dispatch_mode backfill ─────────


@pytest.mark.asyncio
async def test_bridge_writes_pid_and_cc_session_id(db):
    """Integration: bridge CLI path writes pid + cc_session_id + dispatch_mode."""
    from genesis.cc.session_manager import SessionManager

    FAKE_PID = 54321
    CC_SESSION_UUID = "cc-uuid-from-cli"

    async def mock_run(invocation):
        # Fire on_spawn with fake PID (simulates what CCInvoker does)
        if invocation.on_spawn is not None:
            await invocation.on_spawn(FAKE_PID)
        return CCOutput(
            session_id=CC_SESSION_UUID,
            text='{"observations":["test"],"patterns":[],"recommendations":[]}',
            model_used="sonnet",
            cost_usd=0.02, input_tokens=500, output_tokens=200,
            duration_ms=5000, exit_code=0,
        )

    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=mock_run)

    mgr = SessionManager(db=db, invoker=invoker, day_boundary_hour=0)
    bridge = CCReflectionBridge(
        session_manager=mgr, invoker=invoker, db=db,
    )

    tick = TickResult(
        tick_id="t-backfill", timestamp="2026-04-16T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.DEEP, trigger_reason="test",
    )

    result = await bridge.reflect(Depth.DEEP, tick, db=db)
    assert result.success

    # Find the session row created by the bridge
    rows = await db.execute_fetchall(
        "SELECT id, pid, cc_session_id, metadata FROM cc_sessions "
        "WHERE session_type = 'background_reflection' ORDER BY started_at DESC LIMIT 1"
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["pid"] == FAKE_PID
    assert row["cc_session_id"] == CC_SESSION_UUID
    meta = json.loads(row["metadata"])
    assert meta["dispatch_mode"] == "cli"


@pytest.mark.asyncio
async def test_bridge_cc_session_id_after_retry(db):
    """After a strategic retry, cc_session_id reflects the RETRY output, not the first."""
    from genesis.cc.session_manager import SessionManager

    FIRST_CC_SID = "first-cc-session"
    RETRY_CC_SID = "retry-cc-session"
    call_count = 0

    async def mock_run(invocation):
        nonlocal call_count
        call_count += 1
        if invocation.on_spawn is not None:
            await invocation.on_spawn(50000 + call_count)
        if call_count == 1:
            return CCOutput(
                session_id=FIRST_CC_SID,
                text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
                model_used="claude-sonnet-4-6",
                cost_usd=0.02, input_tokens=500, output_tokens=200,
                duration_ms=5000, exit_code=0,
                model_requested="opus", downgraded=True,
            )
        return CCOutput(
            session_id=RETRY_CC_SID,
            text='{"observations":["obs"],"patterns":[],"recommendations":[]}',
            model_used="claude-opus-4-6",
            cost_usd=0.05, input_tokens=500, output_tokens=200,
            duration_ms=8000, exit_code=0,
            model_requested="opus", downgraded=False,
        )

    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=mock_run)

    mgr = SessionManager(db=db, invoker=invoker, day_boundary_hour=0)
    bridge = CCReflectionBridge(
        session_manager=mgr, invoker=invoker, db=db,
    )

    tick = TickResult(
        tick_id="t-retry", timestamp="2026-04-16T12:00:00",
        source="scheduled", signals=[], scores=[],
        classified_depth=Depth.STRATEGIC, trigger_reason="test",
    )

    with patch("genesis.cc.reflection_bridge._bridge.asyncio.sleep", new_callable=AsyncMock):
        result = await bridge.reflect(Depth.STRATEGIC, tick, db=db)

    assert result.success
    assert call_count == 2

    rows = await db.execute_fetchall(
        "SELECT pid, cc_session_id FROM cc_sessions "
        "WHERE session_type = 'background_reflection' ORDER BY started_at DESC LIMIT 1"
    )
    row = rows[0]
    # PID should be from the retry (50002), not the first run (50001)
    assert row["pid"] == 50002
    # cc_session_id should be from the retry, not the first run
    assert row["cc_session_id"] == RETRY_CC_SID


# ── store_reflection_output: Light skips primary observation ────────


@pytest.mark.asyncio
async def test_store_reflection_output_light_skips_primary(db):
    """Light depth should NOT create a reflection_output observation."""
    from genesis.cc.reflection_bridge._output import store_reflection_output

    tick = TickResult(
        tick_id="tick-light-1",
        timestamp="2026-05-30T12:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.LIGHT,
        trigger_reason="test",
    )
    output = CCOutput(
        session_id="refl-light-1",
        text=json.dumps({
            "assessment": "All systems normal.",
            "patterns": [],
            "recommendations": [],
            "confidence": 0.7,
            "focus_area": "situation",
            "escalate_to_deep": False,
            "escalation_reason": "",
            "user_model_updates": [],
            "surplus_candidates": [],
        }),
        model_used="haiku",
        cost_usd=0.001,
        input_tokens=100,
        output_tokens=50,
        duration_ms=1000,
        exit_code=0,
    )

    await store_reflection_output(Depth.LIGHT, tick, output, db=db)

    # reflection_output should NOT exist
    rows = await db.execute_fetchall(
        "SELECT type FROM observations WHERE source = 'cc_reflection_light' "
        "AND type = 'reflection_output'"
    )
    assert len(rows) == 0, "Light should not create reflection_output observations"

    # reflection_summary SHOULD exist
    rows = await db.execute_fetchall(
        "SELECT type, content FROM observations WHERE source = 'cc_reflection_light' "
        "AND type = 'reflection_summary'"
    )
    assert len(rows) == 1, "Light should still create reflection_summary"
    assert "All systems normal" in rows[0]["content"]


@pytest.mark.asyncio
async def test_store_reflection_summary_parses_fenced_output(db):
    """A ```json-fenced light output still yields a structured summary.

    Before the fix, _store_reflection_summary json.loads'd the raw text while
    its sibling parse sites fence-stripped first — so fenced output fell to
    the raw-text fallback and the summary stored the fence dump instead of
    the assessment."""
    from genesis.cc.reflection_bridge._output import store_reflection_output

    tick = TickResult(
        tick_id="tick-fenced-1",
        timestamp="2026-05-30T14:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.LIGHT,
        trigger_reason="test",
    )
    payload = json.dumps({
        "assessment": "Fenced output parsed correctly.",
        "patterns": [],
        "recommendations": [],
        "confidence": 0.8,
        "focus_area": "situation",
        "escalate_to_deep": False,
        "escalation_reason": "",
        "user_model_updates": [],
        "surplus_candidates": [],
    })
    output = CCOutput(
        session_id="refl-fenced-1",
        text=f"```json\n{payload}\n```",
        model_used="haiku",
        cost_usd=0.001,
        input_tokens=100,
        output_tokens=50,
        duration_ms=1000,
        exit_code=0,
    )

    await store_reflection_output(Depth.LIGHT, tick, output, db=db)

    rows = await db.execute_fetchall(
        "SELECT content FROM observations WHERE source = 'cc_reflection_light' "
        "AND type = 'reflection_summary'"
    )
    assert len(rows) == 1, "Fenced light output should still create a reflection_summary"
    content = rows[0]["content"]
    assert "Fenced output parsed correctly." in content
    assert "```" not in content, "Summary must contain the parsed assessment, not the raw fence dump"


@pytest.mark.asyncio
async def test_store_reflection_output_strategic_keeps_primary(db):
    """Strategic depth should still create reflection_output observation."""
    from genesis.cc.reflection_bridge._output import store_reflection_output

    tick = TickResult(
        tick_id="tick-strat-1",
        timestamp="2026-05-30T12:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.STRATEGIC,
        trigger_reason="test",
    )
    output = CCOutput(
        session_id="refl-strat-1",
        text=json.dumps({
            "assessment": "Strategic weekly review.",
            "observations": ["obs1"],
        }),
        model_used="opus",
        cost_usd=0.10,
        input_tokens=2000,
        output_tokens=1000,
        duration_ms=30000,
        exit_code=0,
    )

    await store_reflection_output(Depth.STRATEGIC, tick, output, db=db)

    # Strategic SHOULD create reflection_output
    rows = await db.execute_fetchall(
        "SELECT type FROM observations WHERE source = 'cc_reflection_strategic' "
        "AND type = 'reflection_output'"
    )
    assert len(rows) == 1, "Strategic should still create reflection_output"


@pytest.mark.asyncio
async def test_strategic_fenced_output_extracts_focus_and_summary(db):
    """A ```json-fenced STRATEGIC output still yields focus_next_week and a
    structured summary — pins the fence handling on the strategic path
    (_extract_strategic_focus), not just LIGHT."""
    from genesis.cc.reflection_bridge._output import store_reflection_output

    tick = TickResult(
        tick_id="tick-strat-fenced-1",
        timestamp="2026-05-30T15:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.STRATEGIC,
        trigger_reason="test",
    )
    payload = json.dumps({
        "assessment": "Strategic fenced output parsed correctly.",
        "observations": [],
        "focus_next_week": "Consolidate the intake pipeline fixes.",
    })
    output = CCOutput(
        session_id="refl-strat-fenced-1",
        text=f"```json\n{payload}\n```",
        model_used="opus",
        cost_usd=0.10,
        input_tokens=2000,
        output_tokens=1000,
        duration_ms=30000,
        exit_code=0,
    )

    await store_reflection_output(Depth.STRATEGIC, tick, output, db=db)

    focus_rows = await db.execute_fetchall(
        "SELECT content FROM cognitive_state WHERE section = 'pending_actions'"
    )
    assert len(focus_rows) == 1, "Fenced strategic output should store focus_next_week"
    assert "Consolidate the intake pipeline fixes." in focus_rows[0]["content"]

    summary_rows = await db.execute_fetchall(
        "SELECT content FROM observations WHERE source = 'cc_reflection_strategic' "
        "AND type = 'reflection_summary'"
    )
    assert len(summary_rows) == 1
    assert "```" not in summary_rows[0]["content"]


# ── build_light_prompt_enriched: prior context injection ────────────


@pytest.mark.asyncio
async def test_light_prompt_includes_prior_context(db):
    """Light prompt should include prior summary when one exists."""
    from genesis.cc.reflection_bridge._prompts import build_light_prompt_enriched
    from genesis.db.crud import observations

    # Create a prior reflection_summary observation
    await observations.create(
        db,
        id=str(uuid.uuid4()),
        source="cc_reflection_light",
        type="reflection_summary",
        content="CPU spike resolved. Memory stable at 60%.",
        priority="medium",
        created_at=datetime.now(UTC).isoformat(),
    )

    tick = TickResult(
        tick_id="tick-ctx-1",
        timestamp="2026-05-30T13:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.LIGHT,
        trigger_reason="test",
    )

    assembler = AsyncMock()
    ctx = AsyncMock()
    ctx.signals_text = "error_count=0 [normal]"
    ctx.cognitive_state = "Idle"
    ctx.user_profile = None
    ctx.user_model = None
    ctx.memory_hits = None
    assembler.assemble = AsyncMock(return_value=ctx)

    prompt = await build_light_prompt_enriched(
        tick, "situation", "## Focus: Situation Assessment",
        db=db, context_assembler=assembler,
    )

    assert "Previous Light Cycle Finding" in prompt
    assert "CPU spike resolved" in prompt
    assert "Do NOT repeat" in prompt


@pytest.mark.asyncio
async def test_light_prompt_no_prior_context(db):
    """Light prompt should work without prior summary."""
    from genesis.cc.reflection_bridge._prompts import build_light_prompt_enriched

    tick = TickResult(
        tick_id="tick-ctx-2",
        timestamp="2026-05-30T13:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.LIGHT,
        trigger_reason="test",
    )

    assembler = AsyncMock()
    ctx = AsyncMock()
    ctx.signals_text = "error_count=0 [normal]"
    ctx.cognitive_state = "Idle"
    ctx.user_profile = None
    ctx.user_model = None
    ctx.memory_hits = None
    assembler.assemble = AsyncMock(return_value=ctx)

    prompt = await build_light_prompt_enriched(
        tick, "situation", "## Focus: Situation Assessment",
        db=db, context_assembler=assembler,
    )

    assert "Previous Light Cycle Finding" not in prompt
    assert "Perform a Light reflection" in prompt


# ── Signal integrity (PR-5b): canonical block + headings ───────────────────


def _signal_tick():
    from genesis.awareness.types import SignalReading

    return TickResult(
        tick_id="tick-sig-1",
        timestamp="2026-03-07T12:00:00",
        source="scheduled",
        signals=[
            SignalReading(
                name="autonomy_activity", value=0.7, source="autonomy_state",
                collected_at="2026-03-07T12:00:00+00:00",
                baseline_note="0.0=stable",
            ),
            SignalReading(
                name="memory_backlog", value=0.2, source="observations",
                collected_at="2026-03-07T12:00:00+00:00",
            ),
        ],
        scores=[],
        classified_depth=Depth.DEEP,
        trigger_reason="test",
    )


async def test_prompt_uses_canonical_signal_heading(db):
    """Every depth's prompt labels the live tick block canonically."""
    from genesis.cc.reflection_bridge._prompts import build_reflection_prompt

    tick = _signal_tick()
    for depth in (Depth.LIGHT, Depth.DEEP):
        prompt, _o, _s = await build_reflection_prompt(
            depth=depth, tick=tick, db=db,
            context_gatherer=None, context_assembler=None,
            prompt_dir=Path("/nonexistent"),
        )
        assert "## Live Tick Signals (canonical)" in prompt
        assert "ONLY signals you may cite" in prompt
        assert "Signals: " not in prompt  # old inline label gone


async def test_prompt_signal_lines_are_canonical_format(db):
    """The tick block uses the rich canonical line format (parity with the
    ContextAssembler path) — name: value (source=...), newline-joined."""
    from genesis.awareness.signal_format import format_signals
    from genesis.cc.reflection_bridge._prompts import _format_signals_from_tick

    tick = _signal_tick()
    expected = format_signals(
        tick.signals, staleness=tick.signal_staleness or {}, empty="none",
    )
    assert _format_signals_from_tick(tick) == expected
    for s in tick.signals:
        assert f"{s.name}: {s.value} (source={s.source})" in expected

# ── Topic delivery gating (PR-5a): parsed fields only, never raw text ──────


def _cc_output(text: str) -> CCOutput:
    return CCOutput(
        session_id="refl-topic-1",
        text=text,
        model_used="haiku",
        cost_usd=0.001,
        input_tokens=100,
        output_tokens=50,
        duration_ms=1000,
        exit_code=0,
    )


def test_topic_summary_parse_failure_one_liner():
    """Unparseable output → liveness one-liner; raw text NEVER leaks."""
    from genesis.cc.reflection_bridge._output import format_topic_summary

    raw = "That last tool call was a mistake INTERNAL-CHATTER-MARKER {broken"
    msg = format_topic_summary(Depth.DEEP, _cc_output(raw))
    assert "Deep Reflection" in msg
    assert "not parseable" in msg
    assert "INTERNAL-CHATTER-MARKER" not in msg


def test_topic_summary_structured_fields():
    from genesis.cc.reflection_bridge._output import format_topic_summary

    payload = json.dumps({
        "assessment": "Steady state; memory pipeline healthy.",
        "observations": ["obs one", "obs two", "obs three", "obs four"],
        "focus_next": "Watch the embedding backlog.",
        "confidence": 0.8,
    })
    msg = format_topic_summary(Depth.LIGHT, _cc_output(f"```json\n{payload}\n```"))
    assert "Light Reflection" in msg
    assert "Steady state; memory pipeline healthy." in msg
    assert "obs one" in msg and "obs three" in msg
    assert "obs four" not in msg  # capped at 3
    assert "Watch the embedding backlog." in msg


def test_topic_summary_structured_observation_shows_every_line():
    """A four-line observation shows all four lines whole, Evidence included,
    even when the full entry is longer than the old 300-character cut."""
    from genesis.cc.reflection_bridge._output import format_topic_summary

    entry = (
        "Observation: The embedding backlog stopped draining after the 03:00 restart.\n"
        "Evidence: " + "queue depth readings from the health snapshot, " * 6 + "\n"
        "Why it matters: Recall quality falls as unembedded memories accumulate.\n"
        "Next: Restart the embedding worker; done when queue depth reaches zero."
    )
    assert len(entry) > 300
    msg = format_topic_summary(
        Depth.DEEP, _cc_output(json.dumps({"observations": [entry]})),
    )
    for line in entry.splitlines():
        assert line.strip() in msg
    assert "not shown" not in msg


def test_topic_observation_keeps_wrapped_continuation_lines():
    """A labelled value wrapped onto a continuation line keeps that line, in
    order: nothing is filtered by label."""
    from genesis.cc.reflection_bridge import _output

    entry = (
        "Observation: queue stalled\n"
        "Evidence: health snapshot\n"
        "Why it matters: recall degrades\n"
        "Next: restart the embedding worker\n"
        "done when queue depth reaches zero"
    )
    assert _output._topic_observation(entry) == entry


def test_topic_observation_budgets_escaped_length():
    """The budget counts what Telegram receives: an entity-heavy observation
    whose RAW text fits still stops when its ESCAPED text would not."""
    from genesis.cc.reflection_bridge import _output

    line = "a&b " * 60  # 240 raw characters, 480 once each & becomes &amp;
    entry = "\n".join([line.strip()] * 4)
    assert len(entry) <= _output._TOPIC_OBS_MAX  # the raw text would all fit
    shown = _output._topic_observation(entry)
    kept = shown.splitlines()[:-1]
    assert shown.splitlines()[-1] == "… (2 more lines not shown)"
    assert sum(len(k) + 1 for k in kept) - 1 <= _output._TOPIC_OBS_MAX
    assert all("&amp;" in k and "&b" not in k for k in kept)


def test_topic_observation_never_splits_an_entity():
    """A shortened line is cut on the RAW text and escaped afterwards, so no
    cut position can leave a partial entity, and the result fits the escaped
    budget."""
    import re

    from genesis.cc.reflection_bridge import _output

    bad = re.compile(r"&(?!(?:amp|lt|gt);)")
    for pad in range(12):
        line = "w" * pad + " " + "R&D <x> " * 400
        shown = _output._topic_observation(line)
        first = shown.splitlines()[0]
        assert first.endswith("(shortened)")
        assert len(first) <= _output._TOPIC_OBS_MAX
        assert not bad.search(shown), (pad, shown[-40:])
        assert "<" not in shown and ">" not in shown
        assert "&amp;amp;" not in shown and "&amp;lt;" not in shown
    # No spaces: no word boundary rescues an escape-then-cut design here, so
    # only cutting the raw text before escaping keeps every entity whole.
    for pad in range(6):
        shown = _output._topic_observation("x" * pad + "&<>" * 800)
        first = shown.splitlines()[0]
        assert first.endswith("(shortened)")
        assert len(first) <= _output._TOPIC_OBS_MAX
        assert not bad.search(shown), (pad, shown[-40:])
        assert "<" not in shown and ">" not in shown


def test_topic_observation_marks_omitted_lines_singular_and_plural():
    """Lines past the budget are counted in an omission marker, structured
    entries included."""
    from genesis.cc.reflection_bridge import _output

    obs = "Observation: " + "o" * 300
    ev = "Evidence: " + "e" * 500
    why = "Why it matters: " + "w" * 500
    nxt = "Next: restart the worker"
    two = _output._topic_observation("\n".join([obs, ev, why, nxt]))
    assert two.splitlines() == [obs, ev, "… (2 more lines not shown)"]
    one = _output._topic_observation("\n".join([obs, ev, why]))
    assert one.splitlines() == [obs, ev, "… (1 more line not shown)"]


def test_topic_summary_escapes_observation_once():
    """The observation reaches the topic escaped exactly once."""
    from genesis.cc.reflection_bridge._output import format_topic_summary

    payload = json.dumps({"observations": ["R&D <tag> said \"hi\""]})
    msg = format_topic_summary(Depth.DEEP, _cc_output(payload))
    assert "• R&amp;D &lt;tag&gt; said \"hi\"" in msg
    assert "&amp;amp;" not in msg


def test_topic_observation_states_what_it_leaves_out():
    from genesis.cc.reflection_bridge import _output

    lines = [f"line {i} " + "x" * 300 for i in range(6)]
    shown = _output._topic_observation("\n".join(lines))
    assert shown.startswith("line 0 ")
    assert shown.endswith("more lines not shown)")
    for kept in shown.splitlines()[:-1]:
        assert kept in lines  # whole lines only, never cut mid-line


def test_topic_observation_shortens_one_overlong_line_at_a_word():
    from genesis.cc.reflection_bridge import _output

    shown = _output._topic_observation("word " * 400)
    assert shown.endswith("(shortened)")
    assert len(shown) <= _output._TOPIC_OBS_MAX
    kept = shown.removesuffix(_output._SHORTENED)
    assert kept.split() and all(w == "word" for w in kept.split())
    assert kept.endswith("word")  # cut lands on a word boundary


def test_topic_observation_long_token_is_not_reduced_to_one_word():
    """A word boundary that would keep less than half of what fits (a long
    URL or hash after one short word) gives way to a mid-token cut."""
    from genesis.cc.reflection_bridge import _output

    shown = _output._topic_observation("see " + "b" * 3000)
    assert shown.endswith("(shortened)")
    assert len(shown) > _output._TOPIC_OBS_MAX // 2
    assert len(shown) <= _output._TOPIC_OBS_MAX


def test_topic_observation_counts_the_line_separator():
    """Two 600-character lines joined by a newline make 1201 characters,
    one over the budget, so the second line is left out."""
    from genesis.cc.reflection_bridge import _output

    a, b = "a" * 600, "b" * 600
    assert _output._topic_observation(f"{a}\n{b}").splitlines() == [
        a, "… (1 more line not shown)",
    ]
    c = "c" * 599
    assert _output._topic_observation(f"{a}\n{c}") == f"{a}\n{c}"


def test_topic_observation_overlong_first_line_still_counts_the_rest():
    from genesis.cc.reflection_bridge import _output

    shown = _output._topic_observation("word " * 400 + "\nsecond line\nthird line")
    first, last = shown.splitlines()[0], shown.splitlines()[-1]
    assert first.endswith("(shortened)")
    assert last == "… (2 more lines not shown)"


def test_salvage_prompt_requests_four_line_observations():
    from genesis.cc.reflection_bridge import _output

    prompt = _output._SALVAGE_PROMPT
    for label in ("Observation:", "Evidence:", "Why it matters:", "Next:"):
        assert label in prompt
    assert "not stated in the source" in prompt


def test_topic_observation_plain_text_unchanged():
    from genesis.cc.reflection_bridge import _output

    assert _output._topic_observation("  a short finding  ") == "a short finding"


def test_topic_summary_no_fields_one_liner():
    from genesis.cc.reflection_bridge._output import format_topic_summary

    msg = format_topic_summary(
        Depth.DEEP, _cc_output(json.dumps({"confidence": 0.9})),
    )
    assert "no summary fields" in msg


def test_topic_summary_escapes_html():
    from genesis.cc.reflection_bridge._output import format_topic_summary

    payload = json.dumps({"assessment": "a <b>bold</b> & risky claim"})
    msg = format_topic_summary(Depth.LIGHT, _cc_output(payload))
    assert "&lt;b&gt;" in msg
    assert "&amp;" in msg


@pytest.mark.asyncio
async def test_send_to_topic_sends_prebuilt_text():
    from unittest.mock import AsyncMock

    from genesis.cc.reflection_bridge._output import send_to_topic

    tm = AsyncMock()
    await send_to_topic("sid", Depth.DEEP, "<b>Deep Reflection</b>\n\nready", topic_manager=tm)
    tm.send_to_category.assert_awaited_once_with(
        "reflection_deep", "<b>Deep Reflection</b>\n\nready",
    )


@pytest.mark.asyncio
async def test_store_reflection_summary_skips_unparseable(db):
    """Parse failure no longer stores raw text as a reflection_summary
    observation (the phantom-claim feedback loop source)."""
    from genesis.cc.reflection_bridge._output import store_reflection_output

    tick = TickResult(
        tick_id="tick-garbage-1",
        timestamp="2026-05-30T14:00:00",
        source="scheduled",
        signals=[],
        scores=[],
        classified_depth=Depth.LIGHT,
        trigger_reason="test",
    )
    output = _cc_output("tool-call chatter, definitely { not json")
    await store_reflection_output(Depth.LIGHT, tick, output, db=db)

    rows = await db.execute_fetchall(
        "SELECT content FROM observations WHERE type = 'reflection_summary'"
    )
    assert rows == []


async def test_unparseable_deep_output_fails_its_session_row(db, bridge, tick, mock_session_mgr):
    """A CLI deep reflection ends its row AFTER routing, so output the router
    could not read is recorded failed, whatever the session reported."""
    bridge._output_router = AsyncMock()  # enable the deep routing path
    mock_route = AsyncMock(return_value={"parse_failed": True})
    with patch("genesis.cc.reflection_bridge._bridge.route_deep_output", mock_route):
        result = await bridge.reflect(depth=Depth.DEEP, tick=tick, db=db)

    assert not result.success
    mock_session_mgr.complete.assert_awaited_once()
    kwargs = mock_session_mgr.complete.await_args.kwargs
    assert (kwargs["outcome"], kwargs["outcome_reason"]) == ("failed", "unparseable_output")


async def test_routed_deep_output_ends_its_row_once_as_reported(db, bridge, tick, mock_session_mgr):
    bridge._output_router = AsyncMock()
    mock_route = AsyncMock(return_value={"observations_written": 1})
    with patch("genesis.cc.reflection_bridge._bridge.route_deep_output", mock_route):
        result = await bridge.reflect(depth=Depth.DEEP, tick=tick, db=db)

    assert result.success
    mock_session_mgr.complete.assert_awaited_once()
    kwargs = mock_session_mgr.complete.await_args.kwargs
    assert (kwargs["outcome"], kwargs["outcome_reason"]) == (None, None)


# ── A raise still ends the run's session row ────────────────────────────────


def _quota_error():
    from genesis.cc.exceptions import CCQuotaExhaustedError

    return CCQuotaExhaustedError(
        '{"stop_reason":"stop_sequence"}',
        raw_text="You've hit your weekly limit · resets 4pm (America/New_York)",
    )


_QUOTA_REASON = "CCQuotaExhaustedError: You've hit your weekly limit · resets 4pm (America/New_York)"


async def _open_row(db, session_id: str, status: str = "active") -> str:
    from genesis.db.crud import cc_sessions

    now = "2026-12-07T15:00:00+00:00"
    await cc_sessions.create(
        db, id=session_id, session_type="background_reflection", model="sonnet",
        started_at=now, last_activity_at=now, status=status, source_tag="test",
    )
    return session_id


def _bridge_with(db, mock_session_mgr, session_id, invoker):
    mock_session_mgr.create_background = AsyncMock(return_value={"id": session_id})
    return CCReflectionBridge(session_manager=mock_session_mgr, invoker=invoker, db=db)


async def test_reflect_marks_session_failed_when_the_call_raises(db, mock_session_mgr, tick):
    """A spent quota raises instead of returning an error output. The row is
    failed with that reason at once, not left active for the idle sweep."""
    from genesis.cc.exceptions import CCQuotaExhaustedError

    sid = await _open_row(db, "bg-quota")
    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=_quota_error())
    b = _bridge_with(db, mock_session_mgr, sid, invoker)

    with pytest.raises(CCQuotaExhaustedError):
        await b.reflect(Depth.DEEP, tick, db=db)

    mock_session_mgr.fail.assert_awaited_once_with(sid, reason=_QUOTA_REASON)


@pytest.mark.parametrize("method", ["run_weekly_assessment", "run_quality_calibration"])
async def test_scheduled_reviews_mark_session_failed_when_the_call_raises(
    db, mock_session_mgr, method
):
    from genesis.cc.exceptions import CCQuotaExhaustedError

    sid = await _open_row(db, f"bg-{method}")
    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=_quota_error())
    b = _bridge_with(db, mock_session_mgr, sid, invoker)
    gatherer = AsyncMock()
    gatherer.gather_for_assessment = AsyncMock(return_value={})
    gatherer.gather_for_calibration = AsyncMock(return_value={})
    b.set_context_gatherer(gatherer)

    with pytest.raises(CCQuotaExhaustedError):
        await getattr(b, method)(db)

    mock_session_mgr.fail.assert_awaited_once_with(sid, reason=_QUOTA_REASON)


async def test_a_raise_after_the_call_also_ends_the_row(
    db, mock_session_mgr, mock_invoker, tick, monkeypatch
):
    """A deep reflection ends its row only after its output is salvaged and
    routed; a raise there (here, the salvage step) fails the row with that
    error rather than leaving it active."""
    from genesis.cc.reflection_bridge import _bridge

    sid = await _open_row(db, "bg-salvage")
    b = _bridge_with(db, mock_session_mgr, sid, mock_invoker)
    monkeypatch.setattr(
        _bridge, "salvage_deep_reflection_json", AsyncMock(side_effect=RuntimeError("salvage broke"))
    )

    with pytest.raises(RuntimeError, match="salvage broke"):
        await b.reflect(Depth.DEEP, tick, db=db)

    mock_session_mgr.complete.assert_not_awaited()
    mock_session_mgr.fail.assert_awaited_once_with(sid, reason="RuntimeError: salvage broke")


async def test_a_row_already_ended_is_not_ended_again(db, mock_session_mgr, tick):
    from genesis.cc.exceptions import CCQuotaExhaustedError

    sid = await _open_row(db, "bg-done", status="completed")
    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=_quota_error())
    b = _bridge_with(db, mock_session_mgr, sid, invoker)

    with pytest.raises(CCQuotaExhaustedError):
        await b.reflect(Depth.DEEP, tick, db=db)

    mock_session_mgr.fail.assert_not_awaited()


async def test_a_failing_fail_never_masks_the_original_error(db, mock_session_mgr, tick):
    """If recording the failure itself fails, the caller still sees the real error."""
    from genesis.cc.exceptions import CCQuotaExhaustedError

    sid = await _open_row(db, "bg-x")
    invoker = AsyncMock()
    invoker.run = AsyncMock(side_effect=_quota_error())
    b = _bridge_with(db, mock_session_mgr, sid, invoker)
    mock_session_mgr.fail = AsyncMock(side_effect=RuntimeError("db locked"))

    with pytest.raises(CCQuotaExhaustedError):
        await b.reflect(Depth.DEEP, tick, db=db)
    mock_session_mgr.fail.assert_awaited_once()
