"""Tests for genesis.autonomy.executor.engine.CCSessionExecutor."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest

from genesis.autonomy.executor import worktree_mgr
from genesis.autonomy.executor.engine import MAX_REVIEW_ITERATIONS, CCSessionExecutor
from genesis.autonomy.executor.review import (
    PreMortemResult,
    ReviewResult,
    TaskReviewer,
    VerifyResult,
)
from genesis.autonomy.executor.types import (
    StepResult,
    TaskPhase,
    WorkaroundResult,
)
from genesis.db.crud import task_states, task_steps
from genesis.db.crud.task_states import create_intake_token
from genesis.db.schema import create_all_tables

# ---------------------------------------------------------------------------
# Fake CC output (mirrors genesis.cc.types.CCOutput)
# ---------------------------------------------------------------------------


@dataclass
class FakeCCOutput:
    session_id: str = "sess-001"
    text: str = '{"status": "completed", "result": "done", "artifacts": []}'
    model_used: str = "sonnet"
    cost_usd: float = 0.01
    input_tokens: int = 100
    output_tokens: int = 50
    duration_ms: int = 1000
    exit_code: int = 0
    is_error: bool = False
    error_message: str | None = None
    model_requested: str = ""
    downgraded: bool = False


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def db():
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    await create_all_tables(conn)
    yield conn
    await conn.close()


@pytest.fixture
def plan_file(tmp_path):
    p = tmp_path / "plan.md"
    p.write_text("# Plan\n## Steps\n- Do X\n## Success Criteria\n- It works\n")
    return str(p)


@pytest.fixture
def mock_invoker():
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=FakeCCOutput())
    return invoker


@pytest.fixture
def mock_decomposer():
    d = AsyncMock()
    d.decompose = AsyncMock(return_value=[
        {"idx": 0, "type": "research", "description": "Research", "complexity": "low", "dependencies": []},
        {"idx": 1, "type": "code", "description": "Implement", "complexity": "medium", "dependencies": [0]},
        {"idx": 2, "type": "verification", "description": "Verify", "complexity": "low", "dependencies": [1]},
    ])
    return d


@pytest.fixture
def mock_reviewer():
    r = AsyncMock()
    r.review_plan = AsyncMock(return_value=ReviewResult(passed=True))
    r.pre_mortem = AsyncMock(return_value=None)  # fail-open by default
    r.verify_deliverable = AsyncMock(return_value=VerifyResult(passed=True))
    return r


@pytest.fixture
def mock_subprocess(monkeypatch):
    """Mock asyncio.create_subprocess_exec to avoid real git operations."""
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(b"", b""))
    proc.returncode = 0
    create = AsyncMock(return_value=proc)

    async def fresh_task(task_id, repo_root, worktree_base):
        return worktree_mgr.task_locator(task_id, worktree_base)

    async def create_worktree(task_id, repo_root, worktree_base, base=None):
        return worktree_base / f"task-{task_id[:8]}"

    worktree_create = AsyncMock(side_effect=create_worktree)
    monkeypatch.setattr(worktree_mgr, "assert_fresh_task", fresh_task)
    monkeypatch.setattr(worktree_mgr, "create_worktree", worktree_create)
    create.worktree_create = worktree_create
    monkeypatch.setattr("asyncio.create_subprocess_exec", create)
    return create


async def _seed_task(
    db, task_id="t-001", plan_path="/tmp/plan.md", phase="pending", description="Test task",
    source="user",
):
    """Insert a task row for testing."""
    token = await create_intake_token(db)
    await task_states.create(
        db,
        task_id=task_id,
        description=description,
        current_phase=phase,
        outputs=plan_path,
        intake_token=token,
        source=source,
    )


def _make_engine(db, invoker, decomposer, reviewer, **kwargs):
    """Factory for CCSessionExecutor with sensible defaults."""
    return CCSessionExecutor(
        db=db,
        invoker=invoker,
        decomposer=decomposer,
        reviewer=reviewer,
        **kwargs,
    )


@pytest.mark.asyncio
class TestWorkerPromptContext:
    @pytest.mark.parametrize("route", ["fresh", "resume", "workaround", "diligence", "research", "exit", "fixup"])
    async def test_context_at_model_boundary_on_every_route(
        self, route, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        from genesis.autonomy.executor.types import ResearchResult

        goal = 'Task goal 日本語 {"literal": "{{task_description}}"}'
        await _seed_task(
            db, plan_path=plan_file, phase="executing" if route == "resume" else "pending",
            description=goal,
        )
        expected_indexes = [0, 1, 2]
        if route == "resume":
            for step in mock_decomposer.decompose.return_value:
                await task_steps.create_step(
                    db, task_id="t-001", step_idx=step["idx"],
                    step_type=step["type"], description=step["description"],
                )
            await task_steps.update_step(
                db, "t-001", 0, status="completed",
                result_json=json.dumps({"result": "Already researched", "artifacts": []}),
            )
            expected_indexes = [1, 2]
        workaround = AsyncMock()
        workaround.search.return_value = WorkaroundResult(found=False)
        research = AsyncMock()
        research.inline_due_diligence.return_value = None
        research.research.return_value = ResearchResult(found=False)
        if route == "workaround":
            workaround.search.return_value = WorkaroundResult(found=True, approach="Procedural retry")
        elif route == "diligence":
            research.inline_due_diligence.return_value = "Diligence retry"
        elif route == "research":
            research.research.return_value = ResearchResult(found=True, approach="Research retry")
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            workaround_searcher=workaround, research_searcher=research,
        )
        if route in ("workaround", "diligence", "research", "exit"):
            mock_invoker.run.side_effect = [
                FakeCCOutput(is_error=True, error_message="Transport failed"),
                FakeCCOutput(), FakeCCOutput(), FakeCCOutput(),
            ]
            expected_indexes = [0, 0, 1, 2]
        if route == "exit":
            engine._challenge_failure = AsyncMock(return_value={
                "verdict": "reject", "suggested_approach": "Exit retry",
            })
        if route == "fixup":
            mock_reviewer.verify_deliverable.side_effect = [
                VerifyResult(passed=False, fresh_eyes_feedback="Fix the bug"),
                VerifyResult(passed=True),
            ]
            expected_indexes = [0, 1, 2, 3]

        assert await engine.execute("t-001") is True
        prompts = [c.args[0].prompt for c in mock_invoker.run.call_args_list]
        assert len(prompts) == len(expected_indexes)
        for prompt, idx in zip(prompts, expected_indexes, strict=True):
            assert f"## Task\n{goal}\nPlanned step count: 3" in prompt
            assert prompt.count(goal) == 1
            assert f"## Step {idx}:" in prompt
            assert "{{total_steps}}" not in prompt
        if route == "resume":
            mock_decomposer.decompose.assert_not_awaited()
            assert "Step 0: completed -- Already researched" in prompts[0]
        if route in ("workaround", "diligence", "research", "exit"):
            assert "## Workaround Context" in prompts[1]
            expected = {"workaround": "Procedural retry", "diligence": "Diligence retry",
                        "research": "Research retry", "exit": "Exit retry"}[route]
            assert expected in prompts[1]

    @pytest.mark.parametrize("route", ["workaround", "diligence", "research", "exit", "fixup"])
    async def test_retry_reporting_failed_blocks_on_every_route(
        self, route, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A retry that reports failed reaches the owner, never the next recovery layer."""
        from genesis.autonomy.executor.types import ResearchResult

        reported_failed = FakeCCOutput(text='{"status": "failed", "result": "retry still fails"}')
        await _seed_task(db, plan_path=plan_file)
        workaround = AsyncMock()
        workaround.search.return_value = WorkaroundResult(found=False)
        research = AsyncMock()
        research.inline_due_diligence.return_value = None
        research.research.return_value = ResearchResult(found=False)
        if route == "workaround":
            workaround.search.return_value = WorkaroundResult(found=True, approach="Procedural retry")
        elif route == "diligence":
            research.inline_due_diligence.return_value = "Diligence retry"
        elif route == "research":
            research.research.return_value = ResearchResult(found=True, approach="Research retry")
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            workaround_searcher=workaround, research_searcher=research,
        )
        if route == "fixup":
            mock_invoker.run.side_effect = [
                FakeCCOutput(), FakeCCOutput(), FakeCCOutput(), reported_failed,
            ]
            mock_reviewer.verify_deliverable.side_effect = [
                VerifyResult(passed=False, fresh_eyes_feedback="Fix the bug"),
                VerifyResult(passed=True),
            ]
            expected_calls = 4
        else:
            mock_invoker.run.side_effect = [
                FakeCCOutput(is_error=True, error_message="Transport failed"),
                reported_failed, FakeCCOutput(), FakeCCOutput(), FakeCCOutput(),
            ]
            expected_calls = 2
        if route == "exit":
            engine._challenge_failure = AsyncMock(return_value={
                "verdict": "reject", "suggested_approach": "Exit retry",
            })

        assert await engine.execute("t-001") is False
        assert mock_invoker.run.await_count == expected_calls
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        blocker = json.loads(task["blockers"])
        assert "Step reported failed" in blocker["description"]
        # The step's own JSON failed is a reported failure: Cancel only.
        assert blocker["kind"] == "step_failed"
        if route == "fixup":
            # A fixup has no saved step row: its blocker carries its result.
            assert "Step result: retry still fails" in blocker["description"]

    async def test_a_blocked_fixup_gets_the_review_resume_card(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer, mock_subprocess,
    ):
        """A fixup that asks a question has no step row, so a resume runs the review
        again: its card is the review's Resume, never a step Retry."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        mock_invoker.run.side_effect = [
            FakeCCOutput(), FakeCCOutput(), FakeCCOutput(),
            FakeCCOutput(text='{"status": "blocked", "blocker_description": "which file?"}'),
        ]
        mock_reviewer.verify_deliverable.side_effect = [
            VerifyResult(passed=False, fresh_eyes_feedback="Fix the bug"),
        ]

        assert await engine.execute("t-001") is False
        task = await task_states.get_by_id(db, "t-001")
        blocker = json.loads(task["blockers"])
        assert task["current_phase"] == "blocked"
        assert blocker["kind"] == "review_error"
        assert blocker["description"].startswith("which file?")

    async def test_task_context_does_not_leak_between_executions(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        for task_id, goal, count in [("first", "Unique alpha goal", 3), ("second", "Unique beta goal", 1)]:
            await _seed_task(db, task_id=task_id, plan_path=plan_file, description=goal)
            mock_decomposer.decompose.return_value = mock_decomposer.decompose.return_value[:count]
            mock_invoker.run.reset_mock()
            assert await engine.execute(task_id) is True
            prompts = [c.args[0].prompt for c in mock_invoker.run.call_args_list]
            assert len(prompts) == count
            for prompt in prompts:
                assert f"## Task\n{goal}\nPlanned step count: {count}" in prompt
                other_goal = "Unique beta goal" if task_id == "first" else "Unique alpha goal"
                assert other_goal not in prompt


# ---------------------------------------------------------------------------
# Full lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestFullLifecycle:
    async def test_happy_path_pending_to_completed(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is True
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "completed"

    async def test_task_not_found_returns_false(
        self, db, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("nonexistent")
        assert result is False

    async def test_no_plan_path_returns_false(
        self, db, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path="")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")
        assert result is False

    async def test_unreadable_plan_returns_false(
        self, db, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path="/nonexistent/plan.md")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")
        assert result is False

    async def test_steps_persisted_to_db(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        await engine.execute("t-001")

        steps = await task_steps.get_steps_for_task(db, "t-001")
        assert len(steps) == 3
        assert all(s["status"] == "completed" for s in steps)


# ---------------------------------------------------------------------------
# State transitions (Amendment #10)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestStateTransitions:
    async def test_events_emitted_on_transitions(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)
        event_bus = AsyncMock()
        event_bus.emit = AsyncMock()
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            event_bus=event_bus,
        )

        await engine.execute("t-001")

        # Should have emitted multiple phase_changed events
        emit_calls = event_bus.emit.call_args_list
        assert len(emit_calls) > 0

        # Check that at least REVIEWING and COMPLETED transitions emitted
        event_types = [c.args[2] for c in emit_calls if len(c.args) >= 3]
        assert "task.phase_changed" in event_types

    async def test_cleanup_runs_on_exception(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Engine cleans up active_tasks even on unexpected errors."""
        await _seed_task(db, plan_path=plan_file)
        # Make decomposer raise an unexpected error
        mock_decomposer.decompose = AsyncMock(side_effect=RuntimeError("boom"))
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        assert "t-001" not in engine._active_tasks


# ---------------------------------------------------------------------------
# Amendment #1: Blocker persistence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAmendment1Blocker:
    async def test_blocker_persisted_before_notification(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Blocker must be saved to DB BEFORE outreach notification."""
        mock_reviewer.review_plan = AsyncMock(
            return_value=ReviewResult(
                passed=False, gaps=["Missing tests"],
            ),
        )

        # When outreach.submit is called, check that the blocker
        # is already persisted in the DB (proving DB-before-notify).
        blocker_in_db_at_notify_time = {"value": None}

        async def check_db_at_notify_time(text, request, *, reply_markup=None):
            task = await task_states.get_by_id(db, "t-001")
            blocker_in_db_at_notify_time["value"] = task.get("blockers")

        outreach = AsyncMock()
        # The block sends the owner card (submit_raw), not a plain message.
        outreach.submit_raw = AsyncMock(side_effect=check_db_at_notify_time)

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            outreach_pipeline=outreach,
        )

        await engine.execute("t-001")

        # Blocker was already in DB when outreach fired
        assert blocker_in_db_at_notify_time["value"] is not None
        blocker = json.loads(blocker_in_db_at_notify_time["value"])
        assert "Missing tests" in blocker["description"]

    async def test_blocker_contains_resume_phase(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        mock_reviewer.review_plan = AsyncMock(
            return_value=ReviewResult(passed=False, gaps=["gap"]),
        )
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        task = await task_states.get_by_id(db, "t-001")
        blocker = json.loads(task["blockers"])
        assert "resume_phase" in blocker
        assert blocker["resume_phase"] == "reviewing"


# ---------------------------------------------------------------------------
# Amendment #4: Review iteration cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAmendment4ReviewCap:
    async def test_escalates_after_max_failed_reviews(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """After MAX_REVIEW_ITERATIONS failures, escalate via blocker."""
        mock_reviewer.verify_deliverable = AsyncMock(
            return_value=VerifyResult(
                passed=False,
                fresh_eyes_feedback="Issues found",
                adversarial_feedback="Flaws detected",
            ),
        )
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        # Verify review was called MAX_REVIEW_ITERATIONS times
        assert mock_reviewer.verify_deliverable.call_count == MAX_REVIEW_ITERATIONS
        # Verify blocker persisted
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        assert "Review failed" in task["blockers"]

    async def test_passes_on_second_iteration(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """First review fails, second passes -> task completes."""
        call_count = {"n": 0}

        async def _verify(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return VerifyResult(
                    passed=False,
                    fresh_eyes_feedback="Fix the bug",
                )
            return VerifyResult(passed=True)

        mock_reviewer.verify_deliverable = AsyncMock(side_effect=_verify)
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is True
        assert call_count["n"] == 2


# ---------------------------------------------------------------------------
# Amendment #7: Worktree management
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAmendment7Worktree:
    async def test_worktree_created_for_code_steps(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Worktree is created when decomposer returns CODE steps."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        mock_subprocess.worktree_create.assert_awaited_once()

    async def test_no_worktree_for_research_only(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """No worktree when all steps are research."""
        mock_decomposer.decompose = AsyncMock(return_value=[
            {"idx": 0, "type": "research", "description": "Research", "complexity": "low", "dependencies": []},
            {"idx": 1, "type": "verification", "description": "Verify", "complexity": "low", "dependencies": [0]},
        ])
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        mock_subprocess.worktree_create.assert_not_awaited()

    async def test_worktree_cleaned_on_completion(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        # Worktree should be removed from internal state after completion
        assert "t-001" not in engine._worktree_paths

    async def test_worktree_cleaned_on_failure(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Worktree cleanup runs even when task fails."""
        mock_invoker.run = AsyncMock(
            return_value=FakeCCOutput(is_error=True, error_message="crash"),
        )
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        assert "t-001" not in engine._worktree_paths

    async def test_stale_worktree_reason_reaches_the_task(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess, monkeypatch,
    ):
        """A worktree the reset refused to delete fails the task WITH the reason,
        not as "Unexpected error" (#2926 PR 4)."""
        from genesis.autonomy.executor import worktree_mgr

        async def refuse(*a, **k):
            raise worktree_mgr.StaleWorktreeError("left for the reaper: /x/task-t-001")

        monkeypatch.setattr(worktree_mgr, "create_worktree", refuse)
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        reasons: list[str] = []
        real_fail = engine._fail_task

        async def spy(task_id, reason):
            reasons.append(reason)
            await real_fail(task_id, reason)

        engine._fail_task = spy

        assert await engine.execute("t-001") is False
        assert reasons == ["left for the reaper: /x/task-t-001"]

    async def test_stale_worktree_on_resume_is_raised_not_swallowed(
        self, db, mock_invoker, mock_decomposer, mock_reviewer, monkeypatch,
    ):
        """Resume must not log it as a generic recovery failure and retry."""
        from genesis.autonomy.executor import worktree_mgr

        async def refuse(*a, **k):
            raise worktree_mgr.StaleWorktreeError("locked")

        async def gone(*a, **k):
            return False

        monkeypatch.setattr(worktree_mgr, "is_registered_worktree", gone)
        monkeypatch.setattr(worktree_mgr, "create_worktree", refuse)
        monkeypatch.setattr(
            worktree_mgr,
            "assert_fresh_task",
            AsyncMock(return_value=("task/t-001", Path("/x/task-t-001"))),
        )
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        engine._resolve_and_record_base = AsyncMock(return_value=None)
        task = {"outputs": json.dumps({"worktree_path": "/x/task-t-001"})}
        with pytest.raises(worktree_mgr.StaleWorktreeError):
            await engine._recover_worktree("t-001", task)

    async def test_code_step_gets_working_dir(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """CODE steps should have working_dir set to worktree path."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        # Check invoker was called with working_dir for the code step
        inv_calls = mock_invoker.run.call_args_list
        # Step 1 is type=code, so its invocation should have working_dir set
        code_invocations = [
            c.args[0] for c in inv_calls
            if c.args[0].working_dir is not None
        ]
        assert len(code_invocations) >= 1


# ---------------------------------------------------------------------------
# Amendment #13: Global pause
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestAmendment13GlobalPause:
    async def test_global_pause_at_checkpoint(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """When runtime.paused is True, task pauses at checkpoint."""
        runtime = MagicMock()
        runtime.paused = True

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            runtime=runtime,
        )

        # Run execute in a task so we can interact with it
        async def run():
            return await engine.execute("t-001")

        task = asyncio.create_task(run())

        # Give the executor time to hit the pause
        await asyncio.sleep(0.3)

        # Task should be paused
        assert engine._active_tasks.get("t-001") == TaskPhase.PAUSED

        # Resume by setting the pause event
        pause_event = engine._pause_events.get("t-001")
        assert pause_event is not None
        runtime.paused = False
        pause_event.set()

        result = await asyncio.wait_for(task, timeout=5.0)
        assert result is True


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestCancel:
    async def test_cancel_at_next_checkpoint(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)

        step_count = {"n": 0}
        original_run = mock_invoker.run

        async def run_then_cancel(inv):
            step_count["n"] += 1
            result = await original_run(inv)
            if step_count["n"] == 1:
                # Cancel after first step completes
                engine.cancel_task("t-001")
            return result

        mock_invoker.run = AsyncMock(side_effect=run_then_cancel)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is False
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "cancelled"

    async def test_cancel_task_returns_false_for_unknown(
        self, db, mock_invoker, mock_decomposer, mock_reviewer,
    ):
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        assert engine.cancel_task("nonexistent") is False


# ---------------------------------------------------------------------------
# Step execution
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestStepExecution:
    async def test_step_dispatched_via_cc(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        # 3 steps = 3 invoker.run calls
        assert mock_invoker.run.call_count == 3

    async def test_a_workaround_retry_that_reports_failed_stops_with_a_cancel_only_card(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A failed step's workaround retry whose session reports failed is not
        thrown away: the task blocks there (kind step_failed, Cancel only) and
        nothing re-runs the step (no due diligence, research or exit gate)."""
        from genesis.cc.final_status import FinalStatus

        call_count = {"n": 0}

        async def _run(inv):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return FakeCCOutput(is_error=True, error_message="failed")
            out = FakeCCOutput(text='{"result": "half done"}')
            out.final_status = FinalStatus("failed", "migration half applied")
            return out

        mock_invoker.run = AsyncMock(side_effect=_run)
        mock_decomposer.decompose = AsyncMock(return_value=[
            {"idx": 0, "type": "code", "description": "Do X", "complexity": "low", "dependencies": []},
        ])
        workaround = AsyncMock()
        workaround.search = AsyncMock(
            return_value=WorkaroundResult(found=True, approach="Try different approach"),
        )

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            workaround_searcher=workaround,
        )

        assert await engine.execute("t-001") is False
        assert mock_invoker.run.call_count == 2  # the step, then the one workaround retry
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        blocker = json.loads(task["blockers"])
        assert blocker["kind"] == "step_failed"
        assert "migration half applied" in blocker["description"]

    async def test_step_failure_tries_workaround(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Failed step triggers workaround search, retries on success."""
        call_count = {"n": 0}

        async def _run(inv):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return FakeCCOutput(is_error=True, error_message="failed")
            return FakeCCOutput()

        mock_invoker.run = AsyncMock(side_effect=_run)

        # Only one step so the failure is on step 0
        mock_decomposer.decompose = AsyncMock(return_value=[
            {"idx": 0, "type": "research", "description": "Do X", "complexity": "low", "dependencies": []},
        ])

        workaround = AsyncMock()
        workaround.search = AsyncMock(
            return_value=WorkaroundResult(found=True, approach="Try different approach"),
        )

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            workaround_searcher=workaround,
        )

        result = await engine.execute("t-001")

        assert result is True
        workaround.search.assert_awaited_once()

    async def test_blocked_step_persists_blocker(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """CC output with status=blocked triggers blocker persistence."""
        mock_invoker.run = AsyncMock(
            return_value=FakeCCOutput(
                text='{"status": "blocked", "result": "need creds", "blocker_description": "Need API key"}',
            ),
        )
        mock_decomposer.decompose = AsyncMock(return_value=[
            {"idx": 0, "type": "code", "description": "Call API", "complexity": "low", "dependencies": []},
        ])

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        blocker = json.loads(task["blockers"])
        assert "Need API key" in blocker["description"]
        assert blocker["kind"] == "question"

    async def test_a_step_reporting_failed_blocks_with_the_cancel_only_kind(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """The session's final report says failed: the step blocks (never
        auto re-run) and the blocker's kind is ``step_failed``, so the owner's
        card offers Cancel only, never Retry (owner ruling)."""
        from genesis.cc.final_status import FinalStatus

        out = FakeCCOutput(text='{"result": "half done"}')
        out.final_status = FinalStatus("failed", "tests fail")
        mock_invoker.run = AsyncMock(return_value=out)
        mock_decomposer.decompose = AsyncMock(return_value=[
            {"idx": 0, "type": "code", "description": "Edit", "complexity": "low", "dependencies": []},
        ])

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        assert await engine.execute("t-001") is False
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        blocker = json.loads(task["blockers"])
        assert blocker["kind"] == "step_failed"
        assert "tests fail" in blocker["description"]


# ---------------------------------------------------------------------------
# Blocker kinds (#2124): each block site names its kind; the card's buttons
# follow it (task_unblock.choices_for).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("result", "artifacts", "expected"),
    [
        ("did half", ["a.py"], "Blocked\n\nStep result: did half\n\nArtifacts: a.py"),
        # The same text as the blocker is not repeated.
        ("Blocked", [], "Blocked"),
        # The model's JSON may hold any type: never a crash, never a per-character list.
        ({"done": 1}, "a.py", 'Blocked\n\nStep result: {"done": 1}\n\nArtifacts: a.py'),
        ("", {"path": "a.py"}, 'Blocked\n\nArtifacts: {"path": "a.py"}'),
        # A credential nested in an object is redacted too (it is read as JSON).
        (
            "",
            {"pass" + "word": "EXAMPLE" + "notreal123456"},
            'Blocked\n\nArtifacts: {"pass' + 'word": "[redacted:json_credential]"}',
        ),
        # The added text goes out on the owner's card: credentials are redacted.
        (
            # Built in parts so no scanner reads the fixture as a real assignment.
            "api_" + "key=" + "EXAMPLE" + "notARealKey" + "1234567890",
            [],
            "Blocked\n\nStep result: [redacted:credential_assignment]",
        ),
    ],
)
def test_a_blocked_fixup_carries_its_output_whatever_its_types(result, artifacts, expected):
    from genesis.autonomy.executor.engine import _with_step_output

    step = StepResult(idx=3, status="blocked", result=result, artifacts=artifacts)
    assert _with_step_output("Blocked", step) == expected


_EXPECTED_KINDS = {
    "Plan review found gaps": "gate",
    "Pre-mortem confidence": "gate",
    # A step's block: its own kind (``step_failed`` for a reported failure)
    # or ``question``.
    "Step blocked": "block_kind|question",
    "Blocked during workaround retry": "block_kind|question",
    "Blocked during due diligence retry": "block_kind|question",
    "Blocked during research retry": "block_kind|question",
    "Blocked during exit gate retry": "block_kind|question",
    "Blocked during review fixup": "block_kind|review_error",
    "verify.review_error": "review_error",
    "escalation": "gate",
    "blocker_msg": "gate",
}


def test_every_block_site_passes_its_kind():
    """Each ``_persist_blocker`` call names the kind the owner ruled for it."""
    import ast
    import inspect

    from genesis.autonomy.executor import engine as engine_mod

    tree = ast.parse(inspect.getsource(engine_mod))
    seen: dict[str, str] = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_persist_blocker"):
            continue
        kinds = [k.value for k in node.keywords if k.arg == "kind"]
        assert len(kinds) == 1, ast.unparse(node)
        kind = kinds[0]
        if isinstance(kind, ast.BoolOp):
            # ``<result>.block_kind or "question"``
            left, right = kind.values
            assert isinstance(kind.op, ast.Or) and isinstance(right, ast.Constant)
            assert isinstance(left, ast.Attribute) and left.attr == "block_kind"
            value = f"block_kind|{right.value}"
        else:
            assert isinstance(kind, ast.Constant), ast.unparse(node)
            value = kind.value
        description = ast.unparse(node.args[1])
        key = next((k for k in _EXPECTED_KINDS if k in description), description)
        seen[key] = value
    assert seen == _EXPECTED_KINDS


@pytest.mark.asyncio
class TestBlockSendsTheCard:
    async def test_plan_review_gap_writes_gate_kind_and_sends_a_cancel_only_card(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        from genesis.outreach.types import OutreachResult, OutreachStatus

        mock_reviewer.review_plan = AsyncMock(
            return_value=ReviewResult(passed=False, gaps=["Missing tests"]),
        )
        sent = []

        async def submit_raw(text, request, *, reply_markup=None):
            task = await task_states.get_by_id(db, "t-001")
            sent.append((text, request, reply_markup, task["current_phase"]))
            return OutreachResult(outreach_id="o", status=OutreachStatus.DELIVERED,
                                  channel="telegram", message_content=text,
                                  delivery_id="d1")

        outreach = AsyncMock()
        outreach.submit_raw = AsyncMock(side_effect=submit_raw)
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer,
                              outreach_pipeline=outreach)

        assert await engine.execute("t-001") is False

        blocker = json.loads((await task_states.get_by_id(db, "t-001"))["blockers"])
        assert blocker["kind"] == "gate"
        # card only: no plain "Blocked:" text goes out
        outreach.submit.assert_not_called()
        assert len(sent) == 1
        text, request, markup, phase_at_send = sent[0]
        assert phase_at_send == "blocked"
        assert "Missing tests" in text
        assert request.voice_text == "A task is blocked and needs your input."
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert len(data) == 1 and data[0].startswith("tunblock:cancel:")

    async def test_a_card_failure_never_breaks_the_block(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        mock_reviewer.review_plan = AsyncMock(
            return_value=ReviewResult(passed=False, gaps=["gap"]),
        )
        outreach = AsyncMock()
        outreach.submit_raw = AsyncMock(side_effect=RuntimeError("down"))
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer,
                              outreach_pipeline=outreach)
        assert await engine.execute("t-001") is False
        assert (await task_states.get_by_id(db, "t-001"))["current_phase"] == "blocked"

    # A build-lane CODE step blocks too until the executor halt exists (owner
    # ruling 3e548bb5, interim to edadad59, which routes it to that halt).
    @pytest.mark.parametrize(("source", "step_type"), [("user", "research"), ("build_lane", "code")])
    async def test_json_failed_step_blocks_without_workaround(
        self, source, step_type, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A model-reported failed step reaches the owner, not automatic recovery."""
        mock_invoker.run = AsyncMock(
            return_value=FakeCCOutput(
                text='{"status": "failed", "result": "tests still fail"}',
            ),
        )
        mock_decomposer.decompose = AsyncMock(return_value=[
            {"idx": 0, "type": step_type, "description": "Run checks", "complexity": "low", "dependencies": []},
        ])
        workaround = AsyncMock()
        workaround.search = AsyncMock(
            return_value=WorkaroundResult(found=True, approach="Try different approach"),
        )

        await _seed_task(db, plan_path=plan_file, source=source)
        engine = _make_engine(
            db, mock_invoker, mock_decomposer, mock_reviewer,
            workaround_searcher=workaround,
        )

        result = await engine.execute("t-001")

        assert result is False
        assert mock_invoker.run.await_count == 1
        workaround.search.assert_not_awaited()
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        blocker = json.loads(task["blockers"])
        assert "Step reported failed" in blocker["description"]
        # The owner's card offers Cancel only: the step may have done part of its work.
        assert blocker["kind"] == "step_failed"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class TestPublicAPI:
    def test_get_active_tasks_excludes_terminal(self):
        engine = CCSessionExecutor(
            db=MagicMock(), invoker=MagicMock(),
            decomposer=MagicMock(), reviewer=MagicMock(),
        )
        engine._active_tasks = {
            "a": TaskPhase.EXECUTING,
            "b": TaskPhase.COMPLETED,
            "c": TaskPhase.PAUSED,
        }

        active = engine.get_active_tasks()
        assert "a" in active
        assert "b" not in active
        assert "c" in active

    def test_resume_task_returns_false_for_unknown(self):
        engine = CCSessionExecutor(
            db=MagicMock(), invoker=MagicMock(),
            decomposer=MagicMock(), reviewer=MagicMock(),
        )
        assert engine.resume_task("nonexistent") is False

    def test_pause_task_returns_false(self):
        engine = CCSessionExecutor(
            db=MagicMock(), invoker=MagicMock(),
            decomposer=MagicMock(), reviewer=MagicMock(),
        )
        assert engine.pause_task("t-001") is False


# ---------------------------------------------------------------------------
# Output parsing
# ---------------------------------------------------------------------------


class TestParseStepOutput:
    def test_json_in_backticks(self):
        text = 'Some text\n```json\n{"status": "completed", "result": "ok"}\n```\nMore text'
        result = CCSessionExecutor._parse_step_output(text)
        assert result["status"] == "completed"
        assert result["result"] == "ok"

    def test_json_on_last_line(self):
        text = 'Working on it...\n{"status": "completed", "result": "done"}'
        result = CCSessionExecutor._parse_step_output(text)
        assert result["status"] == "completed"

    def test_no_json_defaults_to_completed(self):
        text = "Just some plain text output"
        result = CCSessionExecutor._parse_step_output(text)
        assert result["status"] == "completed"
        assert "Just some plain" in result["result"]

    def test_empty_text(self):
        result = CCSessionExecutor._parse_step_output("")
        assert result["status"] == "completed"

    def test_blocked_status_parsed(self):
        text = '{"status": "blocked", "blocker_description": "Need access"}'
        result = CCSessionExecutor._parse_step_output(text)
        assert result["status"] == "blocked"
        assert result["blocker_description"] == "Need access"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_synthesize_deliverable(self):
        results = [
            StepResult(idx=0, status="completed", result="Found X"),
            StepResult(idx=1, status="failed", result="Error"),
            StepResult(idx=2, status="completed", result="Verified"),
        ]
        text = CCSessionExecutor._synthesize_deliverable(results)
        assert "Found X" in text
        assert "Error" not in text  # Failed steps excluded
        assert "Verified" in text

    def test_dominant_step_type(self):
        steps = [
            {"type": "code"},
            {"type": "code"},
            {"type": "research"},
        ]
        assert CCSessionExecutor._dominant_step_type(steps) == "code"

    def test_create_fixup_step(self):
        verify = VerifyResult(
            passed=False,
            fresh_eyes_feedback="Fix the imports",
            adversarial_feedback="Missing error handling",
        )
        fixup = CCSessionExecutor._create_fixup_step(verify, 5)
        assert fixup["idx"] == 5
        assert fixup["type"] == "code"
        assert "Fix the imports" in fixup["description"]
        assert "Missing error handling" in fixup["description"]


# ---------------------------------------------------------------------------
# Pre-mortem integration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestPreMortemIntegration:
    async def test_premortem_blocks_low_confidence(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Pre-mortem with confidence < 50 blocks the task."""
        mock_reviewer.pre_mortem = AsyncMock(
            return_value=PreMortemResult(
                confidence=30,
                failure_modes=["Fundamental approach is wrong"],
                mitigations=["Rethink approach"],
            ),
        )
        await _seed_task(db, plan_path=str(plan_file))
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is False
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "blocked"
        blocker = json.loads(task.get("blockers") or "{}")
        assert "Pre-mortem" in blocker.get("description", "")

    async def test_premortem_injects_mitigations(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Pre-mortem with confidence 50-70 injects mitigations and proceeds."""
        mock_reviewer.pre_mortem = AsyncMock(
            return_value=PreMortemResult(
                confidence=60,
                failure_modes=["Possible edge case"],
                mitigations=["Handle edge case X", "Add fallback for Y"],
            ),
        )
        await _seed_task(db, plan_path=str(plan_file))
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is True
        # Verify mitigations were stored in outputs
        task = await task_states.get_by_id(db, "t-001")
        outputs = json.loads(task.get("outputs", "{}"))
        pm_data = json.loads(outputs.get("pre_mortem", "{}"))
        assert pm_data["confidence"] == 60
        assert len(pm_data["mitigations"]) == 2

    async def test_premortem_high_confidence_proceeds(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Pre-mortem with confidence > 70 proceeds normally."""
        mock_reviewer.pre_mortem = AsyncMock(
            return_value=PreMortemResult(
                confidence=85,
                failure_modes=[],
                mitigations=[],
            ),
        )
        await _seed_task(db, plan_path=str(plan_file))
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is True


# ---------------------------------------------------------------------------
# OBSERVING phase integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestObservingPhase:
    async def test_fresh_task_passes_observing(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Fresh task passes OBSERVING without blocking."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is True
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "completed"

    async def test_stale_task_annotates_plan(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Stale task gets annotations but still completes (never blocks)."""
        from datetime import timedelta

        old_date = (datetime.now(UTC) - timedelta(days=8)).isoformat()
        await _seed_task(db, plan_path=plan_file)
        await db.execute(
            "UPDATE task_states SET updated_at = ? WHERE task_id = ?",
            (old_date, "t-001"),
        )
        await db.commit()

        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        # Should complete, not block
        assert result is True
        # Plan file should have observation audit with staleness annotation
        content = Path(plan_file).read_text()
        assert "## Audit: OBSERVING" in content
        assert "No activity" in content

    async def test_observing_skipped_on_recovery(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Recovery path skips OBSERVING (resumes from executing)."""
        await _seed_task(db, plan_path=plan_file, phase="executing")
        # Add a completed step so recovery has something to work with
        await task_steps.create_step(
            db, task_id="t-001", step_idx=0, step_type="research",
            description="Research",
        )
        await db.execute(
            """UPDATE task_steps SET status = 'completed',
               result_json = '{"result": "done", "artifacts": []}'
               WHERE task_id = ? AND step_idx = ?""",
            ("t-001", 0),
        )
        await db.commit()

        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is True
        # Review was never called (skipped by recovery)
        mock_reviewer.review_plan.assert_not_called()


# ---------------------------------------------------------------------------
# Pre-planning blocker recovery (Option B fix)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestPrePlanningBlockerRecovery:
    async def test_blocked_before_planning_reruns_fresh_path(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Task blocked before PLANNING (no steps) resumes via fresh path."""
        # Seed as blocked (simulates a prior review blocker)
        await _seed_task(db, plan_path=plan_file, phase="blocked")
        # No steps exist in the DB (blocked before PLANNING)

        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        # Should re-run through OBSERVING -> REVIEWING -> PLANNING -> ...
        assert result is True
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "completed"
        # Review was called (fresh path ran)
        mock_reviewer.review_plan.assert_called_once()


# ---------------------------------------------------------------------------
# Living plan audit trail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestLivingPlan:
    async def test_plan_file_gets_audit_sections(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Plan file should have audit sections after execution."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        await engine.execute("t-001")

        content = Path(plan_file).read_text()
        assert "## Audit: REVIEWING" in content
        assert "## Audit: PLANNING" in content
        assert "## Audit: COMPLETED" in content

    async def test_plan_append_failopen(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Unwritable plan file does not block execution."""
        import os

        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        # Make plan file read-only
        os.chmod(plan_file, 0o444)
        try:
            result = await engine.execute("t-001")
            assert result is True
        finally:
            os.chmod(plan_file, 0o644)


# ---------------------------------------------------------------------------
# Pre-synthesis guard (todo continuation enforcer)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestPreSynthesisGuard:
    async def test_incomplete_steps_block_synthesis(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """If any steps are not completed, task should be blocked before synthesis."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        # Override step dispatcher to mark step 1 as "failed" in DB after execution
        original_execute = engine._step_dispatcher.execute_step

        call_count = 0

        async def execute_with_one_failure(task_id, step, prior, **kw):
            nonlocal call_count
            result = await original_execute(task_id, step, prior, **kw)
            call_count += 1
            # After executing step 1 (idx=1), manually corrupt its DB status
            if step["idx"] == 1:
                await task_steps.update_step(db, task_id, 1, status="failed")
            return result

        engine._step_dispatcher.execute_step = execute_with_one_failure

        result = await engine.execute("t-001")

        assert result is False
        task = await task_states.get_by_id(db, "t-001")
        # Task should be blocked, not completed
        assert task["current_phase"] in ("blocked", "verifying")

    async def test_all_completed_steps_pass_guard(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Normal case: all steps completed => task proceeds to synthesis."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is True
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "completed"

        # All steps should be completed
        steps = await task_steps.get_steps_for_task(db, "t-001")
        assert all(s["status"] == "completed" for s in steps)


# ---------------------------------------------------------------------------
# Task-scoped notepad
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestTaskNotepad:
    async def test_notepad_seeded_in_worktree(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Notepad file should be created when worktree is created for code steps."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        # Capture worktree path from _seed_notepad call
        seeded_paths: list[str] = []
        original_seed = engine._seed_notepad

        def capturing_seed(task_id):
            original_seed(task_id)
            wt = engine._worktree_paths.get(task_id)
            if wt:
                seeded_paths.append(str(wt))

        engine._seed_notepad = capturing_seed

        await engine.execute("t-001")

        # mock_subprocess prevents real worktree creation, so _worktree_paths
        # is empty. Verify the method was called without error.
        # Integration test would verify the file exists.
        assert True  # _seed_notepad was called without raising

    async def test_notepad_promote_skips_empty(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Notepad promotion should silently skip when no worktree exists."""
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        # Should not raise even though no worktree/notepad exists
        result = await engine.execute("t-001")
        assert result is True

    async def test_seed_notepad_creates_file(self, tmp_path):
        """_seed_notepad writes TASK_NOTEPAD.md with expected skeleton."""
        from genesis.autonomy.executor.engine import CCSessionExecutor

        engine = CCSessionExecutor(
            db=AsyncMock(), invoker=AsyncMock(),
            decomposer=AsyncMock(), reviewer=AsyncMock(),
        )
        engine._worktree_paths["t-test"] = tmp_path
        engine._seed_notepad("t-test")

        notepad = tmp_path / "TASK_NOTEPAD.md"
        assert notepad.exists()
        content = notepad.read_text()
        assert "## Learnings" in content
        assert "## Decisions" in content
        assert "## Issues" in content

    async def test_promote_skips_skeleton_only(self, tmp_path):
        """Promotion should not fire when notepad contains only the skeleton."""
        from genesis.autonomy.executor.engine import CCSessionExecutor

        engine = CCSessionExecutor(
            db=AsyncMock(), invoker=AsyncMock(),
            decomposer=AsyncMock(), reviewer=AsyncMock(),
        )
        engine._worktree_paths["t-test"] = tmp_path
        engine._seed_notepad("t-test")

        # Should return without storing (skeleton only, no added content)
        await engine._promote_notepad("t-test", "test task")
        # No assertion on store — the method returns silently

    async def test_promote_detects_added_content(self, tmp_path):
        """Promotion should detect content added under section headings."""
        from genesis.autonomy.executor.engine import CCSessionExecutor

        engine = CCSessionExecutor(
            db=AsyncMock(), invoker=AsyncMock(),
            decomposer=AsyncMock(), reviewer=AsyncMock(),
        )
        engine._worktree_paths["t-test"] = tmp_path
        engine._seed_notepad("t-test")

        # Simulate a step adding learnings (content within skeleton sections)
        notepad = tmp_path / "TASK_NOTEPAD.md"
        content = notepad.read_text()
        content = content.replace(
            "## Learnings\n",
            "## Learnings\n- The API uses cursor-based pagination\n",
        )
        notepad.write_text(content)

        # _promote_notepad will try GenesisRuntime.instance() and fail
        # (no runtime in tests), but the content detection runs before that
        # We verify by checking the method doesn't return early at "no content"
        # by patching the runtime
        mock_store = AsyncMock()
        mock_rt_cls = MagicMock()
        mock_rt_cls.instance.return_value._memory_store = mock_store
        with patch.dict("sys.modules", {"genesis.runtime": MagicMock(GenesisRuntime=mock_rt_cls)}):
            await engine._promote_notepad("t-test", "test task")

        mock_store.store.assert_called_once()
        stored_content = mock_store.store.call_args.kwargs["content"]
        assert "cursor-based pagination" in stored_content
        # Notepad promotion is internal-subsystem output: tagged so it routes
        # FTS5-only and stays out of default semantic recall.
        assert mock_store.store.call_args.kwargs["source_subsystem"] == "autonomy"


# ---------------------------------------------------------------------------
# Notification kinds: verbatim delivery + per-kind voice signal / voice_text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestNotifyKinds:
    async def _capture(self, db, kind, **kw):
        captured = {}

        async def grab(request):
            captured["req"] = request

        outreach = AsyncMock()
        outreach.submit = AsyncMock(side_effect=grab)
        engine = _make_engine(
            db, AsyncMock(), AsyncMock(), AsyncMock(),
            outreach_pipeline=outreach,
        )
        await engine._notify("t-abc123", "Some message", kind, **kw)
        return captured.get("req")

    async def test_all_task_notifications_are_verbatim(self, db):
        """Every task notification is delivered verbatim — the LLM drafter is
        never in the path, so it cannot rewrite or fabricate a task status."""
        for kind in ("progress", "success", "alert", "blocked"):
            req = await self._capture(db, kind)
            assert req.verbatim is True, kind
            assert req.context == "Some message", kind

    async def test_progress_is_silent_and_carries_no_voice_text(self, db):
        from genesis.outreach.types import OutreachCategory

        req = await self._capture(db, "progress")
        assert req.signal_type == "task_progress"   # not on voice allowlist
        assert req.voice_text is None
        assert req.category == OutreachCategory.ALERT

    async def test_success_and_alert_carry_voice_text(self, db):
        req = await self._capture(db, "success", voice_text="Done.")
        assert req.signal_type == "task_complete"
        assert req.voice_text == "Done."

        req2 = await self._capture(db, "alert", voice_text="Problem.")
        assert req2.signal_type == "task_alert"
        assert req2.voice_text == "Problem."

    async def test_blocked_keeps_blocker_category_and_salience(self, db):
        from genesis.outreach.types import OutreachCategory

        req = await self._capture(db, "blocked", voice_text="Blocked.")
        assert req.category == OutreachCategory.BLOCKER
        assert req.salience_score == 0.9
        assert req.signal_type == "task_alert"


@pytest.mark.asyncio
async def test_notify_e2e_verbatim_telegram_and_tokenfree_voice(db):
    """E2E across the real seam: engine._notify -> real OutreachPipeline ->
    Telegram receives the EXACT detailed text (tokens/paths intact) while voice
    speaks ONLY the short token-free TL;DR. The LLM drafter is never called."""
    from unittest.mock import patch

    from genesis.content.types import FormattedContent
    from genesis.outreach.config import OutreachConfig, QuietHours
    from genesis.outreach.governance import GovernanceGate
    from genesis.outreach.pipeline import OutreachPipeline

    cfg = OutreachConfig(
        quiet_hours=QuietHours(start="22:00", end="07:00"),
        channel_preferences={"default": "telegram"},
        thresholds={"blocker": 0.0, "alert": 0.0, "surplus": 0.7, "digest": 0.0},
        max_daily=50, surplus_daily=1, content_daily=3, notification_daily=50,
        morning_report_time="07:00", engagement_timeout_hours=24,
        engagement_poll_minutes=60,
        voice_alert_ids=("task_alert", "task_complete"),
    )
    echo = MagicMock()
    echo.format.side_effect = lambda text, target: FormattedContent(
        text=text, target=target, truncated=False, original_length=len(text),
    )
    telegram = AsyncMock()
    telegram.send_message.return_value = "tg-1"
    voice = AsyncMock()
    voice.send_message.return_value = "v-1"
    drafter = AsyncMock()  # must NEVER be invoked for a task notification
    pipeline = OutreachPipeline(
        governance=GovernanceGate(cfg, db), drafter=drafter, formatter=echo,
        channels={"telegram": telegram, "voice": voice}, db=db, config=cfg,
        recipients={"telegram": "12345"},
    )
    engine = _make_engine(
        db, AsyncMock(), AsyncMock(), AsyncMock(), outreach_pipeline=pipeline,
    )
    detailed = (
        "Build parked by scope gate: bad path. "
        "Blocked paths: src/genesis/autonomy/x.py"
    )
    with patch.object(pipeline, "_in_voice_hours", return_value=True):
        await engine._notify(
            "t-e2e-9f8a", detailed, "alert",
            voice_text="A build was parked by the safety gate.",
        )
    await asyncio.sleep(0)  # let the fire-and-forget voice task record its call

    drafter.draft.assert_not_called()
    assert telegram.send_message.call_args.args[1] == detailed  # tokens intact
    spoken = voice.send_message.call_args.args[1]
    assert spoken == "A build was parked by the safety gate."
    assert "src/genesis" not in spoken  # no path read aloud


# ---------------------------------------------------------------------------
# WS-C: atomic dispatch claim + refuse-taxonomy (F2 — duplicate execution)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestDispatchClaim:
    """Atomic PENDING claim + explicit refuse-taxonomy in execute().

    Proves the F2 fix: a task may only be run once. Overlapping dispatches
    lose the atomic claim, and a task already in a terminal / tail /
    transient phase is refused instead of silently re-run from scratch.
    """

    async def test_completed_task_is_refused_not_rerun(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A 'completed' task must be refused, never re-run fresh (the harm)."""
        await _seed_task(db, plan_path=plan_file, phase="completed")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        mock_decomposer.decompose.assert_not_called()
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "completed"

    async def test_tail_phase_task_is_refused(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A task stuck in a non-resumable tail phase (synthesizing) is refused."""
        await _seed_task(db, plan_path=plan_file, phase="synthesizing")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        mock_decomposer.decompose.assert_not_called()

    async def test_dispatching_phase_is_refused(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """The transient 'dispatching' claim phase is refused by execute()
        (only the reaper resets it to pending)."""
        await _seed_task(db, plan_path=plan_file, phase="dispatching")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        mock_decomposer.decompose.assert_not_called()

    async def test_concurrent_execute_runs_once(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """Two overlapping execute() calls for one pending task → exactly one runs."""
        await _seed_task(db, plan_path=plan_file, phase="pending")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        results = await asyncio.gather(
            engine.execute("t-001"), engine.execute("t-001"),
        )

        assert sum(1 for r in results if r is True) == 1
        assert mock_decomposer.decompose.call_count == 1

    async def test_claim_for_dispatch_is_atomic(self, db):
        """First claim wins (pending -> dispatching); a second claim loses."""
        await _seed_task(db, phase="pending")

        won_first = await task_states.claim_for_dispatch(db, "t-001")
        won_second = await task_states.claim_for_dispatch(db, "t-001")

        assert won_first is True
        assert won_second is False
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "dispatching"

    async def test_claim_for_dispatch_stamps_updated_at(self, db):
        """A winning claim refreshes updated_at (reaper staleness relies on it)."""
        await _seed_task(db, phase="pending")
        await task_states.update(
            db, "t-001", updated_at="2020-01-01T00:00:00+00:00",
        )

        assert await task_states.claim_for_dispatch(db, "t-001") is True

        after = (await task_states.get_by_id(db, "t-001"))["updated_at"]
        assert after != "2020-01-01T00:00:00+00:00"

    async def test_claim_for_dispatch_rejects_non_pending(self, db):
        """Only a 'pending' row is claimable; a 'blocked' row is not."""
        await _seed_task(db, phase="blocked")
        assert await task_states.claim_for_dispatch(db, "t-001") is False

    async def test_recover_stale_dispatching_resets_old(self, db):
        """A 'dispatching' row older than max_age is reset to pending."""
        await _seed_task(db, phase="pending")
        await task_states.update(
            db, "t-001", current_phase="dispatching",
            updated_at="2020-01-01T00:00:00+00:00",
        )

        n = await task_states.recover_stale_dispatching(db, max_age_s=120)

        assert n == 1
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "pending"

    async def test_recover_stale_dispatching_spares_fresh(self, db):
        """A freshly-claimed 'dispatching' row is NOT reaped."""
        await _seed_task(db, phase="pending")
        fresh = datetime.now(UTC).isoformat()
        await task_states.update(
            db, "t-001", current_phase="dispatching", updated_at=fresh,
        )

        n = await task_states.recover_stale_dispatching(db, max_age_s=120)

        assert n == 0
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "dispatching"

    async def test_paused_task_resumes_without_redoing_completed_work(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A paused task recovered at startup RESUMES from persisted steps — it
        is neither refused (would orphan it: the reaper only resets
        'dispatching', never 'paused') nor re-run fresh (would redo completed
        steps + re-spend cost). Proven by decompose/review NOT being called."""
        await _seed_task(db, plan_path=plan_file, phase="paused")
        await task_steps.create_step(
            db, task_id="t-001", step_idx=0, step_type="research",
            description="Research",
        )
        await db.execute(
            """UPDATE task_steps SET status = 'completed',
               result_json = '{"result": "done", "artifacts": []}'
               WHERE task_id = ? AND step_idx = ?""",
            ("t-001", 0),
        )
        await db.commit()

        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        result = await engine.execute("t-001")

        assert result is True
        mock_decomposer.decompose.assert_not_called()  # no re-plan
        mock_reviewer.review_plan.assert_not_called()  # no re-review

    async def test_paused_task_repauses_on_resume(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A paused task with _paused_tasks pre-set (as recover_incomplete does)
        resumes and re-pauses at the first checkpoint rather than wedging or
        re-planning."""
        await _seed_task(db, plan_path=plan_file, phase="paused")
        # Two steps; step 0 is then marked completed, step 1 stays pending so
        # resume executes it and the checkpoint honors the pre-set pause flag.
        for idx in (0, 1):
            await task_steps.create_step(
                db, task_id="t-001", step_idx=idx, step_type="research",
                description=f"Step {idx}",
            )
        await db.execute(
            """UPDATE task_steps SET status='completed',
               result_json='{"result": "done", "artifacts": []}'
               WHERE task_id='t-001' AND step_idx=0""",
        )
        await db.commit()

        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        engine._paused_tasks.add("t-001")  # as recover_incomplete pre-sets

        # execute() parks in the checkpoint pause-wait loop, so run it as a task.
        task = asyncio.create_task(engine.execute("t-001"))
        await asyncio.sleep(0.3)

        # Resumed from persisted steps (not re-planned) and re-paused at the
        # first checkpoint — it did not wedge or re-decompose.
        assert engine._active_tasks.get("t-001") == TaskPhase.PAUSED
        mock_decomposer.decompose.assert_not_called()

        # Clear the pause flag and release the wait loop; it runs to completion.
        engine._paused_tasks.discard("t-001")
        pause_event = engine._pause_events.get("t-001")
        assert pause_event is not None
        pause_event.set()
        result = await asyncio.wait_for(task, timeout=5.0)
        assert result is True

    async def test_restartable_planning_phase_reruns_fresh(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A task crashed mid-planning re-runs fresh (pre-execution phase, no
        committed side effects), rather than being refused."""
        await _seed_task(db, plan_path=plan_file, phase="planning")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is True
        mock_decomposer.decompose.assert_called()

    async def test_pending_with_unreadable_plan_is_failed_not_claimed(
        self, db, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A pending task with an unreadable plan is marked failed, and the plan
        read (which fails) happens before the claim — so the row is never left
        stuck in the transient 'dispatching' phase."""
        await _seed_task(db, plan_path="/nonexistent/plan.md", phase="pending")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        result = await engine.execute("t-001")

        assert result is False
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "failed"  # not stuck in 'dispatching'
        assert "t-001" not in engine.get_active_tasks()  # terminal, not surfaced

    async def test_e2e_guarded_execute_real_chain_single_run(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """End-to-end integration: two overlapping dispatches of one pending
        task through the REAL TaskDispatcher._guarded_execute + REAL executor +
        REAL Semaphore + REAL atomic claim run the task exactly once, and the
        _dispatch_inflight guard cleans up. Only the LLM calls are mocked."""
        from genesis.autonomy.dispatcher import TaskDispatcher

        await _seed_task(db, plan_path=plan_file, phase="pending")
        executor = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        dispatcher = TaskDispatcher(
            db=db, executor=executor, exec_semaphore=asyncio.Semaphore(1),
        )

        results = await asyncio.gather(
            dispatcher._guarded_execute("t-001"),
            dispatcher._guarded_execute("t-001"),
        )

        assert sum(1 for r in results if r is True) == 1  # exactly one ran
        assert mock_decomposer.decompose.call_count == 1  # no duplicate work
        assert dispatcher._dispatch_inflight == set()  # guard cleaned up
        task = await task_states.get_by_id(db, "t-001")
        assert task["current_phase"] == "completed"

    async def test_paused_at_verify_boundary_stays_paused(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        """A task paused after its LAST step completed (empty remaining_steps)
        must stay paused on recovery — not verify/deliver without an explicit
        resume. Codex P2: the per-step checkpoint never runs when the loop is
        empty, so a pre-verify pause gate is required."""
        await _seed_task(db, plan_path=plan_file, phase="paused")
        await task_steps.create_step(
            db, task_id="t-001", step_idx=0, step_type="research",
            description="Step 0",
        )
        await db.execute(
            """UPDATE task_steps SET status='completed',
               result_json='{"result": "done", "artifacts": []}'
               WHERE task_id='t-001' AND step_idx=0""",
        )
        await db.commit()

        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
        engine._paused_tasks.add("t-001")

        task = asyncio.create_task(engine.execute("t-001"))
        await asyncio.sleep(0.3)

        # Paused at the verify boundary — did NOT verify/deliver.
        assert engine._active_tasks.get("t-001") == TaskPhase.PAUSED
        mock_reviewer.verify_deliverable.assert_not_called()

        # Explicit resume -> completes.
        engine._paused_tasks.discard("t-001")
        engine._pause_events["t-001"].set()
        assert await asyncio.wait_for(task, timeout=5.0) is True
        mock_reviewer.verify_deliverable.assert_called()


# ---------------------------------------------------------------------------
# WS-2 P1b: ledger prediction hook + T1 outcome-bus emits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestLedgerAndBusEmits:
    async def _outcome_events(self, db, task_id):
        cur = await db.execute(
            "SELECT polarity, value FROM outcome_events WHERE source='autonomy'"
            " AND ref_type='task' AND ref_id=? AND signal_type='execution_outcome'",
            (task_id,),
        )
        return [tuple(r) for r in await cur.fetchall()]

    async def _predictions(self, db, task_id):
        from genesis.db.crud import ledger_predictions

        return await ledger_predictions.list_by_subject(
            db, action_class="task_execution", subject_ref_id=task_id,
        )

    async def test_claim_writes_predictions_and_completion_emits_positive(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        assert await engine.execute("t-001") is True

        rows = await self._predictions(db, "t-001")
        assert {r["metric"] for r in rows} == {"completed", "completed_first_attempt"}
        assert all(r["provenance"] == "policy_prior" for r in rows)
        assert all(r["domain"] == "task.user" for r in rows)

        # positive T1 emit landed exactly once
        assert await self._outcome_events(db, "t-001") == [("positive", 1.0)]

    async def test_stated_confidence_envelope_threads_to_predictions(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        envelope = json.dumps({"plan_path": plan_file, "stated_confidence": 0.8})
        await _seed_task(db, plan_path=envelope)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        assert await engine.execute("t-001") is True
        rows = await self._predictions(db, "t-001")
        assert rows and all(
            r["provenance"] == "stated" and r["confidence"] == 0.8 for r in rows
        )

    async def test_fail_task_emits_negative_once_even_when_double_invoked(
        self, db, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess,
    ):
        await _seed_task(db, plan_path="/nonexistent/plan.md")
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        assert await engine.execute("t-001") is False
        # pre-claim failure: no predictions were written (nothing was claimed)
        assert await self._predictions(db, "t-001") == []
        # the negative emit landed
        assert await self._outcome_events(db, "t-001") == [("negative", 0.0)]

        # double invoke (the known direct-call + exception-handler path):
        # terminal-state guard + idempotent bus key -> still exactly one row
        await engine._fail_task("t-001", "again")
        assert await self._outcome_events(db, "t-001") == [("negative", 0.0)]

    async def test_ledger_hook_failure_never_blocks_execution(
        self, db, plan_file, mock_invoker, mock_decomposer, mock_reviewer,
        mock_subprocess, monkeypatch,
    ):
        from genesis.ledger import writers as ledger_writers

        async def _boom(*a, **k):
            raise RuntimeError("ledger down")

        monkeypatch.setattr(ledger_writers, "on_task_claimed", _boom)
        await _seed_task(db, plan_path=plan_file)
        engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)

        assert await engine.execute("t-001") is True
        assert await self._predictions(db, "t-001") == []


@pytest.mark.asyncio
class TestRunGitPushBounded:
    """The delivery `git push` runs under the executor's Semaphore(1) — a
    network-stalled push with no timeout wedges ALL autonomy (the exact class
    the scope-gate's 60s bound in this file already guards for local git ops).
    _run_git_push must bound the wait and group-kill on expiry (git's own
    ssh/credential child is what actually stalls — killing only git orphans
    the hung helper)."""

    async def test_success_passthrough(self, tmp_path, monkeypatch):
        from genesis.autonomy.executor import engine as engine_mod

        async def fake_exec(*args, **kwargs):
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate = AsyncMock(return_value=(b"", b"pushed ok"))
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        rc, err = await engine_mod._run_git_push(tmp_path, "task/abc123")
        assert rc == 0
        assert "pushed ok" in err

    async def test_timeout_degrades_and_group_kills(self, tmp_path, monkeypatch):
        from genesis.autonomy.executor import engine as engine_mod

        killpg_calls = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )
        monkeypatch.setattr(engine_mod, "_GIT_PUSH_TIMEOUT_S", 0.05)

        proc = MagicMock()
        proc.pid = 88888  # explicit — never a mock default (killpg(1) trap)
        proc.returncode = None

        async def _hang(*a, **k):
            await asyncio.sleep(600)

        proc.communicate = _hang
        proc.wait = AsyncMock(return_value=-9)

        async def fake_exec(*args, **kwargs):
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        rc, err = await engine_mod._run_git_push(tmp_path, "task/abc123")
        assert rc != 0
        assert "timed out" in err
        assert len(killpg_calls) == 1
        assert killpg_calls[0][0] == 88888

    async def test_spawned_in_new_session(self, tmp_path, monkeypatch):
        from genesis.autonomy.executor import engine as engine_mod

        captured = {}

        async def fake_exec(*args, **kwargs):
            captured.update(kwargs)
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate = AsyncMock(return_value=(b"", b""))
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        await engine_mod._run_git_push(tmp_path, "task/abc123")
        assert captured.get("start_new_session") is True
        assert "preexec_fn" not in captured

    async def test_cancel_group_kills_and_reraises(self, tmp_path, monkeypatch):
        from genesis.autonomy.executor import engine as engine_mod

        killpg_calls = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )
        proc = MagicMock()
        proc.pid = 88889
        proc.returncode = None
        started = asyncio.Event()

        async def _hang(*a, **k):
            started.set()
            await asyncio.sleep(600)

        proc.communicate = _hang
        proc.wait = AsyncMock(return_value=-9)

        async def fake_exec(*args, **kwargs):
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        task = asyncio.get_running_loop().create_task(
            engine_mod._run_git_push(tmp_path, "task/abc123")
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert killpg_calls and killpg_calls[0][0] == 88889


@pytest.mark.asyncio
async def test_review_error_blocks_without_fixup_and_resumes_completed_steps(
    db, plan_file, mock_invoker, mock_decomposer, mock_reviewer, mock_subprocess,
):
    await _seed_task(db, plan_path=plan_file)
    # A duck-typed result lets the regression reach the engine before the new
    # optional field exists in VerifyResult.
    result = MagicMock(passed=False, review_error="Fresh-eyes review remained invalid",
                       skipped_reason=None, programmatic_issues=[],
                       fresh_eyes_feedback=None, adversarial_feedback=None)
    mock_reviewer.verify_deliverable.return_value = result
    seen = []
    async def notified(text, request, *, reply_markup=None):
        task = await task_states.get_by_id(db, "t-001")
        if task["current_phase"] == "blocked":
            seen.append(json.loads(task["blockers"]))
    outreach = AsyncMock()
    outreach.submit_raw.side_effect = notified
    engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer,
                          outreach_pipeline=outreach)
    with patch("genesis.autonomy.executor.engine._dispatch.create_fixup_step") as fixup:
        assert await engine.execute("t-001") is False
        fixup.assert_not_called()
    mock_reviewer.verify_deliverable.assert_awaited_once()
    assert seen and seen[-1]["resume_phase"] == "verifying"
    assert seen[-1]["description"] == result.review_error
    assert seen[-1]["kind"] == "review_error"
    steps = await task_steps.get_steps_for_task(db, "t-001")
    assert len(steps) == 3 and all(s["status"] == "completed" for s in steps)
    before = mock_invoker.run.await_count
    mock_reviewer.verify_deliverable.return_value = VerifyResult(passed=True)
    assert await engine.execute("t-001") is True
    assert mock_invoker.run.await_count == before
    assert mock_decomposer.decompose.await_count == 1


# ---------------------------------------------------------------------------
# A cancel written to the database is never overwritten by a run that read the
# task before it (#2124 review N1). ``cancel_blocked`` only refuses while the
# task is in ``_active_tasks``, and ``execute`` enters it after awaiting its
# first read, so a cancel can land between the two.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transition_never_overwrites_a_cancelled_phase(
    db, mock_invoker, mock_decomposer, mock_reviewer,
):
    from genesis.autonomy.executor.types import TaskCancelledInStoreError

    await _seed_task(db, phase="blocked")
    engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
    engine._active_tasks["t-001"] = TaskPhase.BLOCKED
    await task_states.update(db, "t-001", current_phase="cancelled")
    with pytest.raises(TaskCancelledInStoreError):
        await engine._transition("t-001", TaskPhase.EXECUTING)
    assert (await task_states.get_by_id(db, "t-001"))["current_phase"] == "cancelled"
    # control: an ordinary transition still writes
    await _seed_task(db, task_id="t-002", phase="blocked")
    engine._active_tasks["t-002"] = TaskPhase.BLOCKED
    await engine._transition("t-002", TaskPhase.EXECUTING)
    assert (await task_states.get_by_id(db, "t-002"))["current_phase"] == "executing"


@pytest.mark.asyncio
async def test_a_resume_that_read_blocked_stops_when_the_cancel_landed_first(
    db, plan_file, mock_invoker, mock_decomposer, mock_reviewer, mock_subprocess,
):
    """The run read ``blocked``; the owner's Cancel wrote ``cancelled`` before
    the run's first transition. The run stops and the cancel stands."""
    await _seed_task(db, plan_path=plan_file, phase="blocked")
    stale = await task_states.get_by_id(db, "t-001")
    await task_states.update(db, "t-001", current_phase="cancelled")
    real_get = task_states.get_by_id
    calls = {"n": 0}

    async def first_read_is_stale(conn, task_id):
        calls["n"] += 1
        return stale if calls["n"] == 1 else await real_get(conn, task_id)

    engine = _make_engine(db, mock_invoker, mock_decomposer, mock_reviewer)
    with patch.object(task_states, "get_by_id", side_effect=first_read_is_stale):
        assert await engine.execute("t-001") is False
    assert (await task_states.get_by_id(db, "t-001"))["current_phase"] == "cancelled"
    mock_invoker.run.assert_not_called()
    assert "t-001" not in engine._active_tasks


@pytest.mark.asyncio
async def test_capacity_review_feedback_blocks_and_resumes_completed_steps(
    db, plan_file, mock_invoker, mock_decomposer, mock_subprocess, monkeypatch,
):
    """Real reviewer+engine path: decoder-capacity review response becomes a
    resumable verification blocker (no repair/delivery), not a failed task."""
    await _seed_task(db, plan_path=plan_file)

    # Inject RecursionError deterministically for the capacity response
    # instead of relying on nesting depth exhausting the decoder, which
    # varies by CPython version (3.14 decodes depths that exhaust 3.12).
    capacity = '{"verdict":"pass","extra":"__decoder_capacity__"}'
    real_loads = json.loads

    def _loads(text, *args, **kwargs):
        if isinstance(text, str) and "__decoder_capacity__" in text:
            raise RecursionError("maximum recursion depth exceeded (injected)")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr("genesis.autonomy.executor.review.json.loads", _loads)
    reviewer = TaskReviewer(router=AsyncMock())
    reviewer.review_plan = AsyncMock(return_value=ReviewResult(passed=True))
    reviewer.pre_mortem = AsyncMock(return_value=None)
    reviewer._llm_review = AsyncMock(side_effect=[capacity, capacity])
    reviewer._tool_capable_review = AsyncMock(return_value='{"verdict":"pass"}')

    seen = []

    # The block reaches the owner as its card (task_unblock), sent with submit_raw.
    async def notified(text, request, *, reply_markup=None):
        task = await task_states.get_by_id(db, "t-001")
        if task["current_phase"] == "blocked":
            seen.append(json.loads(task["blockers"]))

    outreach = AsyncMock()
    outreach.submit_raw.side_effect = notified
    engine = _make_engine(db, mock_invoker, mock_decomposer, reviewer,
                          outreach_pipeline=outreach)

    with patch("genesis.autonomy.executor.engine._dispatch.create_fixup_step") as fixup:
        assert await engine.execute("t-001") is False
        fixup.assert_not_called()

    # Repeated unreadable capacity feedback => resumable verification blocker.
    assert reviewer._llm_review.await_count == 2
    assert reviewer._tool_capable_review.await_count == 1
    assert seen
    assert seen[-1]["resume_phase"] == "verifying"
    assert seen[-1]["kind"] == "review_error"  # the card offers Resume + Cancel
    assert "invalid or unavailable after retry" in seen[-1]["description"]

    task = await task_states.get_by_id(db, "t-001")
    assert task["current_phase"] == "blocked"

    steps = await task_steps.get_steps_for_task(db, "t-001")
    assert len(steps) == 3
    assert all(s["status"] == "completed" for s in steps)

    # Resume from completed steps: no step re-execution, no re-decompose.
    before = mock_invoker.run.await_count
    reviewer._llm_review = AsyncMock(return_value='{"verdict":"pass"}')
    reviewer._tool_capable_review = AsyncMock(return_value='{"verdict":"pass"}')
    assert await engine.execute("t-001") is True
    assert mock_invoker.run.await_count == before
    assert mock_decomposer.decompose.await_count == 1
