"""Task dispatcher --- submit, poll, recover, and dedup task execution.

Primary entry point for task execution. Called by the task_submit MCP tool
(immediate dispatch) and by a background polling loop (observation-based
secondary path per Amendment #2).

Implements:
- Amendment #2:  Immediate dispatch via submit(), surplus polls observations
- Amendment #9:  Path validation for plan files
- Amendment #11: Dispatch dedup via observation resolution
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from genesis.autonomy import task_unblock
from genesis.autonomy.executor.types import TaskPhase
from genesis.autonomy.task_unblock_config import TASK_UNBLOCK_ACTION_TYPE

logger = logging.getLogger(__name__)

# Allowed directories for plan files (Amendment #9)
_ALLOWED_PLAN_DIRS = [
    Path.home() / ".genesis" / "plans",
    Path.home() / ".claude" / "plans",
]

# Required sections in plan files (must match TASK_INTAKE.md plan format)
REQUIRED_PLAN_SECTIONS = [
    "## Requirements",
    "## Steps",
    "## Success Criteria",
    "## Risks and Failure Modes",
]

# Terminal phases that should not be re-dispatched
_TERMINAL_PHASES = frozenset({
    TaskPhase.COMPLETED.value,
    TaskPhase.FAILED.value,
    TaskPhase.CANCELLED.value,
})

# Non-resumable tail phases: a task that crashed here cannot be safely re-run
# from scratch (execute() refuses them), so crash recovery leaves them for
# review instead of spawning a guaranteed-refusal dispatch.
_NON_RESUMABLE_TAIL = frozenset({
    TaskPhase.SYNTHESIZING.value,
    TaskPhase.DELIVERING.value,
    TaskPhase.RETROSPECTIVE.value,
})


def _validate_plan_path(path_str: str) -> Path:
    """Validate that a plan path is under allowed directories.

    Raises ValueError for paths outside allowed directories.
    Raises FileNotFoundError if the plan file does not exist.
    """
    resolved = Path(path_str).expanduser().resolve()
    if not any(resolved.is_relative_to(d) for d in _ALLOWED_PLAN_DIRS):
        raise ValueError(
            f"Plan path outside allowed directories: {path_str}. "
            f"Allowed: {[str(d) for d in _ALLOWED_PLAN_DIRS]}"
        )
    if not resolved.exists():
        raise FileNotFoundError(f"Plan file not found: {path_str}")
    return resolved


def _validate_plan_content(path: Path) -> None:
    """Check plan file contains required TASK_INTAKE.md sections.

    Raises ValueError listing any missing sections.
    """
    lines = set(path.read_text().splitlines())
    missing = [s for s in REQUIRED_PLAN_SECTIONS if s not in lines]
    if missing:
        raise ValueError(
            f"Plan file missing required sections: {', '.join(missing)}. "
            "See TASK_INTAKE.md format. Use /task for guided intake."
        )


class TaskDispatcher:
    """Submits tasks for execution with dedup and crash recovery."""

    def __init__(
        self,
        *,
        db: Any,
        executor: Any,
        event_bus: Any | None = None,
        exec_semaphore: asyncio.Semaphore | None = None,
        outreach_pipeline: Any | None = None,
    ) -> None:
        self._db = db
        self._executor = executor
        self._event_bus = event_bus
        self._exec_semaphore = exec_semaphore
        # Sends the owner's card for a blocked task (task_unblock.ensure_card).
        self._outreach = outreach_pipeline
        self._no_pipeline_logged: set[str] = set()  # ERROR once per task
        self._dispatched: set[str] = set()  # in-memory dedup guard
        # Tasks with a live _guarded_execute. Added before the semaphore
        # acquire, so it also covers a dispatch still QUEUED on the semaphore —
        # the window where the executor's _active_tasks is not yet set. Path 1b
        # checks this to avoid re-firing a blocked+approved task every cycle.
        self._dispatch_inflight: set[str] = set()

    async def _guarded_execute(self, task_id: str) -> bool:
        """Execute a task, serialized through the semaphore if present.

        Uses explicit acquire/release instead of ``async with`` because
        the engine may release the semaphore during a pause (to let
        another task run).  On cancel-during-pause the engine signals
        via ``_semaphore_released`` that it already released, so we
        must NOT release again here.
        """
        self._dispatch_inflight.add(task_id)
        try:
            if self._exec_semaphore is None:
                return await self._executor.execute(task_id)
            await self._exec_semaphore.acquire()
            try:
                return await self._executor.execute(task_id)
            finally:
                # Only release if engine didn't already release during pause
                if task_id not in self._executor._semaphore_released:
                    self._exec_semaphore.release()
                else:
                    self._executor._semaphore_released.discard(task_id)
        finally:
            self._dispatch_inflight.discard(task_id)

    async def _resume_claimed(self, task_id: str, claimed: str) -> bool:
        """Execute a resume whose approval has ALREADY been claimed, loudly.

        Claiming spends the human's answer BEFORE the dispatch runs (see
        ``approval_requests.claim_approved_for_task``), which is the house
        ordering — ``dispatch_router``, ``build_lane`` and ``awareness/loop``
        all consume before acting. But every one of those pairs it with a
        failure record, and without one this ordering is strictly worse than
        no consumption at all on the failure path: before, a failed resume
        was retried on the next 120s poll; now the approval is gone, nothing
        re-claims, and the task sits BLOCKED forever with no trace beyond
        ``tracked_task``'s generic "background task failed".

        So a spent claim that did not resume is reported here — with the task
        and the approval named — rather than disappearing. Re-ASKING is not
        done here: the contract is **a claim is spent whether or not the
        dispatch succeeds, and the producer owns re-asking.** The producer
        (``task_unblock.ensure_card``, run by Path 1c each cycle) honours it:
        a task still BLOCKED whose newest card for its block is a spent claim
        gets a fresh card.
        """
        ok = False
        try:
            ok = await self._guarded_execute(task_id)
        except asyncio.CancelledError:
            # MEASURED on this interpreter: asyncio.CancelledError.__mro__ is
            # (CancelledError, BaseException, object) -- it is NOT an Exception
            # and the handler below never sees it. Without this branch a resume
            # cancelled while queued on the execution semaphore (service
            # shutdown is the ordinary case) spends the approval, leaves the
            # task BLOCKED, and records nothing at all. Log, emit, and RE-RAISE:
            # swallowing a cancellation would break the shutdown that caused it.
            logger.error(
                "Resume of blocked task %s CANCELLED after claiming approval "
                "%s — the approval is spent and the task remains BLOCKED; it "
                "will not be retried without a new approval",
                task_id, claimed,
            )
            await self._emit_resume_failed(task_id, claimed, reason="cancelled")
            raise
        except Exception:
            logger.error(
                "Resume of blocked task %s FAILED after claiming approval %s — "
                "the approval is spent and the task remains BLOCKED; it will "
                "not be retried without a new approval",
                task_id, claimed, exc_info=True,
            )
        else:
            if not ok:
                logger.error(
                    "Resume of blocked task %s returned failure after claiming "
                    "approval %s — the approval is spent and the task remains "
                    "BLOCKED; it will not be retried without a new approval",
                    task_id, claimed,
                )
        if not ok:
            await self._emit_resume_failed(task_id, claimed, reason="failed")
        return ok

    async def _emit_resume_failed(
        self, task_id: str, claimed: str, *, reason: str,
    ) -> None:
        """Announce that a claimed approval was spent without freeing the task.

        Extracted so the CANCELLED path emits it too. That path re-raises, so
        it can never fall through to a check after the try block -- and a
        cancellation that spends an approval silently is exactly the state
        this event exists to make visible.

        A falsy executor result does NOT mean the task is still BLOCKED —
        ``execute()`` returning False can follow a transition to FAILED
        (missing plan file, unexpected exception) or CANCELLED. Report the
        task's persisted phase so operators are not told to seek a new
        approval for a terminal task (Devin P2, #2086); the "needs a new
        approval" phrasing is only emitted when the task is actually blocked.
        """
        phase = None
        try:
            from genesis.db.crud import task_states

            row = await task_states.get_by_id(self._db, task_id)
            if row:
                phase = row.get("current_phase")
        except Exception:
            logger.debug("phase lookup for %s failed", task_id, exc_info=True)
        if phase == TaskPhase.BLOCKED.value:
            message = (
                f"Task {task_id} stayed blocked after spending approval "
                f"{claimed} ({reason})"
            )
        elif phase is None:
            message = (
                f"Resume of task {task_id} failed after spending approval "
                f"{claimed} ({reason}); persisted phase unreadable"
            )
        else:
            message = (
                f"Resume of task {task_id} failed after spending approval "
                f"{claimed} ({reason}); task is now {phase} — it does NOT "
                f"need a new approval"
            )
        if not self._event_bus:
            return
        try:
            from genesis.observability.types import Severity, Subsystem

            await self._event_bus.emit(
                Subsystem.AUTONOMY,
                Severity.ERROR,
                "task.resume_failed",
                message,
                task_id=task_id,
                approval_request_id=claimed,
                reason=reason,
                phase=phase,
            )
        except Exception:
            logger.error("Failed to emit task.resume_failed event", exc_info=True)

    async def submit(
        self,
        plan_path: str,
        description: str,
        *,
        source: str = "user",
        intake_token: str | None = None,
        stated_confidence: float | None = None,
    ) -> str:
        """Submit a task for immediate execution.

        Validates the plan path, creates a task_states row, and dispatches
        the executor via tracked_task. Returns the task_id.

        For user-initiated submissions, intake_token must be provided
        (generated by intake_complete MCP tool during /task intake).
        For internal sources (observation dispatch), a token is
        self-generated — the trust boundary is the server process itself.

        Raises ValueError for invalid plan paths.
        Raises FileNotFoundError for missing plan files.
        """
        from genesis.db.crud import task_states
        from genesis.util.tasks import tracked_task

        # Amendment #9: path validation
        resolved_path = _validate_plan_path(plan_path)
        _validate_plan_content(resolved_path)

        task_id = f"t-{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()

        # User submissions require a token from the /task intake process
        if intake_token is None and source == "user":
            raise ValueError(
                "intake_token required for user-submitted tasks. "
                "Use /task skill to complete guided intake first."
            )

        # Internal sources (observation dispatch, recovery) self-generate tokens
        if intake_token is None and source != "user":
            intake_token = await self._generate_intake_token()

        # WS-2 P1b: optional stated-confidence seam. Only when provided does
        # outputs become a JSON envelope (the executor parses both forms);
        # omitted → plain string, zero behavior change for existing callers.
        outputs = str(resolved_path)
        if stated_confidence is not None:
            outputs = json.dumps(
                {"plan_path": outputs, "stated_confidence": float(stated_confidence)}
            )

        await task_states.create(
            self._db,
            task_id=task_id,
            description=description,
            current_phase=TaskPhase.PENDING.value,
            decisions=None,
            blockers=None,
            outputs=outputs,
            session_id=None,
            intake_token=intake_token,
            source=source,
            created_at=now,
        )

        self._dispatched.add(task_id)

        # Dispatch immediately via tracked_task (Amendment #2)
        tracked_task(
            self._guarded_execute(task_id),
            name=f"task-{task_id}",
        )

        logger.info(
            "Task %s dispatched (source=%s, plan=%s)",
            task_id, source, resolved_path,
        )

        if self._event_bus:
            try:
                from genesis.observability.types import Severity, Subsystem
                await self._event_bus.emit(
                    Subsystem.AUTONOMY,
                    Severity.INFO,
                    "task.dispatched",
                    f"Task {task_id} dispatched: {description[:100]}",
                    task_id=task_id,
                    source=source,
                )
            except Exception:
                logger.error(
                    "Failed to emit task.dispatched event",
                    exc_info=True,
                )

        return task_id

    async def _generate_intake_token(self) -> str:
        """Generate an intake token for internal (non-user) task dispatch."""
        token = uuid.uuid4().hex
        now = datetime.now(UTC).isoformat()
        expires = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        await self._db.execute(
            "INSERT INTO intake_tokens (token, created_at, expires_at) VALUES (?,?,?)",
            (token, now, expires),
        )
        await self._db.commit()
        return token

    async def dispatch_cycle(self) -> int:
        """Poll for pending tasks and task_detected observations.

        Two pickup paths:
        1. DB scan for PENDING tasks not yet dispatched (picks up tasks
           created by MCP tool's DB-direct fallback path).
        2. Observation scan for task_detected observations with plan_path
           metadata (Amendment #11).

        Returns the count of newly dispatched tasks.
        """
        from genesis.db.crud import approval_requests as ar_crud
        from genesis.db.crud import observations, task_states
        from genesis.util.tasks import tracked_task

        dispatched = 0

        # Fetch active tasks once — reused by both paths
        try:
            active = await task_states.list_active(self._db)
        except Exception:
            logger.error("Failed to list active tasks", exc_info=True)
            active = []

        # --- Path 1: Pick up PENDING tasks from DB (MCP-submitted) ---
        for task in active:
            task_id = task["task_id"]
            phase = task.get("current_phase", "")
            if phase != TaskPhase.PENDING.value:
                continue

            plan_path = task.get("outputs") or ""
            if not plan_path:
                if task_id not in self._dispatched:
                    logger.warning(
                        "Pending task %s has no plan path, skipping", task_id,
                    )
                continue

            # Allow re-dispatch of PENDING tasks that were previously
            # dispatched and then reset. A PENDING task in the DB cannot
            # be concurrently executing — the executor transitions out
            # of PENDING within the first few lines of execute().
            if task_id in self._dispatched:
                logger.info(
                    "Re-dispatching reset task %s (was in _dispatched)",
                    task_id,
                )

            self._dispatched.add(task_id)
            tracked_task(
                self._guarded_execute(task_id),
                name=f"task-{task_id}",
            )
            dispatched += 1

        # --- Path 1b: Resume BLOCKED tasks with approved approvals ---
        claimed_now: set[str] = set()
        for task in active:
            task_id = task["task_id"]
            phase = task.get("current_phase", "")
            if phase != TaskPhase.BLOCKED.value:
                continue

            # Bug B guard: skip if this task already has a live dispatch — this
            # covers both a running execute() and a dispatch still queued on the
            # semaphore (the window where _active_tasks is not yet set). Without
            # it, a blocked+approved task re-fires every 120s cycle until the
            # approval is consumed.
            if task_id in self._dispatch_inflight:
                continue

            # CLAIM (find + consume atomically) an approved resume approval.
            # Consuming BEFORE dispatch is load-bearing: an unconsumed approval
            # would still be sitting there at the task's NEXT block, resuming it
            # on a human decision that answered an earlier question.
            try:
                claimed = await ar_crud.claim_approved_for_task(
                    self._db,
                    task_id=task_id,
                    action_type=TASK_UNBLOCK_ACTION_TYPE,
                )
            except Exception:
                logger.error(
                    "Failed to check approvals for blocked task %s",
                    task_id, exc_info=True,
                )
                continue

            if claimed is None:
                continue

            logger.info(
                "Resuming blocked task %s (claimed approval %s)",
                task_id, claimed,
            )
            self._dispatched.add(task_id)
            claimed_now.add(task_id)
            tracked_task(
                self._resume_claimed(task_id, claimed),
                name=f"task-{task_id}-resume",
            )
            dispatched += 1

        # --- Path 1c: every other BLOCKED task has its owner card ---
        # Before Path 2, which returns early when its query fails.
        for task in active:
            task_id = task["task_id"]
            if (
                task.get("current_phase", "") != TaskPhase.BLOCKED.value
                or task_id in self._dispatch_inflight
                or task_id in claimed_now
            ):
                continue
            await self._ensure_card(task)
        try:
            await task_unblock.stand_down(self._db)
        except Exception:
            logger.error("Failed to stand down blocked-task cards", exc_info=True)

        # --- Path 2: Observation-based task pickup ---
        try:
            pending_obs = await observations.query(
                self._db,
                type="task_detected",
                resolved=False,
                limit=10,
            )
        except Exception:
            logger.error("Failed to query task observations", exc_info=True)
            return dispatched

        from genesis.security.immunity import is_trusted_for_privileged_write

        active_descriptions = {t.get("description", "") for t in active}

        for obs in pending_obs:
            obs_id = obs["id"]
            content = obs.get("content", "")

            # WS-3 poisoning gate: never DISPATCH an autonomy task from an
            # observation whose origin isn't trusted-for-privileged-write. A
            # task_detected forged via observation_write from an external-origin
            # session must not spawn a background CC session. SKIP-ONLY (do NOT
            # resolve): the pickup path is currently inert (no `metadata` column,
            # so plan_path below is always None and every row skips there anyway),
            # and — critically — the legit owner-initiated producers
            # (cc/conversation.py `task_detected` writes) do NOT yet stamp
            # origin_class, so they arrive NULL and would be barred here too.
            # Resolving a barred row would HIDE those legitimate rows from the
            # dashboard/morning-report/L1 context within one cycle; skipping
            # leaves every row's visibility untouched while still refusing
            # dispatch. Producer-side stamping (so legit rows dispatch once the
            # metadata path is wired) is tracked in the memory-provenance
            # follow-up. Logged at debug — the dispatcher runs frequently.
            if not is_trusted_for_privileged_write(obs.get("origin_class")):
                logger.debug(
                    "task_detected %s not dispatched (origin_class=%r not "
                    "trusted-for-privileged-write)",
                    obs_id,
                    obs.get("origin_class"),
                )
                continue

            # Dedup: check if already dispatched or task exists
            if obs_id in self._dispatched:
                continue

            # Simple dedup: skip if description matches any active task
            if content in active_descriptions:
                await self._resolve_observation(obs_id, "already_active")
                continue

            # Observation-sourced tasks need a plan path — for now, skip
            # tasks that don't have one. Full auto-planning is V4.
            plan_path = obs.get("metadata", {}).get("plan_path") if isinstance(obs.get("metadata"), dict) else None
            if not plan_path:
                logger.debug(
                    "Skipping observation %s: no plan_path in metadata",
                    obs_id,
                )
                continue

            try:
                task_id = await self.submit(
                    plan_path, content, source="observation",
                )
                await self._resolve_observation(obs_id, f"dispatched:{task_id}")
                dispatched += 1
            except (ValueError, FileNotFoundError) as exc:
                logger.warning(
                    "Cannot dispatch observation %s: %s", obs_id, exc,
                )
                await self._resolve_observation(obs_id, f"invalid:{exc}")
            except Exception:
                logger.error(
                    "Failed to dispatch observation %s",
                    obs_id, exc_info=True,
                )

        return dispatched

    async def recover_incomplete(self) -> int:
        """Recover tasks that were interrupted (crash recovery).

        Finds non-terminal tasks and re-dispatches them. Called during
        bootstrap to recover from crashes.

        Returns the count of recovered tasks.
        """
        from genesis.db.crud import approval_requests as ar_crud
        from genesis.db.crud import task_states
        from genesis.util.tasks import tracked_task

        try:
            active = await task_states.list_active(self._db)
        except Exception:
            logger.error("Failed to list active tasks for recovery", exc_info=True)
            return 0

        recovered = 0
        for task in active:
            task_id = task["task_id"]
            phase = task.get("current_phase", "")

            if phase in _TERMINAL_PHASES:
                continue

            if task_id in self._dispatched:
                continue

            if phase == TaskPhase.PAUSED.value:
                # Recover as paused — pre-set pause flag so checkpoint
                # pauses immediately after first step
                logger.info("Recovering paused task %s", task_id)
                self._executor._paused_tasks.add(task_id)
                self._dispatched.add(task_id)
                tracked_task(
                    self._guarded_execute(task_id),
                    name=f"task-paused-{task_id}",
                )
                recovered += 1
                continue

            if phase == TaskPhase.BLOCKED.value:
                # CLAIM (find + consume atomically) — same contract as the
                # dispatch_cycle path above; see claim_approved_for_task.
                try:
                    claimed = await ar_crud.claim_approved_for_task(
                        self._db,
                        task_id=task_id,
                        action_type=TASK_UNBLOCK_ACTION_TYPE,
                    )
                except Exception:
                    logger.error(
                        "Failed to check approvals for blocked task %s",
                        task_id, exc_info=True,
                    )
                    claimed = None

                if claimed:
                    # Approval granted — re-dispatch for execution
                    logger.info(
                        "Resuming blocked task %s (claimed approval %s)",
                        task_id, claimed,
                    )
                    self._dispatched.add(task_id)
                    tracked_task(
                        self._resume_claimed(task_id, claimed),
                        name=f"task-resume-{task_id}",
                    )
                    recovered += 1
                else:
                    # Still blocked: make sure the owner has its card (#2083).
                    logger.info("Found blocked task %s, re-notifying", task_id)
                    self._dispatched.add(task_id)
                    await self._ensure_card(task)
                    recovered += 1
                continue

            # Non-resumable tail phase (crashed mid synth/deliver/retro):
            # execute() would refuse a fresh re-run, so leave it for review
            # instead of spawning a guaranteed-refusal dispatch.
            if phase in _NON_RESUMABLE_TAIL:
                logger.info(
                    "Found task %s stuck in tail phase %s, leaving for review",
                    task_id, phase,
                )
                self._dispatched.add(task_id)
                recovered += 1
                continue

            # Re-dispatch executing/reviewing/planning/etc tasks
            logger.info(
                "Recovering task %s from phase %s", task_id, phase,
            )
            self._dispatched.add(task_id)
            tracked_task(
                self._guarded_execute(task_id),
                name=f"task-recover-{task_id}",
            )
            recovered += 1

        if recovered:
            logger.info("Recovered %d incomplete tasks", recovered)

        return recovered

    async def _ensure_card(self, task: dict) -> None:
        """Make or re-send a blocked task's owner card; never raises."""
        task_id = task["task_id"]
        if self._outreach is None:
            if task_id not in self._no_pipeline_logged:
                self._no_pipeline_logged.add(task_id)
                logger.error(
                    "Blocked task %s gets no owner card: no outreach pipeline",
                    task_id,
                )
            return
        try:
            await task_unblock.ensure_card(
                self._db, self._outreach, task, executor=self._executor,
            )
        except Exception:
            logger.error(
                "Failed to ensure the card for blocked task %s", task_id,
                exc_info=True,
            )

    async def _resolve_observation(
        self, obs_id: str, notes: str,
    ) -> None:
        """Resolve an observation after dispatch (Amendment #11)."""
        from genesis.db.crud import observations

        now = datetime.now(UTC).isoformat()
        try:
            await observations.resolve(
                self._db, obs_id,
                resolved_at=now,
                resolution_notes=notes,
            )
        except Exception:
            logger.error(
                "Failed to resolve observation %s", obs_id,
                exc_info=True,
            )
