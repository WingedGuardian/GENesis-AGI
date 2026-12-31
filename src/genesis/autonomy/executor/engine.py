"""Task executor engine -- state machine for autonomous task execution.

Drives a task through its lifecycle:
    PENDING -> OBSERVING -> REVIEWING -> PLANNING -> EXECUTING
    -> VERIFYING -> SYNTHESIZING -> DELIVERING -> RETROSPECTIVE
    -> COMPLETED

Implements:
- Amendment #1:  Blocker persistence (DB before notification)
- Amendment #4:  Review iteration cap (max 2)
- Amendment #7:  Worktree management for CODE steps
- Amendment #10: Formal state transitions via validate_transition()
- Amendment #13: Global pause check at each checkpoint
- Recovery:      Phase resume — skip OBSERVING/REVIEWING/PLANNING on recovery
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from genesis.autonomy.decomposer import has_deliverable_frame
from genesis.autonomy.executor import dispatch as _dispatch
from genesis.autonomy.executor import observe as _observe
from genesis.autonomy.executor import worktree_mgr as _worktree
from genesis.autonomy.executor.step_dispatcher import StepDispatcher
from genesis.autonomy.executor.types import (
    ExecutionTrace,
    InvalidTransitionError,
    StepResult,
    TaskCancelledInStoreError,
    TaskPhase,
    validate_transition,
)
from genesis.feedback.bus import SignalType, record_outcome
from genesis.util.proc_kill import kill_process_group, reap_bounded

if TYPE_CHECKING:
    # Runtime import stays lazy inside _run_scope_gate (executor/__init__ ->
    # engine -> decomposer would cycle at import time).
    from genesis.autonomy.executor.scope_gate import ScopeGateResult

logger = logging.getLogger(__name__)

MAX_REVIEW_ITERATIONS = 2  # Amendment #4

# Repo root: four parents up from executor/engine.py -> src/genesis/autonomy/executor
_REPO_ROOT = Path(__file__).resolve().parents[4]
_WORKTREE_BASE = _REPO_ROOT / ".claude" / "worktrees"

# Hard bound for the delivery `git push`. _deliver runs under the executor's
# Semaphore(1) (dispatcher._guarded_execute), so a network-stalled push with
# no timeout wedges ALL autonomy — the same class the scope-gate's 60s bound
# on local git ops (below) already guards. Push is a network op that can
# legitimately take minutes on a large branch/slow link, hence 300s, and the
# expiry degrades to the existing "Branch push failed" path (recoverable:
# the branch can be pushed manually; the task itself is already complete).
_GIT_PUSH_TIMEOUT_S = 300.0


async def _run_git_push(wt_path: Path, branch: str) -> tuple[int, str]:
    """Run the delivery ``git push`` with a hard timeout + group kill.

    Returns ``(returncode, stderr_text)``; timeout returns ``(128, msg)``.
    Spawned in its own session/group: when a push stalls it is usually git's
    ssh/credential CHILD that is stuck — killing only git would orphan the
    hung helper (the tree-leak class fixed repo-wide in this change).
    """
    proc = await asyncio.create_subprocess_exec(
        "git", "push", "-u", "origin", branch,
        cwd=str(wt_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        _, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_GIT_PUSH_TIMEOUT_S,
        )
    except TimeoutError:
        kill_process_group(proc)
        await reap_bounded(proc)
        return 128, f"git push timed out after {int(_GIT_PUSH_TIMEOUT_S)}s"
    except asyncio.CancelledError:
        # Cancellation mid-push: the detached git/ssh tree sees no ambient
        # signal — group-kill before propagating or it runs on.
        kill_process_group(proc)
        await reap_bounded(proc)
        raise
    return proc.returncode or 0, stderr.decode(errors="replace")


#: How much of a blocked step's own result its blocker text carries.
_BLOCKER_RESULT_CAP = 1000


def _with_step_output(description: str, result: StepResult) -> str:
    """The blocker text, plus the step's own result and artifact names.

    A review fixup has no saved step row, so the blocker is the only place the
    owner's card and the task's detail can show what the fixup did. The fields
    come from the model's JSON, so none is trusted to be a string or a list,
    and the added text leaves the box on the card, so credential-shaped spans
    are redacted before it is cut to its cap.
    """
    from genesis.security.output_scanner import redact_credentials

    def as_text(value: object) -> str:
        # JSON for anything not already text, so the redactor's JSON-member
        # rule sees a credential held in a nested object.
        if isinstance(value, str):
            return value
        return json.dumps(value, ensure_ascii=False, default=str)

    description = str(description)
    parts = [description]
    text = as_text(result.result or "").strip()
    if text and text != description.strip():
        parts.append(f"Step result: {redact_credentials(text)[0][:_BLOCKER_RESULT_CAP]}")
    artifacts = result.artifacts
    if artifacts and not isinstance(artifacts, list | tuple):
        artifacts = [artifacts]
    if artifacts:
        names = ", ".join(as_text(a) for a in artifacts[:20])
        parts.append("Artifacts: " + redact_credentials(names)[0])
    return "\n\n".join(parts)


class CCSessionExecutor:
    """State machine driving autonomous multi-step task execution."""

    def __init__(
        self,
        *,
        db: Any,
        invoker: Any,
        decomposer: Any,
        reviewer: Any,
        workaround_searcher: Any | None = None,
        research_searcher: Any | None = None,
        router: Any | None = None,
        tracer: Any | None = None,
        outreach_pipeline: Any | None = None,
        event_bus: Any | None = None,
        runtime: Any | None = None,
        autonomous_dispatcher: Any | None = None,
        exec_semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self._db = db
        self._invoker = invoker
        self._decomposer = decomposer
        self._reviewer = reviewer
        self._router = router
        self._tracer = tracer
        self._outreach = outreach_pipeline
        self._event_bus = event_bus
        self._runtime = runtime
        self._autonomous_dispatcher = autonomous_dispatcher
        self._exec_semaphore = exec_semaphore

        # Step dispatch (extracted to StepDispatcher)
        self._step_dispatcher = StepDispatcher(
            db=db,
            invoker=invoker,
            autonomous_dispatcher=autonomous_dispatcher,
            workaround_searcher=workaround_searcher,
            research_searcher=research_searcher,
        )

        # In-memory state
        self._active_tasks: dict[str, TaskPhase] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._pause_events: dict[str, asyncio.Event] = {}
        self._paused_tasks: set[str] = set()
        self._worktree_paths: dict[str, Path] = {}
        # Where each task was cut from (None = unresolved). Also persisted as
        # the `base_branch` / `base_sha` outputs so a restart keeps it.
        self._bases: dict[str, _worktree.BaseRef | None] = {}
        self._semaphore_released: set[str] = set()  # tracks tasks whose semaphore was released during pause

    # =================================================================
    # Main lifecycle
    # =================================================================

    async def execute(self, task_id: str) -> bool:
        """Run a task through its full lifecycle.

        Returns ``True`` on successful completion, ``False`` on
        blocker/failure/cancellation.

        Supports recovery resume: if the task was previously blocked in
        EXECUTING, VERIFYING, or BLOCKED phase, existing step results
        are loaded from the DB and REVIEWING/PLANNING are skipped.
        """
        from genesis.db.crud import task_states, task_steps

        task = await task_states.get_by_id(self._db, task_id)
        if task is None:
            logger.error("Task %s not found in DB", task_id)
            return False

        # --- Refuse non-restartable phases up front (WS-C / F2) -----------
        # A duplicate or stale dispatch that lands on a task which already ran
        # (completed), is past a safe restart point (synthesizing/delivering/
        # retrospective), is a transient claim (dispatching), or is terminal
        # must never re-run it. Refuse before any work. The atomic claim and
        # the resume-vs-restart decision happen AFTER the plan read below, so a
        # task that fails its plan read is never claimed into 'dispatching'.
        db_phase_str = task.get("current_phase", "pending")
        # 'paused' resumes from persisted steps: PAUSED is only ever reached
        # mid-EXECUTING (after >=1 step ran), so re-running it fresh would
        # silently redo completed steps and re-spend cost. Resume + re-pause at
        # the first checkpoint via _paused_tasks instead.
        _RESUMABLE_PHASES = {"executing", "verifying", "blocked", "paused"}
        # Pre-execution phases only (nothing decomposed / no code run yet):
        # safe to re-run fresh, never refuse.
        _RESTARTABLE_PHASES = {"observing", "reviewing", "planning"}
        if (
            db_phase_str != TaskPhase.PENDING.value
            and db_phase_str not in _RESUMABLE_PHASES
            and db_phase_str not in _RESTARTABLE_PHASES
        ):
            logger.warning(
                "Task %s: refusing execute() in non-restartable phase %s",
                task_id, db_phase_str,
            )
            await self._emit_claim_lost(task_id, db_phase_str)
            return False

        # Resolve plan path from outputs (may be plain string or JSON)
        raw_outputs = task.get("outputs") or ""
        plan_path = raw_outputs
        stated_confidence = None  # WS-2 P1b: optional seam via the outputs envelope
        if raw_outputs:
            try:
                parsed = json.loads(raw_outputs)
                if isinstance(parsed, dict):
                    plan_path = parsed.get("plan_path", raw_outputs)
                    stated_confidence = parsed.get("stated_confidence")
            except (json.JSONDecodeError, ValueError):
                pass  # plain string, use as-is

        if not plan_path:
            logger.error("Task %s has no plan path in outputs column", task_id)
            await self._fail_task(task_id, "No plan path specified")
            return False

        try:
            plan_content = Path(plan_path).expanduser().read_text(encoding="utf-8")
        except OSError:
            logger.error("Cannot read plan at %s", plan_path, exc_info=True)
            await self._fail_task(task_id, f"Cannot read plan: {plan_path}")
            return False

        description = task.get("description", "")

        # Build-lane tasks upgrade their CODE/VERIFICATION steps to Opus
        # (quality-over-cost for autonomous builds); every other source, and
        # all non-code step types, stay on Sonnet. Resolved once per run from
        # the already-loaded task row (no extra read).
        model_override = None
        if task.get("source") == "build_lane":
            from genesis.cc.types import CCModel
            model_override = CCModel.OPUS

        # Deliverable-frame tasks route delivery differently (hand the user the
        # rendered file, not a git branch). Keyed on plan_content so it survives
        # resume, where reconstructed step dicts have no `skills` key.
        is_deliverable = has_deliverable_frame(plan_content)

        # --- Claim / resume / restart (WS-C / F2) -------------------------
        # Done after the plan read so a task that fails its plan read is never
        # claimed into the transient 'dispatching' phase (just marked failed).
        if db_phase_str == TaskPhase.PENDING.value:
            # Atomically flip pending -> dispatching. Losing the claim means
            # another dispatch already took it: refuse with no side effects.
            if not await task_states.claim_for_dispatch(self._db, task_id):
                logger.info(
                    "Task %s: lost dispatch claim (already claimed/advanced), "
                    "skipping", task_id,
                )
                await self._emit_claim_lost(task_id, db_phase_str)
                return False
            resuming = False
            self._active_tasks[task_id] = TaskPhase.DISPATCHING

            # WS-2 P1b: prediction hook on the pending-path claim ONLY —
            # resume/restart re-entries rely on the ledger's dedupe key (the
            # original claim already wrote the rows). Wrapped so even an
            # import failure can never affect the claimed task.
            try:
                from genesis.ledger.writers import on_task_claimed

                await on_task_claimed(
                    self._db,
                    task_id=task_id,
                    source=task.get("source", "user"),
                    stated_confidence=stated_confidence,
                )
            except Exception:  # noqa: BLE001 — ledger is best-effort; never break the claim
                logger.debug("ledger prediction hook failed", exc_info=True)
        elif db_phase_str in _RESUMABLE_PHASES:
            resuming = True
            self._active_tasks[task_id] = TaskPhase(db_phase_str)
            logger.info(
                "Task %s: resuming from %s phase (skipping observe/review/plan)",
                task_id, db_phase_str,
            )
        else:
            # Restartable pre-execution phase (observing/reviewing/planning):
            # crashed before anything was decomposed/run, so re-run fresh.
            resuming = False
            self._active_tasks[task_id] = TaskPhase.PENDING

        cancel_event = asyncio.Event()
        self._cancel_events[task_id] = cancel_event

        # Start trace
        trace: ExecutionTrace | None = None
        if self._tracer:
            trace = self._tracer.start_trace(task_id, "genesis", description)

        try:
            if resuming:
                # Recovery path: load existing steps from DB
                existing_rows = await task_steps.get_steps_for_task(
                    self._db, task_id,
                )
                steps = [
                    {
                        "idx": row["step_idx"],
                        "type": row.get("step_type", "code"),
                        "description": row.get("description", ""),
                        "complexity": "medium",
                    }
                    for row in existing_rows
                ]

                if not steps:
                    # Blocked before PLANNING — no steps exist.
                    # Re-run from fresh path (covers both OBSERVING
                    # and REVIEWING blockers).
                    resuming = False
                    self._active_tasks[task_id] = TaskPhase.PENDING
                    logger.info(
                        "Task %s: pre-planning blocker, re-running fresh path",
                        task_id,
                    )

            if resuming:
                # Reconstruct completed StepResults from persisted data
                step_results: list[StepResult] = []
                completed_indices: set[int] = set()
                for row in existing_rows:
                    if row.get("status") == "completed" and row.get("result_json"):
                        try:
                            rj = json.loads(row["result_json"])
                        except (json.JSONDecodeError, ValueError):
                            rj = {}
                        sr = StepResult(
                            idx=row["step_idx"],
                            status="completed",
                            result=rj.get("result", ""),
                            cost_usd=row.get("cost_usd", 0.0) or 0.0,
                            session_id=row.get("session_id"),
                            model_used=row.get("model_used", ""),
                            artifacts=rj.get("artifacts", []),
                        )
                        step_results.append(sr)
                        completed_indices.add(row["step_idx"])

                # Recover or create worktree for code tasks
                has_code = any(s.get("type") == "code" for s in steps)
                if has_code:
                    recovered = await self._recover_worktree(task_id, task)
                    if not recovered:
                        await self._create_worktree(task_id)

                # Filter to only pending/failed steps
                remaining_steps = [
                    s for s in steps if s["idx"] not in completed_indices
                ]

                logger.info(
                    "Task %s: recovered %d completed steps, %d remaining",
                    task_id, len(completed_indices), len(remaining_steps),
                )
            else:
                # Fresh path: OBSERVING -> REVIEWING -> PLANNING

                # --- OBSERVING (annotation-only, never blocks) ---
                await self._transition(task_id, TaskPhase.OBSERVING)
                all_tasks = await task_states.list_all_recent(
                    self._db, limit=50,
                )
                obs = await _observe.observe(
                    updated_at=task.get("updated_at", ""),
                    repo_root=_REPO_ROOT,
                    active_tasks=all_tasks,
                    task_id=task_id,
                )
                if obs.annotations:
                    ann_text = "\n".join(f"- {a}" for a in obs.annotations)
                    plan_content = (
                        f"{plan_content}\n\n"
                        f"## Observation Warnings\n\n{ann_text}\n"
                    )
                    self._append_to_plan(
                        plan_path, "OBSERVING", ann_text,
                    )

                # --- REVIEWING ---
                await self._transition(task_id, TaskPhase.REVIEWING)
                review = await self._reviewer.review_plan(
                    plan_content, description,
                )

                if not review.passed:
                    gap_text = (
                        "; ".join(review.gaps) if review.gaps else "unspecified"
                    )
                    self._append_to_plan(
                        plan_path, "REVIEWING",
                        f"Plan review BLOCKED: {gap_text}",
                    )
                    await self._persist_blocker(
                        task_id,
                        f"Plan review found gaps: {gap_text}",
                        TaskPhase.REVIEWING,
                        kind="gate",
                    )
                    return False

                self._append_to_plan(
                    plan_path, "REVIEWING",
                    f"Plan review passed. Recommendations: "
                    f"{'; '.join(review.recommendations) if review.recommendations else 'none'}",
                )

                # --- PRE-MORTEM (fail-open) ---
                pm = await self._reviewer.pre_mortem(plan_content, description)
                if pm is not None:
                    from genesis.autonomy.executor.review import (
                        _PM_BLOCK_THRESHOLD,
                        _PM_MITIGATE_THRESHOLD,
                    )

                    if pm.confidence < _PM_BLOCK_THRESHOLD:
                        modes = "; ".join(pm.failure_modes[:3])
                        await self._persist_blocker(
                            task_id,
                            f"Pre-mortem confidence {pm.confidence}% "
                            f"(threshold {_PM_BLOCK_THRESHOLD}%): {modes}",
                            TaskPhase.REVIEWING,
                            kind="gate",
                        )
                        return False

                    if pm.confidence < _PM_MITIGATE_THRESHOLD:
                        if pm.mitigations:
                            mitigation_text = "\n".join(
                                f"- {m}" for m in pm.mitigations
                            )
                            plan_content = (
                                f"{plan_content}\n\n"
                                f"## Pre-Mortem Mitigations "
                                f"(confidence: {pm.confidence}%)\n\n"
                                f"{mitigation_text}\n"
                            )
                            logger.info(
                                "Pre-mortem injected %d mitigations (conf=%d%%)",
                                len(pm.mitigations), pm.confidence,
                            )
                        else:
                            logger.info(
                                "Pre-mortem confidence %d%% (medium) but no mitigations provided",
                                pm.confidence,
                            )

                    await self._set_output(
                        task_id, "pre_mortem",
                        json.dumps({
                            "confidence": pm.confidence,
                            "failure_modes": pm.failure_modes,
                            "mitigations": pm.mitigations,
                        }),
                    )
                    self._append_to_plan(
                        plan_path, "PRE-MORTEM",
                        f"Confidence: {pm.confidence}%. "
                        f"Failure modes: {len(pm.failure_modes)}. "
                        f"Mitigations: {len(pm.mitigations)}.",
                    )

                # --- PLANNING ---
                await self._transition(task_id, TaskPhase.PLANNING)
                steps = await self._decomposer.decompose(
                    plan_content, description,
                )

                for step in steps:
                    await task_steps.create_step(
                        self._db,
                        task_id=task_id,
                        step_idx=step["idx"],
                        step_type=step.get("type", "code"),
                        description=step.get("description", ""),
                    )

                # Create worktree if any step is CODE (Amendment #7)
                has_code = any(s.get("type") == "code" for s in steps)
                if has_code:
                    await self._create_worktree(task_id)
                    # Seed task notepad for cross-step knowledge sharing
                    self._seed_notepad(task_id)

                self._append_to_plan(
                    plan_path, "PLANNING",
                    f"Decomposed into {len(steps)} steps: "
                    + ", ".join(s.get("type", "?") for s in steps),
                )

                await self._notify(
                    task_id,
                    f"Proceeding with task: {description} "
                    f"({len(steps)} steps)",
                    "progress",
                )

                step_results = []
                remaining_steps = steps

            # --- EXECUTING ---
            # When recovering from VERIFYING/BLOCKED, remaining_steps
            # is typically empty (all steps completed in prior run).
            # The loop below is a no-op, and we fall through directly
            # to the VERIFYING phase with the recovered step_results.
            await self._transition(task_id, TaskPhase.EXECUTING)

            for step in remaining_steps:
                # Check cancel before each step
                if cancel_event.is_set():
                    await self._transition(task_id, TaskPhase.CANCELLED)
                    return False

                result = await self._step_dispatcher.execute_step(
                    task_id, step, step_results,
                    worktree_path=self._worktree_paths.get(task_id),
                    model_override=model_override,
                    task_description=description,
                    planned_step_count=len(steps),
                )
                step_results.append(result)

                if trace:
                    self._tracer.record_step(trace, result)

                # Checkpoint: save + check pause/cancel
                should_continue = await self._checkpoint(
                    task_id, step["idx"], result,
                )
                if not should_continue:
                    return False

                # Handle blocked step
                if result.status == "blocked":
                    await self._persist_blocker(
                        task_id,
                        result.blocker_description or "Step blocked",
                        TaskPhase.EXECUTING,
                        step_idx=step["idx"],
                        kind=result.block_kind or "question",
                    )
                    return False

                # Handle failed step -- layered recovery
                if result.status == "failed":
                    wt_path = self._worktree_paths.get(task_id)

                    # Layer 1: procedural memory workaround
                    recovered = await self._step_dispatcher.try_workaround(
                        task_id, step, result, step_results,
                        worktree_path=wt_path,
                        model_override=model_override,
                        task_description=description,
                        planned_step_count=len(steps),
                    )
                    if recovered is not None:
                        step_results[-1] = recovered
                        if trace:
                            self._tracer.record_step(trace, recovered)
                        if recovered.status == "blocked":
                            await self._persist_blocker(
                                task_id,
                                recovered.blocker_description or "Blocked during workaround retry",
                                TaskPhase.EXECUTING,
                                step_idx=step["idx"],
                                kind=recovered.block_kind or "question",
                            )
                            return False
                        continue

                    # Layer 2: inline due diligence (quick web+memory)
                    dd_context = await self._step_dispatcher.try_due_diligence(
                        step, result,
                    )
                    if dd_context:
                        dd_retry = await self._step_dispatcher.execute_step(
                            task_id, step, step_results,
                            workaround=dd_context,
                            worktree_path=wt_path,
                            model_override=model_override,
                            task_description=description,
                            planned_step_count=len(steps),
                        )
                        if dd_retry.status == "completed":
                            step_results[-1] = dd_retry
                            if trace:
                                self._tracer.record_step(trace, dd_retry)
                            continue
                        if dd_retry.status == "blocked":
                            await self._persist_blocker(
                                task_id,
                                dd_retry.blocker_description or "Blocked during due diligence retry",
                                TaskPhase.EXECUTING,
                                step_idx=step["idx"],
                                kind=dd_retry.block_kind or "question",
                            )
                            return False

                    # Layer 3: full research session
                    researched, research_result = (
                        await self._step_dispatcher.try_research(
                            task_id, step, result, step_results,
                            due_diligence_results=dd_context,
                            worktree_path=wt_path,
                            model_override=model_override,
                            task_description=description,
                            planned_step_count=len(steps),
                        )
                    )
                    if researched is not None:
                        step_results[-1] = researched
                        if trace:
                            self._tracer.record_step(trace, researched)
                        if researched.status == "blocked":
                            await self._persist_blocker(
                                task_id,
                                researched.blocker_description or "Blocked during research retry",
                                TaskPhase.EXECUTING,
                                step_idx=step["idx"],
                                kind=researched.block_kind or "question",
                            )
                            return False
                        continue

                    # Layer 4: exit gate loop (cap 10 — safety net only)
                    exit_decision = None
                    prior_rejections: list[dict] = []
                    for _gate_cycle in range(10):
                        exit_decision = await self._challenge_failure(
                            task_id, step, result, research_result,
                            prior_rejections,
                        )
                        if exit_decision.get("verdict") == "accept":
                            break
                        # Exit gate rejected — try its suggestion
                        prior_rejections.append(exit_decision)
                        suggested = exit_decision.get("suggested_approach", "")
                        if suggested:
                            retry = await self._step_dispatcher.execute_step(
                                task_id, step, step_results,
                                workaround=suggested,
                                worktree_path=wt_path,
                                model_override=model_override,
                                task_description=description,
                                planned_step_count=len(steps),
                            )
                            if retry.status == "completed":
                                step_results[-1] = retry
                                if trace:
                                    self._tracer.record_step(trace, retry)
                                break
                            if retry.status == "blocked":
                                await self._persist_blocker(
                                    task_id,
                                    retry.blocker_description or "Blocked during exit gate retry",
                                    TaskPhase.EXECUTING,
                                    step_idx=step["idx"],
                                    kind=retry.block_kind or "question",
                                )
                                return False
                            # Update result for next gate cycle so it judges fresh evidence
                            result = retry
                    else:
                        # Hit cap 10 — force accept (safety net)
                        logger.warning(
                            "Exit gate cap reached for task %s step %d",
                            task_id, step["idx"],
                        )

                    if step_results[-1].status == "completed":
                        continue  # one of the gate retries worked

                    # All recovery exhausted. Record challenge + fail.
                    await self._record_challenge(
                        task_id, step, result, research_result, exit_decision,
                    )
                    await self._fail_task(
                        task_id,
                        f"Step {step['idx']} failed: {result.result[:300]}",
                    )
                    return False

            # A task paused right at the exec->verify boundary (all steps already
            # completed) has an empty remaining_steps loop, so the per-step
            # _checkpoint never ran. Honor a pending pause here so a paused task
            # recovered after its last step stays paused instead of delivering
            # without an explicit resume.
            if not await self._honor_pause(task_id, cancel_event):
                return False

            # --- VERIFYING (review loop, Amendment #4) ---
            deliverable = _dispatch.synthesize_deliverable(step_results)

            review_passed = False
            last_verify = None
            for iteration in range(MAX_REVIEW_ITERATIONS):
                await self._transition(task_id, TaskPhase.VERIFYING)
                verify = await self._reviewer.verify_deliverable(
                    deliverable,
                    plan_content,
                    task_type=_dispatch.dominant_step_type(steps),
                    iteration=iteration,
                    worktree_path=self._worktree_paths.get(task_id),
                )
                last_verify = verify

                if trace:
                    self._tracer.record_quality_gate(trace, {
                        "iteration": iteration,
                        "passed": verify.passed,
                        "skipped": verify.skipped_reason,
                        "review_error": verify.review_error,
                        "issues": verify.programmatic_issues,
                    })

                if verify.review_error:
                    await self._persist_blocker(
                        task_id, verify.review_error, TaskPhase.VERIFYING,
                        kind="review_error",
                    )
                    return False

                if verify.passed:
                    review_passed = True
                    break

                # Not last iteration -- create fixup step and re-run
                if iteration < MAX_REVIEW_ITERATIONS - 1:
                    await self._transition(task_id, TaskPhase.EXECUTING)
                    fixup = _dispatch.create_fixup_step(
                        verify, len(steps) + iteration,
                        plan_content=plan_content,
                    )
                    fixup_result = await self._step_dispatcher.execute_step(
                        task_id, fixup, step_results,
                        worktree_path=self._worktree_paths.get(task_id),
                        model_override=model_override,
                        task_description=description,
                        planned_step_count=len(steps),
                    )
                    if fixup_result.status == "blocked":
                        # A fixup has no saved step row, so a resume runs the
                        # review again rather than this step: its card is the
                        # review's (Resume), unless it reported a failure
                        # (step_failed, Cancel only).
                        await self._persist_blocker(
                            task_id,
                            _with_step_output(
                                fixup_result.blocker_description or "Blocked during review fixup",
                                fixup_result,
                            ),
                            TaskPhase.EXECUTING,
                            kind=fixup_result.block_kind or "review_error",
                            step_idx=fixup["idx"],
                        )
                        return False
                    step_results.append(fixup_result)
                    deliverable = _dispatch.synthesize_deliverable(step_results)

            if not review_passed:
                # Amendment #4: escalate after cap
                feedback_parts = []
                if last_verify and last_verify.fresh_eyes_feedback:
                    feedback_parts.append(
                        f"Fresh eyes: {last_verify.fresh_eyes_feedback[:500]}"
                    )
                if last_verify and last_verify.adversarial_feedback:
                    feedback_parts.append(
                        f"Adversarial: {last_verify.adversarial_feedback[:500]}"
                    )
                escalation = (
                    f"Review failed after {MAX_REVIEW_ITERATIONS} iterations.\n"
                    + "\n".join(feedback_parts)
                )
                self._append_to_plan(
                    plan_path, "VERIFYING",
                    f"BLOCKED after {MAX_REVIEW_ITERATIONS} iterations.",
                )
                await self._persist_blocker(
                    task_id, escalation, TaskPhase.VERIFYING, kind="gate",
                )
                return False

            self._append_to_plan(
                plan_path, "VERIFYING",
                f"Verification passed (iteration {iteration}).",
            )

            # --- PRE-SYNTHESIS GUARD: all steps must be completed ---
            incomplete = await task_steps.get_incomplete_steps(
                self._db, task_id,
            )
            if incomplete:
                descs = [
                    f"step {s['step_idx']} ({s['status']}): "
                    f"{s.get('description', '')[:80]}"
                    for s in incomplete
                ]
                blocker_msg = (
                    f"{len(incomplete)} step(s) not completed:\n"
                    + "\n".join(descs)
                )
                logger.warning(
                    "Task %s blocked: incomplete steps detected "
                    "before synthesis: %s",
                    task_id, blocker_msg,
                )
                self._append_to_plan(
                    plan_path, "GUARD",
                    f"BLOCKED: {len(incomplete)} incomplete step(s).",
                )
                await self._persist_blocker(
                    task_id, blocker_msg, TaskPhase.VERIFYING, kind="gate",
                )
                return False

            # --- SYNTHESIZING ---
            await self._transition(task_id, TaskPhase.SYNTHESIZING)
            await self._set_output(task_id, "deliverable", deliverable)

            # --- DELIVERING ---
            await self._transition(task_id, TaskPhase.DELIVERING)
            await self._deliver(
                task_id, deliverable, steps, step_results, is_deliverable,
            )

            # --- RETROSPECTIVE ---
            await self._transition(task_id, TaskPhase.RETROSPECTIVE)

            # Promote task notepad to memory (before worktree cleanup)
            await self._promote_notepad(task_id, description)

            if trace and self._tracer:
                try:
                    retro_id = await self._tracer.finalize(trace)
                    if retro_id:
                        await self._set_output(task_id, "retrospective_id", retro_id)
                except Exception:
                    logger.error(
                        "Retrospective failed for task %s (non-blocking)",
                        task_id, exc_info=True,
                    )

            # --- COMPLETED ---
            await self._transition(task_id, TaskPhase.COMPLETED)
            # WS-2 P1b: first live T1 emit on the outcome bus (record_outcome
            # is itself fire-and-forget — never raises; the harvester's
            # sources are ego/outreach/surplus, so 'autonomy' cannot collide
            # on the idempotent unique key).
            await record_outcome(
                self._db,
                source="autonomy",
                ref_type="task",
                ref_id=task_id,
                signal_type=SignalType.EXECUTION_OUTCOME,
                signal_tier=1,
                polarity="positive",
                value=1.0,
            )
            self._append_to_plan(
                plan_path, "COMPLETED",
                f"Task completed. {len(step_results)} steps executed.",
            )
            await self._notify(
                task_id, f"Task completed: {description}", "success",
                voice_text="Task completed successfully.",
            )
            return True

        except asyncio.CancelledError:
            with contextlib.suppress(InvalidTransitionError):
                await self._transition(task_id, TaskPhase.CANCELLED)
            return False
        except TaskCancelledInStoreError:
            logger.info("Task %s was cancelled while its run started; stopped", task_id)
            return False
        except InvalidTransitionError:
            logger.error(
                "Task %s hit invalid state transition (internal bug)",
                task_id, exc_info=True,
            )
            return False
        except _worktree.StaleWorktreeError as exc:
            # Not a bug: a previous run left work git would not remove. Record
            # the reason on the task instead of "Unexpected error".
            logger.warning("Task %s cannot create its worktree: %s", task_id, exc)
            with contextlib.suppress(InvalidTransitionError):
                await self._fail_task(task_id, str(exc))
            return False
        except Exception:
            logger.error(
                "Task %s failed with unhandled exception",
                task_id, exc_info=True,
            )
            with contextlib.suppress(InvalidTransitionError):
                await self._fail_task(task_id, "Unexpected error")
            return False
        finally:
            await self._cleanup_worktree(task_id)
            self._active_tasks.pop(task_id, None)
            self._cancel_events.pop(task_id, None)
            self._pause_events.pop(task_id, None)

    # =================================================================
    # State machine (Amendment #10)
    # =================================================================

    async def _emit_claim_lost(self, task_id: str, phase: str) -> None:
        """Emit an observability event when a dispatch is refused (lost claim
        or non-dispatchable phase). Should be rare; a spike signals races."""
        if not self._event_bus:
            return
        from genesis.observability.types import Severity, Subsystem
        with contextlib.suppress(Exception):
            await self._event_bus.emit(
                Subsystem.AUTONOMY,
                Severity.INFO,
                "task.dispatch_claim_lost",
                f"Task {task_id[:8]}: dispatch refused in phase {phase}",
                task_id=task_id,
                phase=phase,
            )

    async def _transition(self, task_id: str, to_phase: TaskPhase) -> None:
        """Validate and apply a state transition. Emits event."""
        from genesis.db.crud import task_states

        current = self._active_tasks.get(task_id, TaskPhase.PENDING)
        validate_transition(current, to_phase)

        now = datetime.now(UTC).isoformat()
        if to_phase is TaskPhase.CANCELLED:
            await task_states.update(
                self._db, task_id, current_phase=to_phase.value, updated_at=now,
            )
        elif not await task_states.set_phase_unless_cancelled(
            self._db, task_id, to_phase.value, now,
        ):
            row = await task_states.get_by_id(self._db, task_id)
            if row is not None and row.get("current_phase") == TaskPhase.CANCELLED.value:
                # A cancel written outside this run (cancel_blocked) landed
                # after the run read the task: it stands, and the run stops.
                self._active_tasks[task_id] = TaskPhase.CANCELLED
                raise TaskCancelledInStoreError(
                    f"Task {task_id} was cancelled; refusing {current.value} -> "
                    f"{to_phase.value}",
                )
        self._active_tasks[task_id] = to_phase

        if self._event_bus:
            from genesis.observability.types import Severity, Subsystem
            await self._event_bus.emit(
                Subsystem.AUTONOMY,
                Severity.INFO,
                "task.phase_changed",
                f"Task {task_id[:8]}: {current.value} -> {to_phase.value}",
                task_id=task_id,
                from_phase=current.value,
                to_phase=to_phase.value,
            )

        logger.info("Task %s: %s -> %s", task_id, current.value, to_phase.value)

    async def _fail_task(self, task_id: str, reason: str) -> None:
        """Transition to FAILED and notify."""
        current = self._active_tasks.get(task_id, TaskPhase.PENDING)
        if current in (TaskPhase.COMPLETED, TaskPhase.FAILED, TaskPhase.CANCELLED):
            return

        with contextlib.suppress(InvalidTransitionError):
            await self._transition(task_id, TaskPhase.FAILED)

        # WS-2 P1b: negative T1 emit. The terminal-state guard above plus the
        # bus's idempotent unique key make the known double-invoke path
        # (direct call + unhandled-exception handler) a safe no-op.
        await record_outcome(
            self._db,
            source="autonomy",
            ref_type="task",
            ref_id=task_id,
            signal_type=SignalType.EXECUTION_OUTCOME,
            signal_tier=1,
            polarity="negative",
            value=0.0,
            reason=reason,
        )

        from genesis.db.crud import task_states
        await task_states.update(
            self._db, task_id, blockers=reason,
        )
        await self._notify(
            task_id, f"Task failed: {reason}", "alert",
            voice_text="A task failed — details are in Telegram.",
        )

    # =================================================================
    # Exit gate + challenge recording
    # =================================================================

    async def _challenge_failure(
        self,
        task_id: str,
        step: dict,
        result: StepResult,
        research_result: Any,
        prior_rejections: list[dict],
    ) -> dict:
        """Adversarial exit gate — challenges the failure before accepting it."""
        if not self._router:
            # No router → can't run exit gate → accept by default
            return {"verdict": "accept", "confirmed_blockers": ["No exit gate available"]}

        from pathlib import Path as _Path

        prompt_path = _Path(__file__).resolve().parent / "prompts" / "exit_gate.md"
        try:
            template = prompt_path.read_text()
        except FileNotFoundError:
            return {"verdict": "accept", "confirmed_blockers": ["Exit gate prompt missing"]}

        desc = step.get("description", step.get("title", "unknown step"))
        research_conclusion = ""
        concrete_blockers_text = "None identified"
        if research_result:
            research_conclusion = research_result.clues or "No clues found"
            if research_result.concrete_blockers:
                concrete_blockers_text = "\n".join(
                    f"- {b}" for b in research_result.concrete_blockers
                )

        rejections_text = "None (first attempt)"
        if prior_rejections:
            rejections_text = "\n".join(
                f"- Attempt {i+1}: {r.get('reason', '?')}"
                for i, r in enumerate(prior_rejections)
            )

        prompt = (
            template
            .replace("{{step_description}}", desc)
            .replace("{{error_text}}", result.result[:2000])
            .replace("{{research_conclusion}}", research_conclusion)
            .replace("{{concrete_blockers}}", concrete_blockers_text)
            .replace("{{prior_rejections}}", rejections_text)
        )

        try:
            llm_result = await self._router.route_call(
                "failure_exit_gate",
                [{"role": "user", "content": prompt}],
            )
            text = (llm_result.content if hasattr(llm_result, "content") else str(llm_result)) or ""
            # Parse JSON from response
            parsed = self._parse_gate_response(text)
            if parsed:
                return parsed
        except Exception:
            logger.exception("Exit gate LLM call failed for task %s", task_id)

        # On failure, default to accept (don't infinite loop)
        return {"verdict": "accept", "confirmed_blockers": ["Exit gate call failed"]}

    @staticmethod
    def _parse_gate_response(text: str) -> dict | None:
        """Extract JSON verdict from exit gate response."""
        import re

        json_block = re.search(r"```json\s*\n(.*?)\n\s*```", text, re.DOTALL)
        if json_block:
            try:
                parsed = json.loads(json_block.group(1))
                if "verdict" in parsed:
                    return parsed
            except json.JSONDecodeError:
                pass

        # Try bare JSON object
        for i in range(len(text) - 1, -1, -1):
            if text[i] == "}":
                depth = 0
                for j in range(i, -1, -1):
                    if text[j] == "}":
                        depth += 1
                    elif text[j] == "{":
                        depth -= 1
                    if depth == 0:
                        try:
                            parsed = json.loads(text[j : i + 1])
                            if "verdict" in parsed:
                                return parsed
                        except json.JSONDecodeError:
                            break
                break
        return None

    async def _record_challenge(
        self,
        task_id: str,
        step: dict,
        result: StepResult,
        research_result: Any,
        exit_decision: dict | None,
    ) -> None:
        """Record a permanent execution_challenge observation + follow-up."""
        desc = step.get("description", step.get("title", "unknown step"))

        # Build challenge content
        blockers = []
        clues = None
        what_needs_to_change = None
        if research_result:
            blockers = research_result.concrete_blockers or []
            clues = research_result.clues
        if exit_decision and exit_decision.get("verdict") == "accept":
            what_needs_to_change = exit_decision.get("what_needs_to_change")
            confirmed = exit_decision.get("confirmed_blockers", [])
            if confirmed:
                blockers = confirmed

        content = json.dumps({
            "task_id": task_id,
            "step_description": desc,
            "error": result.result[:1000],
            "concrete_blockers": blockers,
            "clues": clues,
            "what_needs_to_change": what_needs_to_change,
            "research_session_id": getattr(research_result, "session_id", None),
        })

        # Create permanent observation
        try:
            import uuid

            from genesis.db.crud import observations

            await observations.create(
                self._db,
                id=str(uuid.uuid4()),
                source="task_executor",
                type="execution_challenge",
                content=content,
                priority="high",
                created_at=datetime.now(UTC).isoformat(),
            )
            logger.info(
                "Recorded execution_challenge observation for task %s step %s",
                task_id, step.get("idx", "?"),
            )
        except Exception:
            logger.exception("Failed to record execution challenge observation")

        # Create follow-up for ego evaluation
        try:
            from genesis.db.crud import follow_ups

            await follow_ups.create(
                self._db,
                content=f"Execution challenge: step '{desc}' failed after deep research. "
                f"Blockers: {', '.join(blockers) if blockers else 'unknown'}",
                source="task_executor",
                strategy="ego_judgment",
                reason=content,
                domain="internal",
                # The research CC session that hit this challenge — already in
                # scope (recorded into the blocker payload above) and dropped
                # here until now. Deterministic pass-through, never a guess;
                # absent -> honest NULL.
                source_session=(
                    getattr(research_result, "session_id", None) if research_result else None
                ),
            )
        except Exception:
            logger.exception("Failed to create challenge follow-up")

    # =================================================================
    # Blocker persistence (Amendment #1)
    # =================================================================

    async def _persist_blocker(
        self,
        task_id: str,
        description: str,
        resume_phase: TaskPhase,
        *,
        kind: str,
        step_idx: int | None = None,
    ) -> None:
        """Persist blocked state to DB BEFORE sending the owner's card.

        This ordering is critical: if the process crashes between
        DB write and notification, the dispatcher's scan makes the card on
        its next cycle or at boot (``task_unblock.ensure_card``). The reverse
        (notify then crash before DB write) would lose the blocker state
        entirely.

        ``kind`` picks the card's choices (``task_unblock.choices_for``):
        ``question`` (a step reported blocked), ``step_failed`` (a step's
        session reported failed), ``review_error`` (the verify-phase reviewer
        errored, or a review fixup blocked: either way a resume runs the review
        again) or ``gate`` (a quality gate failed).
        """
        from genesis.db.crud import task_states

        blocker_json = json.dumps({
            "description": description,
            "resume_phase": resume_phase.value,
            "step_idx": step_idx,
            "blocked_at": datetime.now(UTC).isoformat(),
            "kind": kind,
        })

        # 1. Persist to DB first
        await task_states.update(self._db, task_id, blockers=blocker_json)

        # 2. Transition to BLOCKED
        try:
            await self._transition(task_id, TaskPhase.BLOCKED)
        except TaskCancelledInStoreError:
            logger.info("Task %s was cancelled while it ran; not blocking it", task_id)
        except InvalidTransitionError:
            pass

        # 3. THEN send the card (it carries the spoken line). A failure here
        # never undoes the block: the dispatcher's scan retries the card.
        if not self._outreach:
            logger.debug("No outreach pipeline, no card for blocked task %s", task_id)
            return
        from genesis.autonomy import task_unblock

        try:
            task_row = await task_states.get_by_id(self._db, task_id)
            if task_row is not None:
                await task_unblock.ensure_card(
                    self._db, self._outreach, task_row, executor=self,
                )
        except Exception:
            logger.error(
                "Failed to send the card for blocked task %s; the dispatcher "
                "retries it", task_id, exc_info=True,
            )

    # =================================================================
    # Checkpoint (Amendment #13: global pause)
    # =================================================================

    async def _honor_pause(
        self, task_id: str, cancel: asyncio.Event | None,
    ) -> bool:
        """If a global or per-task pause is active, transition to PAUSED,
        release the exec semaphore, and wait for resume (or cancel).

        Returns ``False`` if the task was cancelled while paused, ``True``
        otherwise (including when no pause is active — a no-op). Callers must
        ``return False`` on a False result. Shared by the per-step checkpoint
        and the pre-verify gate, so a task paused with no remaining steps still
        stays paused across a restart instead of delivering without a resume.
        """
        should_pause = (
            (self._runtime and getattr(self._runtime, "paused", False))
            or task_id in self._paused_tasks
        )
        if not should_pause:
            return True

        await self._transition(task_id, TaskPhase.PAUSED)

        # Release execution semaphore so another task can run
        if self._exec_semaphore:
            self._exec_semaphore.release()
            self._semaphore_released.add(task_id)

        pause_event = asyncio.Event()
        self._pause_events[task_id] = pause_event

        # Wait for resume OR cancel
        while not pause_event.is_set():
            if cancel and cancel.is_set():
                with contextlib.suppress(InvalidTransitionError):
                    await self._transition(task_id, TaskPhase.CANCELLED)
                # semaphore_released stays set — dispatcher skips release
                # in _guarded_execute finally block
                return False
            await asyncio.sleep(0.1)

        # Reacquire semaphore before resuming
        if self._exec_semaphore:
            await self._exec_semaphore.acquire()
            self._semaphore_released.discard(task_id)

        self._paused_tasks.discard(task_id)
        await self._transition(task_id, TaskPhase.EXECUTING)
        return True

    async def _checkpoint(
        self,
        task_id: str,
        step_idx: int,
        result: StepResult,
    ) -> bool:
        """Save progress and check for cancel/pause.

        Returns ``True`` to continue, ``False`` to stop.
        """
        # Check cancellation
        cancel = self._cancel_events.get(task_id)
        if cancel and cancel.is_set():
            await self._transition(task_id, TaskPhase.CANCELLED)
            return False

        # Amendment #13: global pause check + per-task pause
        if not await self._honor_pause(task_id, cancel):
            return False

        # Emit progress event
        if self._event_bus:
            from genesis.observability.types import Severity, Subsystem
            await self._event_bus.emit(
                Subsystem.AUTONOMY,
                Severity.INFO,
                "task.step_completed",
                f"Task {task_id[:8]} step {step_idx}: {result.status}",
                task_id=task_id,
                step_idx=step_idx,
                status=result.status,
            )

        return True

    # =================================================================
    # Worktree management (Amendment #7)
    # =================================================================

    async def _create_worktree(self, task_id: str) -> Path:
        """Create a git worktree for code task isolation."""
        await _worktree.assert_fresh_task(task_id, _REPO_ROOT, _WORKTREE_BASE)
        base = await self._resolve_and_record_base(task_id)
        wt_path = await _worktree.create_worktree(
            task_id, _REPO_ROOT, _WORKTREE_BASE, base=base,
        )
        await self._set_output(task_id, "worktree_path", str(wt_path))
        self._worktree_paths[task_id] = wt_path
        return wt_path

    async def _resolve_and_record_base(self, task_id: str) -> _worktree.BaseRef | None:
        """Resolve the remote default branch once per worktree creation.

        Its commit is the cut point and the scope gate's diff base, and its
        name is the PR base, so the three cannot disagree. Unresolved (None)
        keeps the previous behaviour for all three. Both outputs are written
        either way: an empty value clears one left by an earlier creation of
        this task, which a restart would otherwise read back."""
        base = await _worktree.resolve_base(_REPO_ROOT)
        self._bases[task_id] = base
        await self._set_output(task_id, "base_branch", base.name if base else "")
        await self._set_output(task_id, "base_sha", base.sha if base else "")
        if base is None:
            logger.warning(
                "origin/HEAD unresolved for task %s; cutting from HEAD and "
                "comparing against local main, as before", task_id,
            )
        return base

    async def _base_for(self, task_id: str) -> _worktree.BaseRef | None:
        """The base recorded for this task: in memory, else from the persisted
        outputs (a restart), else None. Both halves are required."""
        if task_id in self._bases:
            return self._bases[task_id]
        from genesis.db.crud import task_states

        task = await task_states.get_by_id(self._db, task_id)
        raw = (task or {}).get("outputs") or ""
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError, TypeError):
            return None
        if not isinstance(parsed, dict):
            return None
        name, sha = parsed.get("base_branch"), parsed.get("base_sha")
        if isinstance(name, str) and name and isinstance(sha, str) and sha:
            return _worktree.BaseRef(name=name, sha=sha)
        return None

    async def _recover_worktree(
        self, task_id: str, task: dict,
    ) -> bool:
        """Recover a worktree from persisted state.

        Returns True if a valid worktree was found or recreated.
        Falls back to False so the caller can create a fresh one.
        """
        raw_outputs = task.get("outputs") or ""
        try:
            parsed = json.loads(raw_outputs)
            wt_path_str = (
                parsed.get("worktree_path")
                if isinstance(parsed, dict)
                else None
            )
        except (json.JSONDecodeError, ValueError):
            wt_path_str = None

        if not wt_path_str:
            return False

        wt_path = Path(wt_path_str)
        if await _worktree.is_registered_worktree(wt_path, _REPO_ROOT):
            self._worktree_paths[task_id] = wt_path
            logger.info(
                "Recovered existing worktree at %s for task %s",
                wt_path, task_id,
            )
            return True

        # Worktree gone but branch might still exist — recreate
        try:
            wt_path = await self._create_worktree(task_id)
            logger.info(
                "Recreated worktree at %s for task %s after missing saved path",
                wt_path, task_id,
            )
            return True
        except _worktree.StaleWorktreeError:
            raise
        except RuntimeError:
            logger.warning(
                "Worktree recovery failed for task %s", task_id,
            )
            return False

    _NOTEPAD_SKELETON = (
        "# Task Notepad\n\n"
        "Record learnings, decisions, and issues as you work.\n"
        "Each step should READ this file first and APPEND before finishing.\n\n"
        "## Learnings\n\n"
        "## Decisions\n\n"
        "## Issues\n"
    )

    def _seed_notepad(self, task_id: str) -> None:
        """Seed TASK_NOTEPAD.md only when no entry already exists."""
        wt_path = self._worktree_paths.get(task_id)
        if not wt_path:
            return
        notepad = Path(wt_path) / "TASK_NOTEPAD.md"
        try:
            with notepad.open("x", encoding="utf-8") as stream:
                stream.write(self._NOTEPAD_SKELETON)
        except FileExistsError:
            return
        except OSError:
            logger.debug("Failed to seed notepad for task %s", task_id)

    async def _promote_notepad(
        self, task_id: str, description: str,
    ) -> None:
        """Read notepad from worktree and store to memory if non-trivial."""
        wt_path = self._worktree_paths.get(task_id)
        if not wt_path:
            return
        notepad = Path(wt_path) / "TASK_NOTEPAD.md"
        try:
            content = notepad.read_text(encoding="utf-8")
        except OSError:
            return
        # Check if any section has real content (not just the skeleton headings).
        # Steps insert content under ## Learnings / ## Decisions / ## Issues,
        # so a contiguous skeleton replace won't work — check per-section.
        import re
        sections = re.split(r"^## ", content, flags=re.MULTILINE)
        has_content = False
        added_parts: list[str] = []
        for section in sections[1:]:  # skip preamble before first ##
            lines = section.split("\n", 1)
            if len(lines) < 2:
                continue
            body = lines[1].strip()
            if body:
                has_content = True
                added_parts.append(f"## {section.strip()}")
        if not has_content:
            return  # Nothing substantive was added
        added = "\n\n".join(added_parts)
        # Resolve memory store from runtime (same pattern as surplus)
        store = None
        try:
            from genesis.runtime import GenesisRuntime
            rt = GenesisRuntime.instance()
            store = rt._memory_store
        except Exception:
            pass
        if store is None:
            logger.debug("No MemoryStore for notepad promotion (task %s)", task_id)
            return
        try:
            await store.store(
                content=f"Task notepad for: {description}\n\n{added}",
                source="task_executor",
                memory_type="episodic",
                tags=["task_notepad", "synthesis"],
                wing="autonomy",
                room="tasks",
                source_subsystem="autonomy",
            )
            logger.info(
                "Task %s notepad promoted to memory (%d chars)",
                task_id, len(added),
            )
        except Exception:
            logger.debug(
                "Notepad promotion failed for task %s (non-blocking)",
                task_id, exc_info=True,
            )

    async def _cleanup_worktree(self, task_id: str) -> None:
        """Release in-memory ownership without clearing the retained checkout's locator."""
        self._bases.pop(task_id, None)
        wt_path = self._worktree_paths.pop(task_id, None)
        if wt_path is None:
            return
        await _worktree.cleanup_worktree(wt_path, _REPO_ROOT)

    # =================================================================
    # Notification
    # =================================================================

    async def _notify(
        self,
        task_id: str,
        message: str,
        kind: str,
        *,
        voice_text: str | None = None,
    ) -> None:
        """Send a task notification via the outreach pipeline.

        Task notifications are machine-generated FACTS, so they are delivered
        ``verbatim`` — the LLM drafter is never in the path and cannot rewrite
        or fabricate them. ``kind`` selects the outreach category and the voice
        signal_type:

        - ``progress`` — routine progress; Telegram only, never spoken.
        - ``success``  — completion / result; spoken (attention-worthy).
        - ``alert``    — a problem needing attention; spoken.
        - ``blocked``  — highest-priority block; spoken (BLOCKER category).

        ``voice_text`` is a short, factual TL;DR spoken aloud in place of the
        full ``message`` (so file paths, branch names, and commands are never
        read out). Pass None for notifications that must stay silent.
        """
        if not self._outreach:
            logger.debug("No outreach pipeline, skipping: %s", message)
            return

        from genesis.outreach.types import OutreachCategory, OutreachRequest

        # kind -> (category-is-blocker, voice signal_type, salience). category
        # is preserved from the pre-refactor mapping (blocker vs alert) so
        # governance/threshold/routing behavior is unchanged; the new levers
        # (verbatim + signal_type + voice_text) are orthogonal to it.
        kinds = {
            "progress": (False, "task_progress", 0.5),
            "success": (False, "task_complete", 0.5),
            "alert": (False, "task_alert", 0.5),
            "blocked": (True, "task_alert", 0.9),
        }
        is_blocker, signal_type, salience = kinds.get(kind, kinds["alert"])
        cat = OutreachCategory.BLOCKER if is_blocker else OutreachCategory.ALERT

        request = OutreachRequest(
            category=cat,
            topic=f"Task {task_id[:8]}",
            context=message,
            salience_score=salience,
            # Machine fact: deliver exactly, never LLM-drafted.
            verbatim=True,
            # signal_type is the voice-menu key (voice_alert_ids ->
            # OutreachPipeline._should_voice). Only task_complete / task_alert
            # are on the allowlist; task_progress is Telegram-only. source_id
            # identifies the task in outreach history.
            signal_type=signal_type,
            source_id=f"task:{task_id}",
            # Short spoken TL;DR (no tokens/paths aloud); None → not spoken.
            voice_text=voice_text,
        )

        try:
            await self._outreach.submit(request)
        except Exception:
            logger.error(
                "Failed to send notification for task %s",
                task_id, exc_info=True,
            )

    # =================================================================
    # Delivery
    # =================================================================

    async def _deliver(
        self,
        task_id: str,
        deliverable: str,
        steps: list[dict],
        step_results: list[StepResult],
        is_deliverable: bool = False,
    ) -> None:
        """Deliver task output.

        Deliverable-frame tasks (``is_deliverable``, derived from the plan's
        ``## Deliverable Frame``) hand the user the rendered file + the skill's
        Gate-2 verdict. Code tasks push a branch. v2.0 delivery is a
        notification with the file path/summary; the real Telegram file
        attachment + a blocking sign-off gate are fast-follows.

        ``is_deliverable`` is passed by the caller (computed from plan_content)
        rather than sniffed from ``steps`` here, because on the resume path the
        reconstructed step dicts have no ``skills`` key.
        """
        if is_deliverable:
            await self._deliver_artifact(task_id, step_results)
            return

        has_code = any(s.get("type") == "code" for s in steps)
        wt_path = self._worktree_paths.get(task_id)

        if has_code and wt_path:
            # Build-lane tasks pass the diff allowlist gate before anything
            # leaves the worktree. Blocked (or any git failure computing the
            # diff) => parked: no push, no PR. User tasks are untouched.
            is_build_lane = await self._task_source(task_id) == "build_lane"
            if is_build_lane:
                gate_result = await self._run_scope_gate(task_id, wt_path)
                if not gate_result.allowed:
                    return

            branch = f"task/{task_id[:8]}"
            pushed = False
            try:
                rc, push_err = await _run_git_push(wt_path, branch)
                if rc != 0:
                    logger.warning(
                        "Branch push failed for task %s: %s", task_id, push_err,
                    )
                else:
                    logger.info("Pushed branch %s for task %s", branch, task_id)
                    await self._set_output(task_id, "branch", branch)
                    pushed = True
            except Exception:
                logger.error(
                    "Delivery failed for task %s", task_id, exc_info=True,
                )

            if is_build_lane and pushed:
                await self._open_build_pr(task_id, wt_path, branch)

    async def _open_build_pr(
        self, task_id: str, wt_path: Path, branch: str
    ) -> None:
        """Open the draft PR for a pushed build-lane branch.

        Non-fatal on failure: the branch is already delivered, so an error
        degrades to "open the PR manually" — recorded on the task and
        surfaced in the notification either way.
        """
        from genesis.autonomy.executor.pr_open import (
            build_pr_body,
            build_pr_title,
            open_draft_pr,
        )
        from genesis.db.crud import task_states

        description = ""
        plan_path = ""
        scope_gate_json = ""
        try:
            task = await task_states.get_by_id(self._db, task_id)
            if task:
                description = task.get("description") or ""
                raw = task.get("outputs") or ""
                try:
                    outputs = json.loads(raw)
                    if isinstance(outputs, dict):
                        plan_path = str(outputs.get("plan_path", ""))
                        scope_gate_json = str(outputs.get("scope_gate", ""))
                except (json.JSONDecodeError, ValueError):
                    plan_path = raw
        except Exception:
            logger.error(
                "Could not load task %s context for PR body", task_id,
                exc_info=True,
            )

        try:
            result = await open_draft_pr(
                worktree_path=wt_path,
                branch=branch,
                # The branch the scope gate diffed against, so the PR carries
                # exactly what the gate evaluated.
                base=(b.name if (b := await self._base_for(task_id)) else "main"),
                title=build_pr_title(description or f"build task {task_id}"),
                body=build_pr_body(
                    task_id=task_id,
                    plan_path=plan_path,
                    scope_gate_json=scope_gate_json,
                ),
            )
        except Exception:
            logger.error(
                "Draft PR open crashed for task %s", task_id, exc_info=True,
            )
            await self._set_output(task_id, "pr_error", "pr_open crashed (see logs)")
            return

        if result.ok and result.pr_url:
            await self._set_output(task_id, "pr_url", result.pr_url)
            await self._notify(
                task_id,
                f"Build delivered: draft PR {result.pr_url} (branch {branch}). "
                "Review and merge when ready.",
                "success",
                voice_text="Build finished — a draft pull request is ready for review.",
            )
        else:
            await self._set_output(
                task_id, "pr_error", result.error or "unknown pr_open failure",
            )
            await self._notify(
                task_id,
                f"Build branch {branch} pushed, but draft PR creation failed: "
                f"{result.error or 'unknown'}. Open the PR manually.",
                "alert",
                voice_text="A build finished, but the pull request didn't open automatically.",
            )

    async def _task_source(self, task_id: str) -> str:
        """Dispatch provenance of a task ('user' when unknown/absent).

        Tolerates DBs without the ``source`` column (pre-0048): missing
        column or row degrades to 'user', which keeps delivery behavior
        byte-identical for everything except explicit build-lane rows.
        """
        from genesis.db.crud import task_states

        try:
            task = await task_states.get_by_id(self._db, task_id)
        except Exception:
            logger.error(
                "Could not read task %s for source check — treating as 'user'",
                task_id, exc_info=True,
            )
            return "user"
        if not task:
            return "user"
        return str(task.get("source") or "user")

    async def _run_scope_gate(self, task_id: str, wt_path: Path) -> ScopeGateResult:
        """Run the build-lane diff allowlist gate. Fail-closed throughout.

        Blocked outcomes record ``scope_gate`` (verdict JSON) and
        ``scope_blocked`` outputs on the task and notify the user; the
        caller must then STOP delivery (no push, no PR).
        """
        from genesis.autonomy.executor.scope_gate import (
            ScopeGateResult,
            evaluate_raw_diff,
        )

        async def _git(*args: str) -> tuple[int, str]:
            proc = await asyncio.create_subprocess_exec(
                "git", *args,
                cwd=str(wt_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            # A stuck git lock (aborted prior op, corrupted index) would
            # otherwise wedge the delivery path — and its semaphore —
            # permanently, with no external watchdog. 60s is generous for
            # local status/merge-base/diff; timeout degrades to a gate
            # failure (fail-closed), never a wedge.
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=60.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                return 128, f"git {args[0]} timed out after 60s"
            return proc.returncode or 0, (out or err).decode(errors="replace")

        try:
            # 1. Dirty tree = a step forgot to commit; the diff below would
            #    silently exclude that work, so treat it as a gate failure.
            rc, status_out = await _git("status", "--porcelain")
            if rc != 0:
                result = ScopeGateResult(
                    allowed=False, reason=f"git status failed: {status_out[:200]}",
                )
            elif status_out.strip():
                result = ScopeGateResult(
                    allowed=False,
                    reason="dirty worktree — uncommitted changes at delivery",
                    blocked_paths=status_out.strip().splitlines()[:20],
                )
            else:
                # 2. Committed diff vs the branch point: the commit the task
                #    branch was cut from, recorded at the cut, so the gate sees
                #    exactly the task's own commits. A commit, not a ref: a ref
                #    can be moved from inside the task's worktree (refs are
                #    shared), which would narrow this diff. A task with no
                #    recorded base (resolution failed, or it predates this)
                #    keeps the previous comparison against local `main`.
                recorded = await self._base_for(task_id)
                base_ref = recorded.sha if recorded else "main"
                rc, base = await _git("merge-base", "HEAD", base_ref)
                if rc != 0:
                    result = ScopeGateResult(
                        allowed=False, reason=f"merge-base failed: {base[:200]}",
                    )
                else:
                    # --raw (not --name-only): exposes destination file modes
                    # so symlink additions are visible and blockable.
                    rc, raw = await _git(
                        "diff", "--raw", base.strip(), "HEAD",
                    )
                    if rc != 0:
                        result = ScopeGateResult(
                            allowed=False, reason=f"git diff failed: {raw[:200]}",
                        )
                    else:
                        result = evaluate_raw_diff(raw.splitlines())
        except Exception as exc:
            logger.error(
                "Scope gate errored for task %s — failing closed",
                task_id, exc_info=True,
            )
            result = ScopeGateResult(
                allowed=False, reason=f"scope gate error: {type(exc).__name__}",
            )

        await self._set_output(task_id, "scope_gate", result.to_json())
        if result.allowed:
            logger.info(
                "Scope gate PASSED for task %s (%d paths)",
                task_id, result.checked_paths,
            )
        else:
            await self._set_output(task_id, "scope_blocked", result.reason)
            logger.warning(
                "Scope gate BLOCKED task %s: %s — %s",
                task_id, result.reason, result.blocked_paths[:10],
            )
            await self._notify(
                task_id,
                (
                    f"Build parked by scope gate: {result.reason}. "
                    f"Blocked paths: {', '.join(result.blocked_paths[:5]) or 'n/a'}. "
                    "Nothing was pushed — widening build scope is a human decision."
                ),
                "alert",
                voice_text="A build was parked by the safety gate.",
            )
        return result

    async def _deliver_artifact(
        self, task_id: str, step_results: list[StepResult]
    ) -> None:
        """Hand a finished deliverable to the user (v2 autonomous mode).

        The deliverable-builder step renders the document and runs its own
        Gate-2; here we surface the verified file. v2.0 sends the path + verdict
        via the normal notification channel — the real Telegram file attachment
        and a blocking sign-off gate are fast-follows. Fail-open: a delivery
        problem must not crash the task at the finish line.
        """
        try:
            rendered, qa = _dispatch.select_deliverable_artifacts(step_results)
        except Exception:
            logger.error(
                "Artifact selection failed for task %s", task_id, exc_info=True,
            )
            rendered, qa = [], []

        if not rendered:
            logger.warning(
                "Deliverable task %s produced no rendered artifact", task_id,
            )
            await self._notify(
                task_id,
                "Deliverable task finished, but no rendered file was found — "
                "check the task output.",
                "alert",
                voice_text="A deliverable task finished but produced no file.",
            )
            return

        primary = rendered[0]
        await self._set_output(task_id, "deliverable_file", primary)
        if qa:
            await self._set_output(task_id, "deliverable_qa", qa[0])

        others = (
            f"\nAlso produced: {', '.join(rendered[1:])}"
            if len(rendered) > 1 else ""
        )
        qa_line = f"\nGate-2 summary: {qa[0]}" if qa else ""
        await self._notify(
            task_id,
            f"Deliverable ready and Gate-2 verified:\n{primary}{others}{qa_line}\n"
            "Review it and reply if you want changes.",
            "success",
            voice_text="A deliverable is ready for review.",
        )

    # =================================================================
    # Public API
    # =================================================================

    def cancel_task(self, task_id: str) -> bool:
        """Signal cancellation. Takes effect at next checkpoint."""
        event = self._cancel_events.get(task_id)
        if event is None:
            return False
        event.set()
        return True

    async def cancel_blocked(
        self,
        task_id: str,
        *,
        while_pending: str | None = None,
        blocked_at: str | None = None,
    ) -> bool:
        """Cancel a BLOCKED task that has no run in this process.

        ``cancel_task`` only signals a running task, and a blocked task has
        none, so this is the cancel for one: the owner's card, and the
        dashboard and MCP cancel when ``cancel_task`` finds no run. Refused
        while the task is in ``_active_tasks`` (a resume in flight, or the
        run that blocked it still sending its card: ``has_run``); the write
        itself is guarded on the phase still being ``blocked`` and, with
        ``while_pending`` and ``blocked_at``, on that card's request still
        being pending and the task still being blocked on that card's block.
        """
        from genesis.db.crud import task_states

        if task_id in self._active_tasks:
            return False
        if not await task_states.cancel_if_blocked(
            self._db, task_id, datetime.now(UTC).isoformat(),
            while_pending=while_pending, blocked_at=blocked_at,
        ):
            return False
        if self._event_bus:
            from genesis.observability.types import Severity, Subsystem

            with contextlib.suppress(Exception):
                await self._event_bus.emit(
                    Subsystem.AUTONOMY,
                    Severity.INFO,
                    "task.phase_changed",
                    f"Task {task_id[:8]}: blocked -> cancelled",
                    task_id=task_id,
                    from_phase=TaskPhase.BLOCKED.value,
                    to_phase=TaskPhase.CANCELLED.value,
                )
        logger.info("Task %s: blocked -> cancelled", task_id)
        return True

    def has_run(self, task_id: str) -> bool:
        """True while a run of the task is in flight in this process."""
        return task_id in self._active_tasks

    def resume_task(self, task_id: str) -> bool:
        """Resume a paused task."""
        # Clear per-task pause flag even if checkpoint hasn't created the event yet
        was_flagged = task_id in self._paused_tasks
        self._paused_tasks.discard(task_id)
        event = self._pause_events.get(task_id)
        if event is not None:
            event.set()
            return True
        return was_flagged

    def pause_task(self, task_id: str) -> bool:
        """Request pause at next checkpoint.

        Sets a per-task pause flag checked alongside the global
        ``runtime.paused`` in ``_checkpoint()``.
        """
        if task_id not in self._active_tasks:
            return False
        self._paused_tasks.add(task_id)
        return True

    def is_task_paused(self, task_id: str) -> bool:
        """Check if a per-task pause has been requested."""
        return task_id in self._paused_tasks

    def get_active_tasks(self) -> dict[str, str]:
        """Return ``{task_id: phase_str}`` for all active tasks."""
        terminal = {TaskPhase.COMPLETED, TaskPhase.FAILED, TaskPhase.CANCELLED}
        return {
            tid: phase.value
            for tid, phase in self._active_tasks.items()
            if phase not in terminal
        }

    # =================================================================
    # Static helper delegates (backward compat for tests)
    # =================================================================

    _parse_step_output = staticmethod(_dispatch.parse_step_output)
    _synthesize_deliverable = staticmethod(_dispatch.synthesize_deliverable)
    _dominant_step_type = staticmethod(_dispatch.dominant_step_type)
    _create_fixup_step = staticmethod(_dispatch.create_fixup_step)

    @staticmethod
    def _append_to_plan(plan_path: str, phase: str, content: str) -> None:
        """Append a timestamped audit section to the plan file.

        This is audit-only — the in-memory ``plan_content`` string is
        the executor's working copy.  File appends are for human review
        and post-mortem analysis.

        Fail-open: errors are logged but never block execution.
        Uses write-to-temp-then-rename for atomicity.
        """
        try:
            path = Path(plan_path).expanduser()
            if not path.exists():
                return

            timestamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
            section = (
                f"\n\n---\n"
                f"## Audit: {phase} ({timestamp})\n\n"
                f"{content}\n"
            )

            existing = path.read_text(encoding="utf-8")
            tmp = path.with_suffix(".tmp")
            tmp.write_text(existing + section, encoding="utf-8")
            tmp.rename(path)
        except OSError:
            logger.warning(
                "Plan audit append failed (non-blocking)", exc_info=True,
            )
            # Clean up orphaned .tmp if write succeeded but rename failed
            with contextlib.suppress(OSError):
                Path(plan_path).expanduser().with_suffix(".tmp").unlink(missing_ok=True)

    async def _set_output(self, task_id: str, key: str, value: str) -> None:
        """JSON read-merge-write on the outputs column.

        If the existing value is a plain string (e.g. a plan path from
        the dispatcher), it is preserved under the ``plan_path`` key
        before being converted to a JSON envelope.
        """
        from genesis.db.crud import task_states

        task = await task_states.get_by_id(self._db, task_id)
        existing: dict = {}
        if task and task.get("outputs"):
            raw = task["outputs"]
            try:
                parsed = json.loads(raw)
                existing = parsed if isinstance(parsed, dict) else {"plan_path": str(parsed)}
            except (json.JSONDecodeError, ValueError):
                # Plain string — preserve it as plan_path
                existing = {"plan_path": raw}

        existing[key] = value
        await task_states.update(
            self._db, task_id, outputs=json.dumps(existing),
        )
