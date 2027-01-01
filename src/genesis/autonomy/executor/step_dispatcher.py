"""Step dispatcher — routes individual task steps to CC sessions.

Extracted from ``engine.py`` to isolate step-level dispatch logic
(CC invocation, API/CLI routing, workaround recovery) from the
task-level state machine orchestration.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from genesis.autonomy.autonomous_dispatch import AutonomousDispatchRequest
from genesis.autonomy.executor import dispatch as _dispatch
from genesis.autonomy.executor.resources import (
    RequiredSkillUnavailableError,
    load_step_resources,
)
from genesis.autonomy.executor.types import ResearchResult, StepResult, StepType
from genesis.cc.final_status import FinalStatus

logger = logging.getLogger(__name__)


def _step_status(parsed: dict, output) -> tuple[str, str | None, str | None]:
    """The step's status, blocker description, and result text override.

    The step's own JSON status stands, except that a JSON ``failed`` is a
    self-report too, and the session's final report (cc/final_status.py) saying
    ``blocked`` or ``failed`` wins over a JSON ``completed`` or no JSON at all:
    a step denied a tool usually exits cleanly and claims nothing, and
    ``parse_step_output`` then defaults to completed. A blocked step reaches
    the owner through the engine's existing blocker notification. Nothing
    reported anywhere stays ``completed``, as before.

    A reported ``failed`` is ``blocked`` too, never ``failed`` (owner ruling
    2026-11-05): ``failed`` starts automatic re-runs (workaround, research, up
    to 10 exit-gate retries) of a step that may already have done its work,
    which is not safe to repeat on the model's word alone; the owner decides.
    Revisit once the self-report's accuracy is measured. The third value is
    the blocker reason, for a stop with no JSON ``result``.
    """
    status = parsed.get("status", "completed")
    blocker = parsed.get("blocker_description")
    report = getattr(output, "final_status", None)
    if status == "failed":
        # The final report's reason explains the failure only when the report
        # itself says the step did not finish.
        reported_stop = isinstance(report, FinalStatus) and report.status in ("blocked", "failed")
        reason = blocker or (report.reason if reported_stop else "") or "Step reported failed"
        return "blocked", reason, None if "result" in parsed else reason
    reported = report.status if isinstance(report, FinalStatus) else None
    if status != "completed" or reported not in ("blocked", "failed"):
        return status, blocker, None
    status = "blocked"
    reason = report.reason or f"Step reported {reported}"
    return status, blocker or reason, None if "result" in parsed else reason


def _as_text(value: object) -> str:
    """A field of the model's step JSON as text: a string as it is, null as
    empty, anything else as JSON. The engine slices and compares these fields,
    so an object or a number there would crash the task instead of blocking it."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, default=str)


def _block_kind(parsed: dict, output) -> str | None:
    """``step_failed`` when ``_step_status`` blocked the step on a reported failure.

    The owner's card offers such a step Cancel only, never Retry: it may have
    done part of its work already. That covers a JSON ``failed`` and a final
    report of ``failed`` over a JSON ``completed`` (or none). Any other block
    is a question (None).
    """
    status = parsed.get("status", "completed")
    if status == "failed":
        return "step_failed"
    if status != "completed":
        return None
    report = getattr(output, "final_status", None)
    if isinstance(report, FinalStatus) and report.status == "failed":
        return "step_failed"
    return None


class StepDispatcher:
    """Dispatch individual task steps to CC sessions or API providers.

    Handles:
    - CC invocation with model/effort selection
    - API-first routing via ``AutonomousDispatchRouter``
    - Call-site gating pre-check (skip if approval pending)
    - DB step recording (started_at, status, result_json, cost)
    - Workaround recovery for failed steps
    """

    def __init__(
        self,
        *,
        db: Any,
        invoker: Any,
        autonomous_dispatcher: Any | None = None,
        workaround_searcher: Any | None = None,
        research_searcher: Any | None = None,
    ) -> None:
        self._db = db
        self._invoker = invoker
        self._autonomous_dispatcher = autonomous_dispatcher
        self._workaround = workaround_searcher
        self._research = research_searcher

    async def execute_step(
        self,
        task_id: str,
        step: dict,
        prior_results: list[StepResult],
        *,
        workaround: str | None = None,
        worktree_path: Path | None = None,
        model_override: Any = None,
        task_description: str | None = None,
        planned_step_count: int | None = None,
    ) -> StepResult:
        """Execute and record a single step via CC session.

        Wraps ``dispatch_step`` with DB recording (started_at,
        status, result_json, cost, session_id, model_used).

        ``model_override`` (a ``CCModel``) upgrades CODE/VERIFICATION steps
        only — used by the build lane to run those steps on Opus.
        """
        from genesis.db.crud import task_steps

        step_idx = step["idx"]
        started_at = datetime.now(UTC).isoformat()

        await task_steps.update_step(
            self._db, task_id, step_idx,
            status="executing",
            started_at=started_at,
        )

        start = time.monotonic()
        try:
            result = await self.dispatch_step(
                task_id, step, prior_results,
                workaround=workaround,
                worktree_path=worktree_path,
                model_override=model_override,
                task_description=task_description,
                planned_step_count=planned_step_count,
            )
        except Exception as exc:
            duration = time.monotonic() - start
            logger.error(
                "Step %d of task %s failed: %s",
                step_idx, task_id, exc,
                exc_info=True,
            )
            result = StepResult(
                idx=step_idx,
                status="failed",
                result=str(exc),
                duration_s=duration,
            )

        completed_at = datetime.now(UTC).isoformat()
        await task_steps.update_step(
            self._db, task_id, step_idx,
            status=result.status,
            result_json=json.dumps({
                "result": result.result[:2000],
                "artifacts": result.artifacts,
                "blocker": result.blocker_description,
            }),
            cost_usd=result.cost_usd,
            model_used=result.model_used,
            session_id=result.session_id,
            completed_at=completed_at,
        )

        return result

    async def dispatch_step(
        self,
        task_id: str,
        step: dict,
        prior_results: list[StepResult],
        *,
        workaround: str | None = None,
        worktree_path: Path | None = None,
        model_override: Any = None,
        task_description: str | None = None,
        planned_step_count: int | None = None,
    ) -> StepResult:
        """Dispatch step to a CC session or deterministic executor.

        Deterministic step types (bash, test, git) run shell commands
        directly — no CC session, no LLM, no cost.  All other types
        use CC sessions via the invoker/autonomous dispatcher.
        """
        from genesis.cc.types import CCInvocation, CCModel, EffortLevel, background_session_dir

        step_idx = step["idx"]
        step_type_str = step.get("type", "code")
        try:
            step_type = StepType(step_type_str)
        except ValueError:
            step_type = StepType.CODE

        # Deterministic steps bypass CC entirely — UNLESS a workaround
        # is provided (from the recovery pipeline), in which case the
        # LLM needs to adapt the command, so we fall through to CC.
        if step_type.is_deterministic and not workaround:
            from genesis.autonomy.executor.deterministic import (
                execute_deterministic_step,
            )

            return await execute_deterministic_step(
                step,
                worktree_path=worktree_path,
                prior_results=prior_results,
            )

        # Load assigned resources (skills, procedures) for this step
        resources: str | None = None
        try:
            resources = await load_step_resources(self._db, step)
        except RequiredSkillUnavailableError as exc:
            logger.error("Step resource loading blocked: %s", exc)
            return StepResult(
                idx=step_idx,
                status="failed",
                result=str(exc),
                blocker_description=str(exc),
            )
        except Exception:
            logger.debug("Step resource loading failed", exc_info=True)

        prompt = _dispatch.build_step_prompt(
            step, prior_results, workaround, resources=resources,
            task_description=task_description,
            planned_step_count=planned_step_count,
        )

        # CODE steps use worktree working directory (Amendment #7)
        working_dir: str | None = None
        if worktree_path and step_type == StepType.CODE:
            working_dir = str(worktree_path)
        else:
            working_dir = background_session_dir()

        # Effort: HIGH for code/verification, MEDIUM otherwise
        is_code_or_verify = step_type in (StepType.CODE, StepType.VERIFICATION)
        effort = EffortLevel.HIGH if is_code_or_verify else EffortLevel.MEDIUM

        # Model: SONNET by default; a build-lane task upgrades its CODE and
        # VERIFICATION steps to the override model (Opus). Research/analysis/
        # synthesis stay on SONNET regardless — quality-over-cost applies to
        # the steps that write and check code.
        model = (
            model_override
            if (model_override is not None and is_code_or_verify)
            else CCModel.SONNET
        )

        # Secure-by-default MCP scoping. strict_mcp_config defaults to True, so
        # --mcp-config is authoritative. CODE steps run in the worktree cwd (where
        # project-scoped genesis + serena servers would otherwise load); VERIFICATION
        # runs in background_session_dir. Pin both to the genesis-only "reflection"
        # profile so strict drops the user-scoped serena/gitnexus/codebase-memory
        # servers. build_mcp_config loads servers WHOLESALE, so also pass the MCP
        # portion of the reflection denylist: this DENIES the write/admin genesis
        # tools (settings_update — which could disable the autonomous approval gate —
        # ego_directive, campaign_*, module_call, direct_session_run, task_submit,
        # memory_store, knowledge_ingest, …) while KEEPING genesis READ tools and the
        # built-ins (Bash/Write/Edit) that code steps need. Built-ins are unaffected by
        # strict; code edits still flow through the audited Edit/Write PreToolUse hooks.
        # Mirrors research.py/DirectSession (never mcp_config without a denylist).
        # Non-code steps get no MCP: strict with no config → zero servers (probe-verified).
        step_mcp_config: str | None = None
        step_disallowed: list[str] | None = None
        if is_code_or_verify:
            try:
                from genesis.cc.session_config import SessionConfigBuilder

                _scb = SessionConfigBuilder()
                step_mcp_config = _scb.build_mcp_config("reflection")
                step_disallowed = [
                    t for t in _scb.build_reflection_disallowed() if t.startswith("mcp__")
                ]
            except Exception:
                logger.debug(
                    "step MCP config build failed; running with no MCP", exc_info=True
                )
                step_mcp_config = None
                step_disallowed = None

        invocation = CCInvocation(
            prompt=prompt,
            expect_output=True,  # silent-cap detection (step needs a result)
            model=model,
            effort=effort,
            timeout_s=step_type.default_timeout_s,
            skip_permissions=True,
            mcp_config=step_mcp_config,
            disallowed_tools=step_disallowed,
            working_dir=working_dir,
            # A step denied what it needed usually still exits cleanly and
            # reports nothing, which read as completed (cc/final_status.py).
            report_status=True,
        )

        api_call_site_id = None
        if step_type in (StepType.RESEARCH, StepType.ANALYSIS, StepType.SYNTHESIS):
            api_call_site_id = "autonomous_executor_reasoning"

        if self._autonomous_dispatcher is not None:
            # Call-site gating pre-check: if this executor step_type is
            # already pending approval, return a blocked StepResult
            # without creating a second approval request.
            executor_policy_id = f"executor_{step_type.value}"
            try:
                pending = await (
                    self._autonomous_dispatcher.approval_gate.find_site_pending(
                        subsystem="task_executor",
                        policy_id=executor_policy_id,
                    )
                )
            except Exception:
                logger.warning(
                    "find_site_pending failed for %s; proceeding without pre-check",
                    executor_policy_id, exc_info=True,
                )
                pending = None
            if pending is not None:
                # Check whether this pending request has already been
                # approved but not yet consumed.  Without this, the
                # pre-check blocks indefinitely even after the user
                # grants approval — route() never gets the chance to
                # consume the approved request.
                try:
                    approved = await (
                        self._autonomous_dispatcher
                        .approval_gate
                        .find_recently_approved(
                            subsystem="task_executor",
                            policy_id=executor_policy_id,
                        )
                    )
                except Exception:
                    logger.warning(
                        "find_recently_approved failed for %s; "
                        "treating as still pending",
                        executor_policy_id, exc_info=True,
                    )
                    approved = None

                if approved is None:
                    # Genuinely pending — no approval yet.
                    blocker = (
                        f"awaiting approval {pending.get('id')} for "
                        f"{step_type.value} step"
                    )
                    logger.info(
                        "Task %s step %d skipped — call site blocked "
                        "on approval %s",
                        task_id, step_idx, pending.get("id"),
                    )
                    return StepResult(
                        idx=step_idx,
                        status="blocked",
                        result=blocker,
                        blocker_description=blocker,
                    )
                # Approved but unconsumed — fall through to route()
                # which will consume it atomically.
                logger.info(
                    "Task %s step %d has approved request %s — "
                    "proceeding to route()",
                    task_id, step_idx, approved.get("id"),
                )

            decision = await self._autonomous_dispatcher.route(
                AutonomousDispatchRequest(
                    subsystem="task_executor",
                    policy_id=executor_policy_id,
                    action_label=f"task step {step_idx} ({step_type.value})",
                    messages=[{"role": "user", "content": prompt}],
                    cli_invocation=invocation,
                    api_call_site_id=api_call_site_id,
                    cli_fallback_allowed=True,
                    approval_required_for_cli=False,  # task submission = approval
                    context={
                        "task_id": task_id,
                        "step_idx": step_idx,
                        "step_type": step_type.value,
                    },
                ),
            )
            if decision.mode == "blocked":
                return StepResult(
                    idx=step_idx,
                    status="blocked",
                    result=decision.reason,
                    blocker_description=decision.reason,
                )
            if decision.mode == "api" and decision.output is not None:
                parsed = _dispatch.parse_step_output(decision.output.text)
                # Same rule as the CLI path; an API output carries no report today.
                status, blocker, reason = _step_status(parsed, decision.output)
                return StepResult(
                    idx=step_idx,
                    status=status,
                    result=_as_text(reason or parsed.get("result", decision.output.text[:500])),
                    cost_usd=decision.output.cost_usd,
                    session_id=decision.output.session_id,
                    model_used=decision.output.model_used,
                    duration_s=0.0,
                    artifacts=parsed.get("artifacts", []),
                    blocker_description=None if blocker is None else _as_text(blocker),
                    block_kind=_block_kind(parsed, decision.output),
                )

        start = time.monotonic()
        output = await self._invoker.run(invocation)
        duration = time.monotonic() - start

        if output.is_error:
            return StepResult(
                idx=step_idx,
                status="failed",
                result=output.error_message or output.text[:500],
                cost_usd=output.cost_usd,
                session_id=output.session_id,
                model_used=output.model_used,
                duration_s=duration,
            )

        # Parse structured output from CC response
        parsed = _dispatch.parse_step_output(output.text)
        status, blocker, reason = _step_status(parsed, output)

        return StepResult(
            idx=step_idx,
            status=status,
            result=_as_text(reason or parsed.get("result", output.text[:500])),
            cost_usd=output.cost_usd,
            session_id=output.session_id,
            model_used=output.model_used,
            duration_s=duration,
            artifacts=parsed.get("artifacts", []),
            blocker_description=None if blocker is None else _as_text(blocker),
            block_kind=_block_kind(parsed, output),
        )

    async def try_workaround(
        self,
        task_id: str,
        step: dict,
        failed_result: StepResult,
        step_results: list[StepResult],
        *,
        worktree_path: Path | None = None,
        model_override: Any = None,
        task_description: str | None = None,
        planned_step_count: int | None = None,
    ) -> StepResult | None:
        """Attempt workaround for a failed step.

        Returns the retry when it completed or blocked (a question, or a
        reported failure: the engine stops there and the owner decides; a
        reported failure is never re-run automatically), else None.
        """
        if not self._workaround:
            return None

        try:
            wa_result = await self._workaround.search(
                step, failed_result.result, [],
            )
        except Exception:
            logger.error(
                "Workaround search failed for step %d",
                step["idx"], exc_info=True,
            )
            return None

        if wa_result is None or not wa_result.found or not wa_result.approach:
            return None

        # Retry with workaround context (preserve any build-lane model upgrade)
        retry = await self.execute_step(
            task_id, step, step_results,
            workaround=wa_result.approach,
            worktree_path=worktree_path,
            model_override=model_override,
            task_description=task_description,
            planned_step_count=planned_step_count,
        )
        return retry if retry.status in ("completed", "blocked") else None

    async def try_due_diligence(
        self,
        step: dict,
        failed_result: StepResult,
    ) -> str | None:
        """Quick inline research. Returns context string or None."""
        if not self._research:
            return None

        try:
            return await self._research.inline_due_diligence(
                step, failed_result.result,
            )
        except Exception:
            logger.error(
                "Due diligence failed for step %s",
                step.get("idx", "?"), exc_info=True,
            )
            return None

    async def try_research(
        self,
        task_id: str,
        step: dict,
        failed_result: StepResult,
        step_results: list[StepResult],
        due_diligence_results: str | None = None,
        *,
        worktree_path: Path | None = None,
        model_override: Any = None,
        task_description: str | None = None,
        planned_step_count: int | None = None,
    ) -> tuple[StepResult | None, ResearchResult | None]:
        """Dispatch research session. Returns (retry_result, research_result).

        If research finds an approach, retries the step with that context.
        Returns (retry, research_result) when the retry completed or blocked
        (the engine stops on a block, as for the workaround), else
        (None, research_result).
        """
        if not self._research:
            return None, None

        try:
            research_result = await self._research.research(
                step, failed_result.result, [],
                due_diligence_results=due_diligence_results,
            )
        except Exception:
            logger.error(
                "Research session failed for step %s",
                step.get("idx", "?"), exc_info=True,
            )
            return None, None

        if research_result is None or not research_result.found:
            return None, research_result

        # Retry with research-derived approach (preserve build-lane model upgrade)
        retry = await self.execute_step(
            task_id, step, step_results,
            workaround=research_result.approach,
            worktree_path=worktree_path,
            model_override=model_override,
            task_description=task_description,
            planned_step_count=planned_step_count,
        )
        if retry.status in ("completed", "blocked"):
            return retry, research_result
        return None, research_result
