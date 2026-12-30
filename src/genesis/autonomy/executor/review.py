"""Adversarial quality gate -- dual LLM review for task deliverables.

Implements the quality gate from the design doc:
1. Programmatic checks (basic validation)
2. Fresh-eyes review (call site 17, cross-vendor API)
3. Adversarial verification (tool-capable chain: Codex -> CC invoker -> API)

If programmatic checks fail, LLM review is skipped entirely.
If cross-vendor routing fails after retries, review is skipped with
a warning (Amendment #5).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from genesis.util.codex_cli import codex_available, codex_child_env, codex_exec_argv
from genesis.util.proc_kill import kill_process_group, reap_bounded

if TYPE_CHECKING:
    from genesis.cc import AgentProvider

logger = logging.getLogger(__name__)

# 27_pre_execution_assessment — sanity-checks executor plans before commit.
#   Also used in autonomy/decomposer.py:23.
# 17_executor_review — executor Gate 2 (cross-vendor PAID review).
#   Distinct from 23_outreach_review which is outreach's pre-send check (free).
#   Renamed from 17_fresh_eyes_review 2026-05-10.
# 20_adversarial_counterargument — executor Gate 3 (devil's-advocate challenge).
_CALL_SITE_PLAN = "27_pre_execution_assessment"
_CALL_SITE_EXECUTOR_REVIEW = "17_executor_review"
_CALL_SITE_ADVERSARIAL = "20_adversarial_counterargument"
_MAX_RETRIES = 2

# Hard timeout (seconds) for the ``codex exec`` adversarial-verify subprocess.
# _verify_via_codex runs under the autonomy executor semaphore (engine.py calls
# verify_deliverable while dispatcher.py holds _exec_semaphore — a Semaphore(1)),
# so a hung codex — e.g. the known upstream model-catalog refresh hang — would
# block ALL autonomy task execution indefinitely, with no external watchdog to
# recover it. This bounds that: on timeout the codex process *tree* is killed and
# this link degrades to None (same as codex-not-installed), so verification falls
# through to the CC-invoker / API links. The 2h default matches deterministic.py's
# _HARD_TIMEOUT_S (the justified-exception case in the timeout policy — a raw
# subprocess holding the executor semaphore). NOTE the *kill* deliberately differs
# from deterministic.py's direct ``proc.kill()``: codex is a Node launcher that
# spawns children, so we tree-kill via killpg (see _kill_codex_process_tree).
# Override via GENESIS_CODEX_REVIEW_TIMEOUT_S for quicker recovery once codex
# reviews are observed to complete well under it.
_DEFAULT_CODEX_EXEC_TIMEOUT_S = 7200.0


def _read_codex_timeout_s() -> float:
    """Resolve the codex-exec timeout from env, failing safe to the 2h default.

    Parsed at import time, so a malformed or non-positive override must NOT
    raise (that would crash the import of the autonomy executor that imports
    this module) — fall back to the default with a warning instead.
    """
    raw = os.environ.get("GENESIS_CODEX_REVIEW_TIMEOUT_S")
    if raw is None:
        return _DEFAULT_CODEX_EXEC_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "review: bad GENESIS_CODEX_REVIEW_TIMEOUT_S=%r -- using %ss",
            raw, _DEFAULT_CODEX_EXEC_TIMEOUT_S,
        )
        return _DEFAULT_CODEX_EXEC_TIMEOUT_S
    # Reject inf/nan too: inf would silently remove the hard bound (back to an
    # unbounded hang), and nan corrupts asyncio's wait_for timer scheduling.
    if not math.isfinite(value) or value <= 0:
        logger.warning(
            "review: non-finite/non-positive GENESIS_CODEX_REVIEW_TIMEOUT_S=%r "
            "-- using %ss",
            raw, _DEFAULT_CODEX_EXEC_TIMEOUT_S,
        )
        return _DEFAULT_CODEX_EXEC_TIMEOUT_S
    return value


_CODEX_EXEC_TIMEOUT_S = _read_codex_timeout_s()

# Bound on the post-kill reap. After SIGKILL the process exits ~immediately, so
# ``proc.wait()`` returns promptly — but the recovery path must not itself be
# unbounded (a paused pipe transport with buffered data at cancel time is the
# theoretical edge), or the timeout could re-create the executor wedge it exists
# to prevent. The tree-kill + bounded-reap machinery itself lives in
# genesis.util.proc_kill (extracted from this module after PR #1409 — the
# pid-as-pgid rationale, the pgid<=1 guard, and the leader-reaped race are
# documented there, and every launcher spawn site now shares one hardened copy).


# ---------------------------------------------------------------------------
# Router protocol (same as decomposer.py)
# ---------------------------------------------------------------------------


class _Router(Protocol):
    async def route_call(
        self, call_site_id: str, messages: list[dict[str, Any]], **kwargs: Any,
    ) -> Any: ...


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReviewResult:
    """Result of pre-execution plan review."""

    passed: bool
    gaps: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PreMortemResult:
    """Result of pre-mortem failure analysis."""

    confidence: int  # 0-100
    failure_modes: list[str] = field(default_factory=list)
    invalid_assumptions: list[str] = field(default_factory=list)
    mitigations: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class VerifyResult:
    """Result of post-execution adversarial verification."""

    passed: bool
    programmatic_issues: list[str] = field(default_factory=list)
    fresh_eyes_feedback: str | None = None
    adversarial_feedback: str | None = None
    skipped_reason: str | None = None
    iteration: int = 0
    review_error: str | None = None


# ---------------------------------------------------------------------------
# Pre-mortem thresholds (tunable)
# ---------------------------------------------------------------------------

# Below this confidence, pre-mortem blocks the task (flags for user).
_PM_BLOCK_THRESHOLD = 50

# Below this confidence (but above block), mitigations are injected into
# plan context so the decomposer and step executors are aware of risks.
_PM_MITIGATE_THRESHOLD = 70

# 44_task_premortem — pre-mortem failure analysis before committing to execution.
_CALL_SITE_PREMORTEM = "44_task_premortem"

# ---------------------------------------------------------------------------
# Reviewer
# ---------------------------------------------------------------------------

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*\n?(.*?)\n?```", re.DOTALL)


class TaskReviewer:
    """Adversarial quality gate using cross-vendor LLM review.

    Plan review uses CC invoker (Opus) when available, falling back to
    call site 27 via route_call.  Post-execution verification uses
    call sites 17 (fresh eyes) and 20 (adversarial counterargument),
    which are configured for cross-vendor routing.
    """

    def __init__(
        self,
        *,
        router: _Router,
        invoker: AgentProvider | None = None,
    ) -> None:
        self._router = router
        self._invoker = invoker

    # --- Plan review (pre-execution) ------------------------------------

    async def review_plan(
        self,
        plan_content: str,
        task_description: str,
    ) -> ReviewResult:
        """Pre-execution plan review via CC invoker (Opus) or call site 27.

        Prefers CC invoker for Opus-quality review. Falls back to
        route_call if invoker unavailable or fails. On total failure,
        passes the plan through rather than blocking execution.
        """
        prompt = self._build_plan_review_prompt(plan_content, task_description)

        # Primary path: CC invoker with Opus
        if self._invoker is not None:
            try:
                content = await self._review_plan_via_invoker(prompt)
                if content is not None:
                    return self._parse_plan_review(content)
            except Exception:
                logger.warning(
                    "CC invoker plan review failed, falling back to route_call",
                    exc_info=True,
                )

        # Fallback: route_call to call site 27
        messages = [{"role": "user", "content": prompt}]
        try:
            result = await self._router.route_call(_CALL_SITE_PLAN, messages)
        except Exception:
            logger.error(
                "Plan review routing exception", exc_info=True,
            )
            return ReviewResult(passed=True)

        if not result.success or not result.content:
            logger.warning(
                "Plan review routing failed (success=%s), passing plan through",
                getattr(result, "success", None),
            )
            return ReviewResult(passed=True)

        return self._parse_plan_review(result.content)

    async def _review_plan_via_invoker(self, prompt: str) -> str | None:
        """Run plan review via CC invoker (Opus). Returns text or None."""
        from genesis.cc.types import CCInvocation, CCModel, EffortLevel, background_session_dir

        invocation = CCInvocation(
            prompt=prompt,
            expect_output=True,  # silent-cap detection (plan review needs output)
            model=CCModel.OPUS,
            effort=EffortLevel.HIGH,
            timeout_s=600,
            working_dir=background_session_dir(),
            skip_permissions=True,
        )
        output = await self._invoker.run(invocation)
        if output.is_error:
            logger.warning(
                "CC invoker plan review returned error: %s",
                output.error_message or output.text[:200],
            )
            return None
        return output.text

    # --- Pre-mortem analysis (between review and planning) ---------------

    async def pre_mortem(
        self,
        plan_content: str,
        task_description: str,
    ) -> PreMortemResult | None:
        """Pre-mortem failure analysis: assume the task fails, identify causes.

        Returns ``PreMortemResult`` on success, ``None`` on LLM failure
        (fail-open — don't block execution because analysis failed).
        """
        try:
            template_path = Path(__file__).resolve().parent.parent.parent / "identity" / "TASK_PREMORTEM.md"
            template = template_path.read_text(encoding="utf-8")
        except OSError:
            logger.warning("TASK_PREMORTEM.md not found, skipping pre-mortem")
            return None

        prompt = template.replace(
            "{{plan_content}}", plan_content,
        ).replace(
            "{{task_description}}", task_description,
        )

        messages = [{"role": "user", "content": prompt}]
        try:
            result = await self._router.route_call(
                _CALL_SITE_PREMORTEM, messages,
            )
        except Exception:
            logger.warning(
                "Pre-mortem LLM call failed, proceeding without",
                exc_info=True,
            )
            return None

        if not result.success or not result.content:
            logger.warning("Pre-mortem routing failed, proceeding without")
            return None

        return self._parse_pre_mortem(result.content)

    def _parse_pre_mortem(self, raw: str) -> PreMortemResult | None:
        """Parse pre-mortem JSON response."""
        text = raw.strip()
        # Try JSON block first
        m = _JSON_BLOCK_RE.search(text)
        if m:
            text = m.group(1).strip()
        try:
            data = json.loads(text)
        except (RecursionError, json.JSONDecodeError):
            logger.warning(
                "Pre-mortem response not valid JSON: %.200s", raw,
            )
            return None

        confidence = data.get("confidence")
        if not isinstance(confidence, (int, float)):
            logger.warning("Pre-mortem missing numeric confidence field")
            return None

        return PreMortemResult(
            confidence=int(confidence),
            failure_modes=data.get("failure_modes", []),
            invalid_assumptions=data.get("invalid_assumptions", []),
            mitigations=data.get("mitigations", []),
        )

    # --- Deliverable verification (post-execution) ----------------------

    async def verify_deliverable(
        self,
        deliverable: str,
        requirements: str,
        *,
        task_type: str = "code",
        iteration: int = 0,
        worktree_path: Path | None = None,
    ) -> VerifyResult:
        """Post-execution verification with tool-capable adversarial gate.

        Gate 1: Programmatic checks (basic validation).
        Gate 2: Fresh-eyes review (call site 17, cross-vendor API).
        Gate 3: Adversarial verification via tool-capable chain:
                Codex (GPT, cross-vendor) -> CC invoker (Sonnet) -> API fallback.

        If programmatic checks fail, LLM gates are skipped.
        If both LLM routes fail, delivers with a warning (Amendment #5).

        *worktree_path*: When the task executed in a git worktree, pass the
        path so tool-capable reviewers (Codex, CC invoker) can inspect the
        actual changed files rather than the repo root / main branch.
        """
        # Gate 1 -- programmatic checks
        issues = self._programmatic_checks(deliverable, task_type)
        if issues:
            return VerifyResult(
                passed=False,
                programmatic_issues=issues,
                iteration=iteration,
            )

        # Gate 2 -- fresh-eyes review (API, enriched deliverable)
        fresh_eyes = await self._llm_review(
            _CALL_SITE_EXECUTOR_REVIEW, deliverable, requirements,
        )

        # Gate 3 -- adversarial verification (tool-capable chain)
        adversarial = await self._tool_capable_review(
            deliverable, requirements, worktree_path=worktree_path,
        )

        # A response with no readable verdict is not model unavailability.
        # Retry only that leg, keeping the other review and the deliverable.
        errors = []
        fresh_verdict = self._feedback_verdict(fresh_eyes)
        if fresh_verdict == "invalid":
            logger.warning("Fresh-eyes review invalid; retrying once")
            fresh_eyes = await self._llm_review(
                _CALL_SITE_EXECUTOR_REVIEW, deliverable, requirements,
            )
            fresh_verdict = self._feedback_verdict(fresh_eyes)
            logger.info("Fresh-eyes review retry: %s", fresh_verdict)
            if fresh_verdict in (None, "invalid"):
                errors.append("Fresh-eyes review remained invalid or unavailable after retry")
        adversarial_verdict = self._feedback_verdict(adversarial)
        if adversarial_verdict == "invalid":
            logger.warning("Adversarial review invalid; retrying once")
            adversarial = await self._tool_capable_review(
                deliverable, requirements, worktree_path=worktree_path,
            )
            adversarial_verdict = self._feedback_verdict(adversarial)
            logger.info("Adversarial review retry: %s", adversarial_verdict)
            if adversarial_verdict in (None, "invalid"):
                errors.append("Adversarial review remained invalid or unavailable after retry")
        if errors:
            return VerifyResult(
                passed=False, review_error="; ".join(errors), iteration=iteration,
                fresh_eyes_feedback=fresh_eyes, adversarial_feedback=adversarial,
            )

        # Amendment #5: both routing fail -> deliver with warning
        if fresh_eyes is None and adversarial is None:
            logger.warning(
                "Both review models unavailable, delivering without adversarial review",
            )
            return VerifyResult(
                passed=True,
                skipped_reason=(
                    "Delivered without adversarial review "
                    "-- cross-vendor model unavailable"
                ),
                iteration=iteration,
            )

        # Assess pass/fail from already-parsed verdicts so a near-capacity payload
        # is not re-decoded at a deeper stack frame after passing validation above.
        passed = self._assess_verdicts(fresh_verdict, adversarial_verdict)
        return VerifyResult(
            passed=passed,
            fresh_eyes_feedback=fresh_eyes,
            adversarial_feedback=adversarial,
            iteration=iteration,
        )

    # --- Tool-capable verification chain --------------------------------

    async def _tool_capable_review(
        self,
        deliverable: str,
        requirements: str,
        *,
        worktree_path: Path | None = None,
    ) -> str | None:
        """Run the tool-capable adversarial verification chain.

        First-success semantics (same pattern as contribution/review.py):
        1. Codex (GPT, cross-vendor, full tools) -- ``codex_available`` guard
        2. CC invoker (Sonnet, same-vendor fallback, full tools)
        3. API call site 20 (last resort, text-only)

        Returns verdict text or ``None`` on total chain failure.

        *worktree_path*: passed to Codex (as ``cwd``) and CC invoker
        (as ``working_dir``) so they inspect the worktree, not repo root.

        # GROUNDWORK(per-step-verify): This method is extracted so future
        # per-step verification can reuse the same chain.  The follow-up
        # PR will call it from the step execution loop for steps where
        # ``StepType.verify_step`` is True.
        """
        # Link 1: Codex (cross-vendor, tool-capable)
        verdict = await self._verify_via_codex(
            deliverable, requirements, worktree_path=worktree_path,
        )
        if verdict is not None:
            return verdict

        # Link 2: CC invoker (Sonnet, tool-capable fallback)
        verdict = await self._verify_via_invoker(
            deliverable, requirements, worktree_path=worktree_path,
        )
        if verdict is not None:
            return verdict

        # Link 3: API call site 20 (text-only last resort)
        return await self._llm_review(
            _CALL_SITE_ADVERSARIAL, deliverable, requirements,
        )

    async def _verify_via_codex(
        self,
        deliverable: str,
        requirements: str,
        *,
        worktree_path: Path | None = None,
    ) -> str | None:
        """Run adversarial verification via ``codex exec`` subprocess.

        Returns verdict text or ``None`` if Codex is not installed or fails.
        Uses ``asyncio.create_subprocess_exec`` since review.py is async.

        *worktree_path*: when set, Codex runs with ``cwd`` pointing to the
        worktree so it can read the actual changed files rather than main.
        """
        if not codex_available():
            logger.info("review: codex unavailable -- skipping codex link")
            return None

        prompt = self._build_active_verify_prompt(deliverable, requirements)

        # Resolve cwd: prefer worktree so Codex sees the changed files
        cwd = str(worktree_path) if worktree_path else None

        try:
            # Sandbox bypass required: bubblewrap namespace creation
            # fails inside containers (bwrap: Creating new namespace
            # failed: Permission denied).  --full-auto also fails.
            # Verification is read-only in intent; the bypass only
            # affects the sandbox layer, not the prompt instructions.
            # start_new_session=True puts codex in its own session/process group
            # so a timeout can kill the whole tree via killpg (see
            # _kill_codex_process_tree) without touching the server's group. We
            # use start_new_session rather than preexec_fn=os.setpgrp because the
            # C subprocess helper performs the setsid() async-signal-safely inside
            # the child, avoiding the post-fork preexec_fn deadlock risk in this
            # multi-threaded server (a deadlock there would hang before our
            # wait_for timeout is even armed).
            proc = await asyncio.create_subprocess_exec(
                *codex_exec_argv(
                    "-",
                    "-c", 'model_reasoning_effort="medium"',
                    "--json",
                    "--dangerously-bypass-approvals-and-sandbox",
                ),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                start_new_session=True,
                # Marks this unattended run as dispatched. Inert until the Codex
                # project config forwards the marker to Genesis's MCP launcher,
                # which then keeps such a run on the external floor.
                env=codex_child_env(),
            )
        except FileNotFoundError:
            return None
        except OSError:
            # Spawn failure (incl. ETIMEDOUT, which Python raises as TimeoutError
            # -- an OSError subclass -- from a failing execve/chdir). proc is
            # unbound here, so this must NOT reach the timeout-kill path below;
            # degrade to the next reviewer just like the pre-timeout code did.
            logger.warning("review: codex exec spawn error", exc_info=True)
            return None

        # Separate try so the timeout-kill path only runs for a communicate()
        # timeout (proc is guaranteed bound), never a spawn-time TimeoutError.
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(input=prompt.encode("utf-8")),
                timeout=_CODEX_EXEC_TIMEOUT_S,
            )
        except TimeoutError:
            # Known upstream codex hang (model-catalog refresh). Kill the tree
            # and degrade — leaving it would wedge the executor semaphore.
            logger.warning(
                "review: codex exec exceeded %ss -- killing process tree and "
                "skipping codex link",
                _CODEX_EXEC_TIMEOUT_S,
            )
            kill_process_group(proc)
            # Bounded reap: the process is SIGKILLed so this returns promptly;
            # the bound guarantees the recovery path can't itself re-wedge on a
            # paused pipe transport.
            await reap_bounded(proc)
            return None
        except asyncio.CancelledError:
            # Cancellation mid-verify: the detached codex tree sees no ambient
            # signal — group-kill before propagating (final-audit F2; the
            # eighth async site of the cancel sweep).
            kill_process_group(proc)
            await reap_bounded(proc)
            raise
        except OSError:
            logger.warning("review: codex exec communicate error", exc_info=True)
            return None

        if proc.returncode != 0:
            logger.warning(
                "review: codex exec rc=%s, stderr=%r",
                proc.returncode,
                (stderr_bytes.decode(errors="replace") or "")[:200],
            )
            return None

        # Parse JSONL output -- same pattern as contribution/review.py
        stdout = stdout_bytes.decode(errors="replace")
        output = ""
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except RecursionError:
                # A capacity error means the record may be the FINAL verdict
                # (valid JSON, nested past the stack limit), just unreadable.
                # Drop any earlier agent message so a stale pass cached before
                # it cannot be accepted as the verdict.
                output = ""
                continue
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "item.completed":
                item = obj.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text = item.get("text")
                    # Codex emits progress messages too; its final response is
                    # the LAST agent message, even when that message is empty.
                    output = text.strip() if isinstance(text, str) else ""

        if not output:
            logger.warning("review: codex output was empty after JSONL parse")
            return ""

        logger.info("review: codex adversarial verification completed")
        return output

    async def _verify_via_invoker(
        self,
        deliverable: str,
        requirements: str,
        *,
        worktree_path: Path | None = None,
    ) -> str | None:
        """Run adversarial verification via CC invoker (Sonnet).

        Returns verdict text or ``None`` if invoker is unavailable or fails.

        *worktree_path*: when set, the CC session runs in the worktree
        directory so it can inspect the actual changed files.
        """
        if self._invoker is None:
            return None

        prompt = self._build_active_verify_prompt(deliverable, requirements)

        try:
            from genesis.cc.types import CCInvocation, CCModel, EffortLevel, background_session_dir

            invocation = CCInvocation(
                prompt=prompt,
                expect_output=True,  # silent-cap detection (adversarial review output)
                model=CCModel.SONNET,
                effort=EffortLevel.HIGH,
                skip_permissions=True,
                working_dir=str(worktree_path) if worktree_path else background_session_dir(),
            )
            output = await self._invoker.run(invocation)
            if output.is_error:
                logger.warning(
                    "CC invoker adversarial review returned error: %s",
                    output.error_message or output.text[:200],
                )
                return None
            return output.text or ""
        except Exception:
            logger.warning(
                "CC invoker adversarial review failed",
                exc_info=True,
            )
            return None

    # --- Programmatic checks --------------------------------------------

    def _programmatic_checks(
        self,
        deliverable: str,
        task_type: str,
    ) -> list[str]:
        """Basic validation before LLM review. Empty list means pass."""
        issues: list[str] = []

        if not deliverable or not deliverable.strip():
            issues.append("Deliverable is empty")
            return issues

        lines = deliverable.strip().splitlines()
        if task_type == "code" and len(lines) < 3:
            issues.append(
                f"Code deliverable has only {len(lines)} line(s) "
                "-- suspiciously short"
            )

        return issues

    # --- LLM review with retry ------------------------------------------

    async def _llm_review(
        self,
        call_site: str,
        deliverable: str,
        requirements: str,
    ) -> str | None:
        """Single LLM review. Returns feedback text or None on routing failure."""
        prompt = self._build_verify_prompt(call_site, deliverable, requirements)

        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                result = await self._router.route_call(
                    call_site,
                    [{"role": "user", "content": prompt}],
                )
                if result.success:
                    return result.content or ""
            except Exception:
                logger.error(
                    "Review routing exception for %s (attempt %d/%d)",
                    call_site, attempt, _MAX_RETRIES,
                    exc_info=True,
                )

            logger.warning(
                "Review routing failed for %s (attempt %d/%d)",
                call_site, attempt, _MAX_RETRIES,
            )

        return None

    # --- Feedback assessment --------------------------------------------

    @staticmethod
    def _feedback_verdict(feedback: str | None) -> str | None:
        """None is unavailable; a present response must carry one exact verdict."""
        if feedback is None:
            return None

        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        text = feedback.strip()
        match = _JSON_BLOCK_RE.fullmatch(text)
        if match:
            text = match.group(1).strip()
        try:
            data = json.loads(text, object_pairs_hook=unique_object)
        except (RecursionError, ValueError, TypeError):
            return "invalid"
        if isinstance(data, dict) and data.get("verdict") in ("pass", "fail"):
            return data["verdict"]
        return "invalid"

    @staticmethod
    def _assess_verdicts(
        fresh_verdict: str | None,
        adversarial_verdict: str | None,
    ) -> bool:
        """Only explicit pass verdicts or unavailable legs permit delivery."""
        return all(
            verdict in (None, "pass")
            for verdict in (fresh_verdict, adversarial_verdict)
        )

    def _assess_feedback(
        self,
        fresh_eyes: str | None,
        adversarial: str | None,
    ) -> bool:
        """Only explicit pass verdicts or unavailable legs permit delivery."""
        return self._assess_verdicts(
            self._feedback_verdict(fresh_eyes),
            self._feedback_verdict(adversarial),
        )

    # --- Prompt builders ------------------------------------------------

    @staticmethod
    def _build_plan_review_prompt(
        plan_content: str,
        task_description: str,
    ) -> str:
        return (
            "You are reviewing a task plan before it is submitted to an "
            "autonomous executor. Your job is to assess whether the plan "
            "is clear enough for the executor to act on.\n\n"
            "## What the Executor Already Handles\n\n"
            "Do NOT flag gaps in these areas — the executor manages them "
            "automatically, unless the task requirements explicitly specify "
            "such behavior:\n"
            "- **Timeouts and retries** — each step has configurable "
            "timeouts with automatic workaround recovery on failure\n"
            "- **Git worktrees** — code steps run in isolated worktrees, "
            "cleaned up automatically\n"
            "- **State machine** — task phases (reviewing → planning → "
            "executing → verifying → delivering) are managed by the engine\n"
            "- **Notifications** — Telegram alerts at each phase and on "
            "blockers\n"
            "- **Quality gates** — post-execution verification uses "
            "cross-vendor LLM review (fresh-eyes + adversarial)\n"
            "- **Failure escalation** — blocked steps are persisted to DB "
            "and escalated to the user\n"
            "- **Step decomposition** — the executor breaks high-level "
            "steps into typed sub-steps (research, code, analysis, "
            "synthesis, verification)\n\n"
            "## What You Should Review\n\n"
            "Focus on whether the plan gives the executor enough "
            "information to succeed:\n"
            "1. **Requirements clarity** — are the desired outcomes "
            "specific and unambiguous?\n"
            "2. **Success criteria** — are there testable conditions that "
            "define 'done'? This is critical.\n"
            "3. **Step feasibility** — can each step be accomplished by a "
            "CC session with standard tools (Read, Write, Edit, Bash, "
            "Grep, WebSearch)?\n"
            "4. **Missing context** — does the executor need information "
            "the plan doesn't provide (file paths, API details, "
            "credentials)?\n"
            "5. **Risks and failure modes** — are there foreseeable ways "
            "this could go wrong that the plan should address?\n"
            "6. **Scope** — is the task appropriately sized (max 8 steps "
            "after decomposition)?\n\n"
            "Steps should be written from the executor session's "
            "perspective — what the CC session will do, not what the user "
            "does.\n\n"
            "## Task Description\n"
            f"{task_description}\n\n"
            "## Plan\n"
            f"{plan_content}\n\n"
            "## Response Format\n"
            'Respond with a JSON object:\n'
            '{"passed": true/false, "gaps": ["list of genuine gaps"], '
            '"recommendations": ["list of recommendations"]}\n\n'
            "Only flag genuine gaps that would prevent the executor from "
            "completing the task. Do not flag infrastructure concerns the "
            "executor already handles, unless the task requirements explicitly "
            "require such behavior."
        )

    @staticmethod
    def _build_verify_prompt(
        call_site: str,
        deliverable: str,
        requirements: str,
    ) -> str:
        is_executor_review = call_site == _CALL_SITE_EXECUTOR_REVIEW
        role = (
            "an independent reviewer"
            if is_executor_review
            else "an adversarial critic trying to find flaws"
        )
        instruction = (
            "Review for correctness, completeness, and quality. "
            "Flag any issues you find."
            if is_executor_review
            else "Try hard to find flaws, gaps, edge cases, and "
                 "potential failures. Be thorough and skeptical."
        )
        # This reviewer is TEXT-ONLY (routed to an API model with no tools):
        # it sees only the reported deliverable below and has no filesystem,
        # shell, or tool access. A separate tool-capable verifier independently
        # confirms that files exist, tests pass, and URLs are live. Without
        # this scoping the model fabricates existence failures — e.g. blocking
        # a task because worktree-built files are "not in the main tree".
        scope = (
            "## Your access is limited — read this first\n"
            "You are a TEXT-ONLY reviewer with NO filesystem, shell, or tool "
            "access. You see only the reported deliverable below. A separate "
            "tool-capable verifier independently checks reality (that files "
            "exist, tests actually pass, URLs are live).\n"
            "- Assume the reported deliverable is factually accurate for this "
            "review. Do NOT fail it because you personally cannot confirm an "
            "artifact exists or that a step ran.\n"
            "- Do NOT judge WHERE artifacts live. Code is built in an isolated "
            "git worktree and delivered afterward; files being absent from the "
            "main tree / working tree is EXPECTED and is never a defect.\n"
            "- Judge only what the text supports: does the described work, if "
            "accurately reported, satisfy the requirements? Is the approach "
            "sound, complete, and internally correct? Flag genuine design, "
            "completeness, or correctness gaps — never unverifiable existence "
            "or execution claims.\n\n"
        )
        return (
            f"You are {role}. Evaluate whether the deliverable "
            "meets the requirements.\n\n"
            f"{scope}"
            "## Requirements\n"
            f"{requirements}\n\n"
            "## Deliverable\n"
            f"{deliverable}\n\n"
            "## Instructions\n"
            f"{instruction}\n\n"
            'Respond with a JSON object:\n'
            '{"verdict": "pass" or "fail", '
            '"issues": ["list of specific issues"], '
            '"feedback": "overall assessment"}'
        )

    @staticmethod
    def _build_active_verify_prompt(
        deliverable: str,
        requirements: str,
    ) -> str:
        """Build prompt for tool-capable adversarial verification.

        Unlike ``_build_verify_prompt`` (text-only API models), this
        prompt instructs the reviewer to USE TOOLS to verify claims.
        """
        return (
            "You are an adversarial verifier. Your job is to ACTIVELY CHECK "
            "whether the deliverable meets the requirements. Do not just read "
            "the summary -- use your tools to verify:\n\n"
            "- If a file should exist, READ the file and check its contents\n"
            "- If a URL should be live, FETCH the URL\n"
            "- If tests should pass, RUN the tests\n"
            "- If code was written, READ and REVIEW the actual code\n\n"
            "## Requirements\n"
            f"{requirements}\n\n"
            "## Reported Deliverable\n"
            f"{deliverable}\n\n"
            "## Instructions\n"
            "Verify each success criterion by checking the actual state. Be "
            "thorough and skeptical. Report what you found.\n\n"
            "Respond with JSON:\n"
            '{"verdict": "pass" or "fail",\n'
            ' "checks": [{"criterion": "...", "verified": true/false, '
            '"evidence": "..."}],\n'
            ' "issues": ["list of genuine failures"]}'
        )

    def _parse_plan_review(self, content: str) -> ReviewResult:
        """Parse the plan review LLM response into a ReviewResult."""
        text = content.strip()

        # Strip code fences
        match = _JSON_BLOCK_RE.search(text)
        if match:
            text = match.group(1).strip()

        with contextlib.suppress(
            RecursionError, json.JSONDecodeError, ValueError, TypeError,
        ):
            data = json.loads(text)
            if isinstance(data, dict):
                return ReviewResult(
                    passed=bool(data.get("passed", True)),
                    gaps=(
                        data["gaps"]
                        if isinstance(data.get("gaps"), list)
                        else []
                    ),
                    recommendations=(
                        data["recommendations"]
                        if isinstance(data.get("recommendations"), list)
                        else []
                    ),
                )

        # Unparseable -- pass through with the raw snippet
        logger.warning(
            "Could not parse plan review response, passing plan through",
        )
        return ReviewResult(
            passed=True,
            recommendations=[content[:200]],
        )
