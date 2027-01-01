"""Tests for genesis.autonomy.executor.step_dispatcher.StepDispatcher.

Focuses on the approval-gate pre-check logic in ``dispatch_step`` —
specifically the interaction between ``find_site_pending`` and
``find_recently_approved`` that prevents approved requests from being
permanently blocked.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.autonomy.autonomous_dispatch import AutonomousDispatchDecision
from genesis.autonomy.executor.resources import RequiredSkillUnavailableError
from genesis.autonomy.executor.step_dispatcher import StepDispatcher

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_step(idx: int = 0, step_type: str = "code") -> dict:
    return {
        "idx": idx,
        "type": step_type,
        "description": "test step",
    }


def _make_dispatcher(
    *,
    autonomous_dispatcher: AsyncMock | None = None,
) -> StepDispatcher:
    return StepDispatcher(
        db=AsyncMock(),
        invoker=AsyncMock(),
        autonomous_dispatcher=autonomous_dispatcher,
    )


def _mock_autonomous_dispatcher(
    *,
    pending: dict | None = None,
    approved: dict | None = None,
    route_decision: AutonomousDispatchDecision | None = None,
    find_pending_exc: Exception | None = None,
    find_approved_exc: Exception | None = None,
) -> AsyncMock:
    """Build a mock AutonomousDispatchRouter with configurable gate behavior."""
    gate = AsyncMock()
    if find_pending_exc:
        gate.find_site_pending = AsyncMock(side_effect=find_pending_exc)
    else:
        gate.find_site_pending = AsyncMock(return_value=pending)

    if find_approved_exc:
        gate.find_recently_approved = AsyncMock(side_effect=find_approved_exc)
    else:
        gate.find_recently_approved = AsyncMock(return_value=approved)

    router = AsyncMock()
    router.approval_gate = gate
    if route_decision is not None:
        router.route = AsyncMock(return_value=route_decision)
    else:
        router.route = AsyncMock(
            return_value=AutonomousDispatchDecision(
                mode="cli_approved",
                reason="approved for CLI",
            ),
        )
    return router


# ---------------------------------------------------------------------------
# Approval-gate pre-check tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestApprovalGatePreCheck:
    """Test the pre-check logic that gates step dispatch on approval state."""

    @pytest.mark.parametrize("mode", ["cli_approved", "api", "pending", "approved", "blocked"])
    async def test_context_reaches_cli_and_api_without_changing_approval(self, mode, monkeypatch):
        monkeypatch.setattr("genesis.db.crud.task_steps.update_step", AsyncMock())
        output = MagicMock(
            is_error=False, text='{"status":"completed","result":"done"}',
            cost_usd=0.01, session_id="sess", model_used="sonnet",
        )
        pending = {"id": "req-1"} if mode in ("pending", "approved") else None
        ad = _mock_autonomous_dispatcher(
            pending=pending, approved={"id": "req-1"} if mode == "approved" else None,
            route_decision=AutonomousDispatchDecision(
                mode="cli_approved" if mode in ("pending", "approved") else mode,
                reason="route decision", output=output if mode == "api" else None,
            ),
        )
        sd = _make_dispatcher(autonomous_dispatcher=ad)
        sd._invoker.run.return_value = output
        result = await sd.execute_step(
            "t-1", _make_step(step_type="research"), [],
            task_description="Real goal", planned_step_count=3,
        )
        if mode == "pending":
            assert result.status == "blocked"
            ad.route.assert_not_awaited()
            sd._invoker.run.assert_not_awaited()
            return
        request = ad.route.call_args.args[0]
        assert request.messages[0]["content"] == request.cli_invocation.prompt
        assert "## Task\nReal goal\nPlanned step count: 3" in request.messages[0]["content"]
        if mode in ("api", "blocked"):
            sd._invoker.run.assert_not_awaited()
        else:
            assert sd._invoker.run.call_args.args[0].prompt == request.messages[0]["content"]
        assert result.status == ("blocked" if mode == "blocked" else "completed")

    async def test_pending_no_approval_blocks(self) -> None:
        """When there is a pending request and no approval, step is blocked."""
        pending_row = {"id": "req-1", "status": "pending"}
        ad = _mock_autonomous_dispatcher(pending=pending_row, approved=None)
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        result = await sd.dispatch_step("t-1", _make_step(), [])

        assert result.status == "blocked"
        assert "awaiting approval req-1" in result.result
        ad.approval_gate.find_site_pending.assert_awaited_once()
        ad.approval_gate.find_recently_approved.assert_awaited_once()
        # route() should NOT have been called — we blocked early.
        ad.route.assert_not_awaited()

    async def test_pending_with_approval_falls_through_to_route(self) -> None:
        """When pending exists but approval is granted, fall through to route()."""
        pending_row = {"id": "req-1", "status": "pending"}
        approved_row = {"id": "req-1", "status": "approved"}
        decision = AutonomousDispatchDecision(
            mode="cli_approved",
            reason="CLI fallback approved",
        )
        ad = _mock_autonomous_dispatcher(
            pending=pending_row,
            approved=approved_row,
            route_decision=decision,
        )
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        result = await sd.dispatch_step("t-1", _make_step(), [])

        # Should NOT be blocked — route() should have been called.
        ad.route.assert_awaited_once()
        # Result depends on route() returning cli_approved, which
        # means the invoker runs. Since our invoker is a mock, we
        # just verify we didn't get "blocked".
        # (cli_approved without invoker mock output will go to the
        #  invoker.run path, which is mocked.)
        assert result.status != "blocked" or "awaiting approval" not in result.result

    async def test_no_pending_goes_straight_to_route(self) -> None:
        """When there is no pending approval, go straight to route()."""
        decision = AutonomousDispatchDecision(
            mode="cli_approved",
            reason="approved",
        )
        ad = _mock_autonomous_dispatcher(pending=None, route_decision=decision)
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        await sd.dispatch_step("t-1", _make_step(), [])

        ad.approval_gate.find_site_pending.assert_awaited_once()
        # find_recently_approved should NOT be called when there's no pending.
        ad.approval_gate.find_recently_approved.assert_not_awaited()
        ad.route.assert_awaited_once()

    async def test_find_pending_exception_proceeds_to_route(self) -> None:
        """If find_site_pending raises, proceed to route() (fail-open)."""
        decision = AutonomousDispatchDecision(
            mode="cli_approved",
            reason="approved",
        )
        ad = _mock_autonomous_dispatcher(
            find_pending_exc=RuntimeError("db error"),
            route_decision=decision,
        )
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        await sd.dispatch_step("t-1", _make_step(), [])

        ad.route.assert_awaited_once()

    async def test_find_approved_exception_treats_as_pending(self) -> None:
        """If find_recently_approved raises, treat as still pending (fail-safe)."""
        pending_row = {"id": "req-2", "status": "pending"}
        ad = _mock_autonomous_dispatcher(
            pending=pending_row,
            find_approved_exc=RuntimeError("db error"),
        )
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        step_result = await sd.dispatch_step("t-1", _make_step(), [])

        assert step_result.status == "blocked"
        assert "awaiting approval req-2" in step_result.result
        ad.route.assert_not_awaited()

    async def test_route_blocked_returns_blocked(self) -> None:
        """When route() returns blocked, the step result is blocked."""
        decision = AutonomousDispatchDecision(
            mode="blocked",
            reason="CLI fallback disabled",
        )
        ad = _mock_autonomous_dispatcher(pending=None, route_decision=decision)
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        result = await sd.dispatch_step("t-1", _make_step(), [])

        assert result.status == "blocked"
        assert result.blocker_description == "CLI fallback disabled"

    async def test_policy_id_uses_step_type(self) -> None:
        """Verify policy_id is constructed from step type."""
        pending_row = {"id": "req-3", "status": "pending"}
        ad = _mock_autonomous_dispatcher(pending=pending_row, approved=None)
        sd = _make_dispatcher(autonomous_dispatcher=ad)

        await sd.dispatch_step("t-1", _make_step(step_type="research"), [])

        # Should have queried with policy_id "executor_research"
        ad.approval_gate.find_site_pending.assert_awaited_once_with(
            subsystem="task_executor",
            policy_id="executor_research",
        )
        ad.approval_gate.find_recently_approved.assert_awaited_once_with(
            subsystem="task_executor",
            policy_id="executor_research",
        )


# ---------------------------------------------------------------------------
# No autonomous dispatcher (direct invoker path)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestNoAutonomousDispatcher:
    """When autonomous_dispatcher is None, steps go directly to invoker."""

    async def test_direct_invoker_success(self) -> None:
        invoker = AsyncMock()
        invoker.run = AsyncMock(return_value=MagicMock(
            is_error=False,
            text='{"status": "completed", "result": "done"}',
            cost_usd=0.01,
            session_id="sess-1",
            model_used="sonnet",
        ))
        sd = StepDispatcher(
            db=AsyncMock(),
            invoker=invoker,
            autonomous_dispatcher=None,
        )

        result = await sd.dispatch_step("t-1", _make_step(), [])

        assert result.status == "completed"
        invoker.run.assert_awaited_once()

    async def test_direct_invoker_error(self) -> None:
        invoker = AsyncMock()
        invoker.run = AsyncMock(return_value=MagicMock(
            is_error=True,
            error_message="session crashed",
            text="",
            cost_usd=0.0,
            session_id="sess-2",
            model_used="sonnet",
        ))
        sd = StepDispatcher(
            db=AsyncMock(),
            invoker=invoker,
            autonomous_dispatcher=None,
        )

        result = await sd.dispatch_step("t-1", _make_step(), [])

        assert result.status == "failed"
        assert "session crashed" in result.result

    async def test_required_delegated_skill_failure_blocks_dispatch(self) -> None:
        invoker = AsyncMock()
        sd = StepDispatcher(db=AsyncMock(), invoker=invoker)
        step = _make_step(step_type="research") | {"skills": ["research"]}

        with patch(
            "genesis.autonomy.executor.step_dispatcher.load_step_resources",
            side_effect=RequiredSkillUnavailableError(
                "required delegated skill unavailable: web-research"
            ),
        ):
            result = await sd.dispatch_step("t-1", step, [])

        assert result.status == "failed"
        assert result.blocker_description == (
            "required delegated skill unavailable: web-research"
        )
        invoker.run.assert_not_awaited()


@pytest.mark.asyncio
class TestModelOverride:
    """model_override upgrades CODE/VERIFICATION steps only."""

    def _invoker(self):
        invoker = AsyncMock()
        invoker.run = AsyncMock(return_value=MagicMock(
            is_error=False,
            text='{"status": "completed", "result": "done"}',
            cost_usd=0.01, session_id="s", model_used="opus",
        ))
        return invoker

    async def _model_used(self, step_type, model_override):
        invoker = self._invoker()
        sd = StepDispatcher(db=AsyncMock(), invoker=invoker, autonomous_dispatcher=None)
        await sd.dispatch_step(
            "t-1", _make_step(step_type=step_type), [],
            model_override=model_override,
        )
        return invoker.run.call_args[0][0].model

    async def test_code_step_uses_override(self) -> None:
        from genesis.cc.types import CCModel
        assert await self._model_used("code", CCModel.OPUS) == CCModel.OPUS

    async def test_verification_step_uses_override(self) -> None:
        from genesis.cc.types import CCModel
        assert await self._model_used("verification", CCModel.OPUS) == CCModel.OPUS

    async def test_research_step_ignores_override(self) -> None:
        from genesis.cc.types import CCModel
        # Non-code steps stay on Sonnet even under a build-lane override.
        assert await self._model_used("research", CCModel.OPUS) == CCModel.SONNET

    async def test_code_step_defaults_sonnet_without_override(self) -> None:
        from genesis.cc.types import CCModel
        assert await self._model_used("code", None) == CCModel.SONNET

    async def test_try_workaround_preserves_override(self, monkeypatch) -> None:
        from genesis.cc.types import CCModel
        monkeypatch.setattr(
            "genesis.db.crud.task_steps.update_step", AsyncMock(),
        )
        invoker = self._invoker()
        workaround = AsyncMock()
        workaround.search = AsyncMock(return_value=MagicMock(
            found=True, approach="do it differently",
        ))
        sd = StepDispatcher(
            db=AsyncMock(), invoker=invoker,
            autonomous_dispatcher=None, workaround_searcher=workaround,
        )
        await sd.try_workaround(
            "t-1", _make_step(step_type="code"),
            MagicMock(result="failed"), [],
            model_override=CCModel.OPUS,
        )
        # The recovery retry must NOT silently drop to Sonnet.
        assert invoker.run.call_args[0][0].model == CCModel.OPUS

    async def test_try_research_preserves_override(self, monkeypatch) -> None:
        from genesis.cc.types import CCModel
        monkeypatch.setattr(
            "genesis.db.crud.task_steps.update_step", AsyncMock(),
        )
        invoker = self._invoker()
        research = AsyncMock()
        research.research = AsyncMock(return_value=MagicMock(
            found=True, approach="research-derived approach",
        ))
        sd = StepDispatcher(
            db=AsyncMock(), invoker=invoker,
            autonomous_dispatcher=None, research_searcher=research,
        )
        await sd.try_research(
            "t-1", _make_step(step_type="verification"),
            MagicMock(result="failed"), [],
            model_override=CCModel.OPUS,
        )
        assert invoker.run.call_args[0][0].model == CCModel.OPUS


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", ["workaround", "research"])
@pytest.mark.parametrize(
    ("text", "is_error", "kept"),
    [
        ('{"status": "blocked", "blocker_description": "which branch?"}', False, True),
        ('{"status": "completed", "result": "done"}', False, True),
        # A model-reported failure is a block too (owner ruling 2026-11-05).
        ('{"status": "failed", "result": "no"}', False, True),
        ("session crashed", True, False),
    ],
)
async def test_a_recovery_retry_that_blocks_is_returned_not_dropped(
    monkeypatch, helper, text, is_error, kept
):
    """A workaround or research retry that ends blocked comes back to the
    engine (which stops there) instead of being thrown away; only a retry whose
    session failed outright is dropped so the next recovery layer runs."""
    monkeypatch.setattr("genesis.db.crud.task_steps.update_step", AsyncMock())
    invoker = AsyncMock()
    invoker.run = AsyncMock(return_value=MagicMock(
        is_error=is_error, text=text, cost_usd=0.0, session_id="s", model_used="sonnet",
        final_status=None, error_message="session crashed",
    ))
    found = MagicMock(found=True, approach="another way")
    if helper == "workaround":
        searcher = AsyncMock()
        searcher.search = AsyncMock(return_value=found)
        sd = StepDispatcher(
            db=AsyncMock(), invoker=invoker,
            autonomous_dispatcher=None, workaround_searcher=searcher,
        )
        retry = await sd.try_workaround(
            "t-1", _make_step(step_type="code"), MagicMock(result="failed"), [],
        )
    else:
        searcher = AsyncMock()
        searcher.research = AsyncMock(return_value=found)
        sd = StepDispatcher(
            db=AsyncMock(), invoker=invoker,
            autonomous_dispatcher=None, research_searcher=searcher,
        )
        retry, _ = await sd.try_research(
            "t-1", _make_step(step_type="code"), MagicMock(result="failed"), [],
        )
    assert (retry is not None) is kept
