"""Ego session — ephemeral CC session with tool access.

Orchestrates: context assembly → CC invocation → output parsing →
cycle storage → proposal creation → follow-up recording.

Each ego cycle is a fresh CC session (no --resume). The system prompt
contains ONLY the static per-ego identity (USER_EGO_SESSION.md or
GENESIS_EGO_SESSION.md), making it fully cacheable. Operational context
is injected via the user message. Durable knowledge lives in the memory
system (memory_store/recall).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.autonomy.autonomous_dispatch import AutonomousDispatchRequest
from genesis.autonomy.proposal_gate import gate_failure_is_blocking
from genesis.cc.transient_retry import run_with_overload_retry
from genesis.cc.types import (
    CCInvocation,
    CCModel,
    EffortLevel,
    SessionType,
    background_session_dir,
)
from genesis.db.crud import ego as ego_crud
from genesis.ego.types import (
    INFORMATIONAL_ACTION_TYPES,
    NEUTRAL_STATUS,
    EgoConfig,
    EgoCycle,
    partition_informational,
)
from genesis.observability.session_context import set_session_id as _set_obs_session
from genesis.observability.spans import SpanKind, start_span

if TYPE_CHECKING:
    import aiosqlite

    from genesis.cc.direct_session import DirectSessionRunner
    from genesis.cc.protocol import AgentProvider
    from genesis.cc.session_manager import SessionManager
    from genesis.ego.compaction import CompactionEngine
    from genesis.ego.context import EgoContextBuilder
    from genesis.ego.dispatch import EgoDispatcher
    from genesis.ego.focus import FocusResult
    from genesis.ego.proposals import ProposalWorkflow
    from genesis.ego.signals import EgoSignal
    from genesis.observability.events import GenesisEventBus

logger = logging.getLogger(__name__)

# Fallback call-site LABEL only (used as the record_last_run tag when an
# EgoSession is built without an explicit call_site; live callers always pass
# 7_user_ego_cycle / 7_genesis_ego_cycle). Ego dispatches via CCInvocation, not
# route_call, so this is never a routed id — it just must be a live label so a
# no-arg session can't resurrect the removed 7_ego_cycle phantom in the monitor.
_DEFAULT_CALL_SITE = "7_genesis_ego_cycle"
_DEFAULT_FOCUS_SUMMARY_KEY = "ego_focus_summary"

# Action_types that are applied + marked 'executed' by their resolution handler
# at approval time and must NEVER be auto-dispatched as a background session.
# Single source of truth for BOTH dispatch paths (the approved-sweep and the
# execution-briefs path). cognitive_variant_promotion (Evo prompt promotion) is
# also hard-blocked by the autonomy domain gate (SELF_MODIFY) — this is
# defense-in-depth that holds even if that gate is absent or fails open.
_NEVER_DISPATCH_ACTION_TYPES = (
    "autonomy_earnback",
    "goal_status_change",
    "cell_promotion",
    "cognitive_variant_promotion",
    # The informational eval types (j9_regression, gauntlet_regression) are
    # acknowledge-only — their handlers mark them 'executed' on approval with no
    # side-effect. Sourced from the single INFORMATIONAL_ACTION_TYPES constant so
    # the dispatch blocklist and the approval-queue exclusion never drift apart.
    *INFORMATIONAL_ACTION_TYPES,
)

# MCP tools the ego CYCLE session must never call directly. In-cycle goal
# mutation goes through the parsed-output path (source_tag-gated, validated,
# audited) — never the foreground goal tools: ego_goal_create stamps
# origin='user' (masquerading as a user directive), ego_goal_update can
# mutate ANY goal with no approval gate, and ego_goal_progress writes
# progress_notes AND refreshes updated_at — silently resetting the user's
# staleness-review clock (Codex P1, PR #1093). Foreground CC sessions keep
# all of them (user-authorized surface). Only truly read-only goal tools
# (ego_goal_list) stay available in-cycle.
_EGO_CYCLE_DISALLOWED_TOOLS = (
    "mcp__genesis-health__ego_goal_create",
    "mcp__genesis-health__ego_goal_update",
    "mcp__genesis-health__ego_goal_progress",
    # Settled decisions are USER rulings. The ego cycle must not record,
    # reaffirm, or — above all — supersede one (same no-approval-gate risk
    # class as the goal tools above). Capture happens in user-facing
    # sessions (conversation, resolution paths), never inside a cycle.
    "mcp__genesis-health__ego_decision",
    # Directives and proposal resolution are USER authority — both stamp
    # source="user" on what they create (a directive; a withdrawn -> re-validation
    # directive). The ego cycle must never forge either. Belt to the per-tool
    # is_dispatched_session_env() gate's suspenders.
    "mcp__genesis-health__ego_directive",
    "mcp__genesis-health__ego_proposal_resolve",
)

# Per-cycle cap on autonomous own-goal creations (genesis ego). One per cycle
# keeps the lane's growth rate bounded and reviewable; the global bound is
# config.max_active_ego_goals (active own goals).
_MAX_OWN_GOAL_CREATIONS_PER_CYCLE = 1


class CycleBlockedError(Exception):
    """Raised when the ego cycle is blocked by an approval gate.

    This is a gate, not a failure -- the circuit breaker should NOT
    count it toward consecutive failures.
    """


class EgoSession:
    """Ephemeral CC session for ego thinking cycles.

    One instance is created at runtime startup and reused across cycles.
    Each cycle creates a fresh CC session (no --resume). The system
    prompt is the static identity only (cacheable); operational context
    goes in the user message.

    The class is ego-generic: both the user ego and Genesis ego share
    this infrastructure. The caller configures identity via
    ``prompt_path``, ``call_site``, etc.
    """

    def __init__(
        self,
        *,
        invoker: AgentProvider,
        session_manager: SessionManager,
        compaction_engine: CompactionEngine,
        context_builder: EgoContextBuilder,
        proposal_workflow: ProposalWorkflow,
        dispatcher: EgoDispatcher,
        config: EgoConfig,
        db: aiosqlite.Connection,
        event_bus: GenesisEventBus | None = None,
        direct_session_runner: DirectSessionRunner | None = None,
        mcp_config_path: str | None = None,
        prompt_path: Path | None = None,
        call_site: str | None = None,
        # Legacy param accepted for backward compat; no longer used.
        session_id_key: str | None = None,
        focus_summary_key: str | None = None,
        source_tag: str | None = None,
        # Unified cognitive loop — optional router for focus selector (PR 1).
        # Wired in PR 2 via init/ego.py. When None, focus selection
        # falls back to highest-priority signal (no LLM call).
        router: object | None = None,
    ) -> None:
        self._invoker = invoker
        self._session_manager = session_manager
        self._compaction = compaction_engine
        self._context_builder = context_builder
        self._proposals = proposal_workflow
        self._dispatcher = dispatcher
        self._config = config
        self._db = db
        self._event_bus = event_bus
        self._direct_session_runner = direct_session_runner
        self._autonomous_dispatcher = None
        self._proposal_gate = None
        self._outreach_pipeline = None
        # Questions channel (ask-user): reply → reactive signal routing +
        # strong refs for the in-flight delivery tasks.
        self._reply_signal_sink = None
        self._question_tasks: set[asyncio.Task] = set()
        self._mcp_config_path = mcp_config_path
        self._call_site = call_site or _DEFAULT_CALL_SITE
        self._focus_summary_key = focus_summary_key or _DEFAULT_FOCUS_SUMMARY_KEY
        self._source_tag = source_tag or "ego_cycle"
        self._router = router  # For unified cognitive loop focus selector
        self._focus_selector = None  # Lazy-init in _perceive
        self._sweep_lock = asyncio.Lock()
        self._last_realist_cost_usd = 0.0  # accumulated by _filter_proposals
        self._last_reconcile_cost_usd = 0.0  # accumulated by _reconcile_drafts
        # Cache the static system prompt (read once, not every cycle).
        # Fail loud: a missing per-ego prompt must never silently degrade
        # to a placeholder identity (the legacy identity/EGO_SESSION.md
        # fallback was removed).
        if prompt_path is None:
            raise RuntimeError(
                "EgoSession requires an explicit prompt_path (e.g. "
                "identity/USER_EGO_SESSION.md or "
                "identity/GENESIS_EGO_SESSION.md) — the legacy "
                "identity/EGO_SESSION.md default was removed."
            )
        if not prompt_path.exists():
            raise RuntimeError(
                f"Ego prompt not found at {prompt_path} — refusing to run "
                "with a placeholder identity. Restore the prompt file or "
                "fix the configured prompt_path."
            )
        self._static_prompt = prompt_path.read_text()
        # Prompt versioning: hash the static prompt for outcome linkage
        from genesis.db.crud.prompt_versions import compute_prompt_hash
        self._prompt_hash = compute_prompt_hash(self._static_prompt)
        self._prompt_version_recorded = False

    def set_autonomous_dispatcher(self, dispatcher: object) -> None:
        self._autonomous_dispatcher = dispatcher

    def set_proposal_gate(self, gate: object) -> None:
        """Inject the ProposalDispatchGate for evaluating proposals at dispatch.

        The gate is opaque to the ego — it silently blocks proposals that
        exceed the current autonomy level for their action domain.
        """
        self._proposal_gate = gate

    def set_outreach_pipeline(self, pipeline: object) -> None:
        """Inject the OutreachPipeline for ego notification delivery.

        Late-binding because the outreach pipeline may not be available at
        EgoSession construction time (same pattern as autonomous_dispatcher).
        """
        self._outreach_pipeline = pipeline

    # -- Public API --------------------------------------------------------

    async def run_unified_cycle(
        self,
        signals: list[EgoSignal],
        *,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> EgoCycle | None:
        """Execute one ego cycle (traced).

        Opens an ``ego.cycle`` span so the LLM/CC spans this cycle triggers nest
        under it. Best-effort — a no-op when capture is disabled; never alters
        ego behavior. A gate-blocked cycle (CycleBlockedError) closes the span
        with error status and re-raises, unchanged.

        The cycle's session ends with this call, however it ends: the failure
        counts it still owes are flushed and the caller's session is restored
        (#5141). The inner cycle sets its session with ``set_session_id``, so
        without this scope it had no end to hook.
        """
        from genesis.cc.invoker import flushing_session_failure_counts

        with start_span(
            "ego.cycle",
            SpanKind.OPERATION,
            attributes={"signals": len(signals)},
        ) as span:
            async with flushing_session_failure_counts():
                result = await self._run_unified_cycle_inner(
                    signals,
                    model_override=model_override,
                    effort_override=effort_override,
                )
            with contextlib.suppress(Exception):
                span.set_attr("produced_cycle", result is not None)
            return result

    async def _run_unified_cycle_inner(
        self,
        signals: list[EgoSignal],
        *,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> EgoCycle | None:
        """Execute one ego cycle via the perceive→think→act→learn pipeline.

        Entry point for all ego cycles via the unified cognitive loop.

        Parameters
        ----------
        signals:
            List of ``EgoSignal`` objects drained from the SignalQueue.
        model_override:
            Override model selection (takes precedence over config).
        effort_override:
            Override effort level (e.g. morning report uses "low").

        Returns the stored EgoCycle, or None if perception found nothing
        actionable or the CC invocation failed.

        Raises:
            CycleBlockedError: Approval gate blocked the cycle.
        """
        if not signals:
            return None

        # 1. PERCEIVE — focus selection
        focus = await self._perceive(signals)
        if focus is None:
            return None

        # 2. THINK — context, prompt, invoke

        # Context assembly with focus-based section weights.
        # Weights come from the focus selector's lookup table (focus.py).
        # Sections marked "skip" are omitted, "light" get 1-2 line summaries,
        # "always" sections (user_model, intentions, directives, output_contract)
        # are never skipped.
        dynamic_context = await self._compaction.assemble_context(
            context_builder=self._context_builder,
            context_weights=focus.context_weights if focus else None,
            focus_id=focus.focus_id if focus else None,
            # Same tag store_cycle() writes as ego_source, so the
            # "previous assessment" read is this ego's own last cycle.
            ego_source=self._source_tag,
        )

        # Focus-specific prompt
        user_prompt = self._build_focused_prompt(
            dynamic_context=dynamic_context,
            focus=focus,
        )

        # Model + effort from config, with signal-based overrides
        model = CCModel(model_override or self._config.model)
        try:
            effort = EffortLevel(effort_override or self._config.default_effort)
        except ValueError:
            logger.warning("Invalid effort_override %r — using default", effort_override)
            effort = EffortLevel(self._config.default_effort)

        # System prompt is identity ONLY (cacheable)
        # Record prompt version on first use
        if not self._prompt_version_recorded and self._db is not None:
            try:
                from genesis.db.crud.prompt_versions import record_version
                await record_version(
                    self._db,
                    prompt_hash=self._prompt_hash,
                    call_site="ego_cycle",
                    content_preview=self._static_prompt[:200],
                )
                self._prompt_version_recorded = True
            except Exception:
                logger.debug("Failed to record ego prompt version", exc_info=True)
        system_prompt = self._static_prompt

        # Build invocation — ephemeral (no resume)
        invocation = CCInvocation(
            prompt=user_prompt,
            expect_output=True,  # silent-cap detection (cognitive, always emits text)
            model=model,
            effort=effort,
            resume_session_id=None,
            append_system_prompt=True,
            system_prompt=system_prompt,
            timeout_s=2400,
            skip_permissions=True,
            working_dir=background_session_dir(),
            mcp_config=self._mcp_config_path,
            disallowed_tools=list(_EGO_CYCLE_DISALLOWED_TOOLS),
            caller_tag=self._cc_caller_tag("cycle"),
            report_status=True,
        )

        # Autonomous dispatch check
        output = None
        session_id: str | None = None
        if self._autonomous_dispatcher is not None:
            decision = await self._autonomous_dispatcher.route(
                AutonomousDispatchRequest(
                    subsystem="ego",
                    policy_id=self._source_tag,
                    action_label=self._source_tag.replace("_", " "),
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    cli_invocation=invocation,
                    dispatch_mode="cli",
                    cli_fallback_allowed=True,
                    approval_required_for_cli=True,
                    approval_key_stable=True,
                ),
            )
            if decision.mode == "blocked":
                logger.warning("Ego unified cycle blocked: %s", decision.reason)
                raise CycleBlockedError(decision.reason or "approval pending")

        if output is None:
            try:
                sess = await self._session_manager.create_background(
                    session_type=SessionType.BACKGROUND_TASK,
                    model=model,
                    effort=effort,
                    source_tag=self._source_tag,
                )
                session_id = sess["id"]
                _set_obs_session(session_id)
            except Exception:
                logger.error(
                    "Failed to create ego background session (unified)",
                    exc_info=True,
                )
                return None

            try:
                # Below route(): an overload re-runs this same approved
                # dispatch; the approval gate is never consulted again.
                output = await run_with_overload_retry(self._invoker, invocation)
            except Exception:
                logger.error("Ego CC invocation failed (unified)", exc_info=True)
                try:
                    await self._session_manager.fail(
                        session_id, reason="CC invocation error",
                    )
                except Exception:
                    logger.error("Session fail() also errored", exc_info=True)
                return None

        if output.is_error:
            logger.error(
                "Ego CC session returned error (unified): %s",
                output.error_message,
            )
            if session_id is not None:
                try:
                    await self._session_manager.fail(
                        session_id, reason=output.error_message,
                    )
                except Exception:
                    logger.error("Session fail() also errored", exc_info=True)
            return None

        # 3. ACT — shared output processing
        cycle = await self._process_cycle_output(output, model, session_id)

        # 4. LEARN — record cycle outcome
        await self._record_cycle_outcome(cycle, focus)

        # 5. Goal review post-processing: surface status recommendation
        if focus.focus_type == "goal_review" and focus.focus_id:
            try:
                parsed_output = self._parse_output(cycle.output_text)
                if parsed_output:
                    goal_rec = parsed_output.get("goal_status_recommendation")
                    if goal_rec and goal_rec != "continue":
                        await self._surface_goal_recommendation(
                            goal_id=focus.focus_id,
                            recommendation=goal_rec,
                            assessment=parsed_output.get(
                                "goal_assessment", ""
                            ),
                        )
            except Exception:
                logger.warning(
                    "Goal recommendation post-processing failed",
                    exc_info=True,
                )

        return cycle

    async def _perceive(self, signals: list[EgoSignal]) -> FocusResult | None:
        """Focus selection — perceive phase of the unified cognitive loop.

        Returns a FocusResult or None if no actionable signals.
        """
        from genesis.ego.focus import FocusResult, FocusSelector

        if not signals:
            return None

        # Lazy-init focus selector
        if self._focus_selector is None:
            if self._router is not None:
                self._focus_selector = FocusSelector(self._router)
            else:
                # No router → always return highest-priority signal directly.
                # This is the expected state in PR 1 (router wired in PR 2).
                sig = signals[0]
                weights = FocusSelector.get_context_weights(sig.focus_category)
                return FocusResult(
                    focus_type=sig.focus_category,
                    focus_id=sig.focus_id,
                    rationale="direct selection (no router available)",
                    signals_consumed=[s.id for s in signals],
                    context_weights=weights,
                )

        # Fetch recent focuses from ego_cycle_outcomes for context
        recent_focuses: list[dict[str, str]] = []
        try:
            # Scoped to this ego: both egos share ego_cycle_outcomes, and an
            # unscoped read tells this ego to avoid the OTHER ego's picks.
            rows = await ego_crud.list_cycle_outcomes(
                self._db, limit=5, ego_source=self._source_tag,
            )
            recent_focuses = [
                {
                    "focus_type": r.get("focus_type", ""),
                    "focus_id": r.get("focus_id", ""),
                    "rationale": r.get("perception_rationale", ""),
                    "created_at": r.get("created_at", ""),
                }
                for r in rows
            ]
        except Exception:
            # Table may not exist yet (migration not applied),
            # or no data yet. Both are fine.
            logger.debug("No recent focuses available", exc_info=True)

        return await self._focus_selector.select(signals, recent_focuses)

    async def _record_cycle_outcome(
        self,
        cycle: EgoCycle,
        focus: FocusResult,
    ) -> None:
        """Record cycle outcome for the Learn phase (ego_cycle_outcomes table)."""
        try:
            proposals = json.loads(cycle.proposals_json) if cycle.proposals_json else []
            # GROUNDWORK(unified-loop-dispatches): num_dispatches is always 0
            # here because dispatch count isn't known at cycle-completion time.
            # PR 2+ should wire the on_end hook to update this column after
            # dispatched sessions complete.
            await ego_crud.create_cycle_outcome(
                self._db,
                cycle_id=cycle.id,
                focus_type=focus.focus_type,
                focus_id=focus.focus_id,
                num_proposals=len(proposals),
                signals_consumed=json.dumps(focus.signals_consumed),
                perception_rationale=focus.rationale,
                perceive_cost_usd=focus.perceive_cost_usd,
                assessment=getattr(self, "_last_goal_assessment", None),
            )
        except Exception:
            logger.warning(
                "Failed to record cycle outcome for %s",
                cycle.id,
                exc_info=True,
            )

    async def _process_own_goal_creations(
        self, creations: list[dict], cycle_id: str,
    ) -> None:
        """Create genesis_ego-owned goals from the cycle's parsed output.

        THE trusted creation path (PR-3b) — the only code that stamps
        ``origin='genesis_ego'``. Trust argument: the input is the genesis
        ego cycle's own LLM output (single construction site in
        runtime/init/ego.py, single run_unified_cycle caller under the
        cadence lock), never caller/tool input — the MCP surface refuses an
        origin argument by design. Guards, in order:

        1. source_tag gate — only the genesis ego cycle owns this lane.
        2. Per-cycle cap (_MAX_OWN_GOAL_CREATIONS_PER_CYCLE) and global
           active cap (config.max_active_ego_goals).
        3. Similarity dedupe across active+paused goals of BOTH origins —
           an own goal must never shadow-duplicate a user goal, and pausing
           an own goal doesn't reopen the door to recreating it.

        Every creation is audited via a goal_autonomous_action observation —
        user-visible by default (the type is deliberately NOT in
        INTERNAL_OBS_TYPES) — and counted in the morning report's own-goals
        line. Dropped entries are logged, never silent.
        """
        if self._source_tag != "genesis_ego_cycle":
            logger.warning(
                "own_goal_creations ignored: emitted by %s, not the genesis "
                "ego cycle (%d entr%s dropped)",
                self._source_tag, len(creations),
                "y" if len(creations) == 1 else "ies",
            )
            return

        import uuid

        from genesis.db.crud import observations as obs_crud
        from genesis.db.crud import user_goals as goals_crud

        try:
            counts = await goals_crud.count_by_status(
                self._db, origin="genesis_ego",
            )
            active = counts.get("active", 0)
            cap = getattr(self._config, "max_active_ego_goals", 5)
            created = 0
            for entry in creations:
                title = entry.get("title") or "?"
                if created >= _MAX_OWN_GOAL_CREATIONS_PER_CYCLE:
                    logger.info(
                        "own_goal_creations: per-cycle cap (%d) reached — "
                        "'%s' dropped (re-emit next cycle if still needed)",
                        _MAX_OWN_GOAL_CREATIONS_PER_CYCLE, title[:60],
                    )
                    continue
                if active + created >= cap:
                    logger.info(
                        "own_goal_creations: active own-goal cap (%d) "
                        "reached — '%s' dropped", cap, title[:60],
                    )
                    continue
                duplicate = await goals_crud.find_similar(
                    self._db, title, statuses=("active", "paused"),
                    # Shadow-duplicate protection must see the WHOLE live
                    # goal set, not the 50 newest (Codex P2, PR #1094).
                    limit=1000,
                )
                if duplicate:
                    logger.info(
                        "own_goal_creations: '%s' too similar to existing "
                        "goal %s ('%s') — dropped", title[:60],
                        duplicate["id"][:12],
                        (duplicate.get("title") or "?")[:60],
                    )
                    continue

                goal_id = await goals_crud.create(
                    self._db,
                    title=title,
                    category=entry["category"],
                    description=entry.get("description"),
                    priority=entry.get("priority", "medium"),
                    goal_type=entry.get("goal_type", "milestone"),
                    cadence_days=entry.get("cadence_days"),
                    evidence_source=f"ego_cycle:{cycle_id}",
                    origin="genesis_ego",
                )
                created += 1
                logger.info(
                    "Autonomously created own goal %s: '%s' (%s, %s)",
                    goal_id[:12], title[:60], entry["category"],
                    entry.get("priority", "medium"),
                )
                try:
                    desc = entry.get("description")
                    await obs_crud.create(
                        self._db,
                        id=str(uuid.uuid4()),
                        source=self._source_tag,
                        type="goal_autonomous_action",
                        content=(
                            f"Autonomously created own goal '{title}' "
                            f"({entry['category']}, priority "
                            f"{entry.get('priority', 'medium')}). Ego-created "
                            f"(origin=genesis_ego) — user goals are never "
                            f"touched autonomously."
                            + (f" Description: {desc[:300]}" if desc else "")
                        ),
                        priority="medium",
                        category="goal_review",
                        created_at=datetime.now(UTC).isoformat(),
                    )
                except Exception:
                    logger.warning(
                        "Failed to write own-goal-creation audit observation",
                        exc_info=True,
                    )
        except Exception:
            logger.warning(
                "own_goal_creations processing failed", exc_info=True,
            )

    async def _process_own_goal_reviews(self, reviews: list[dict]) -> None:
        """Apply the genesis ego's review verdicts on its OWN goals.

        Own-lane only: an entry referencing a non-genesis_ego goal is
        skipped and logged — this channel never converts into a user-facing
        proposal (user goals keep their own goal_review pipeline).
        pause/deprioritize route through _propose_goal_status_change, whose
        origin+source_tag double gate direct-applies for genuine own goals
        (#1086); ``continue`` is a no-op; ``close`` surfaces a passive
        observation — terminal calls stay the user's, for every goal.
        """
        if self._source_tag != "genesis_ego_cycle":
            logger.warning(
                "own_goal_reviews ignored: emitted by %s, not the genesis "
                "ego cycle (%d entr%s dropped)",
                self._source_tag, len(reviews),
                "y" if len(reviews) == 1 else "ies",
            )
            return

        from genesis.db.crud import user_goals as goals_crud

        for entry in reviews:
            goal_id = entry["goal_id"]
            recommendation = entry["recommendation"]
            if recommendation == "continue":
                continue
            try:
                goal = await goals_crud.get_by_id(self._db, goal_id)
                if not goal or (goal.get("origin") or "user") != "genesis_ego":
                    logger.warning(
                        "own_goal_reviews: %s is not an ego-owned goal — "
                        "skipped (user goals keep the goal_review pipeline)",
                        goal_id[:12],
                    )
                    continue
                assessment = entry.get("assessment")
                assessment = (
                    assessment[:500] if isinstance(assessment, str) else ""
                )
                await self._surface_goal_recommendation(
                    goal_id=goal_id,
                    recommendation=recommendation,
                    assessment=assessment,
                )
            except Exception:
                logger.warning(
                    "own_goal_reviews: failed for %s", goal_id[:12],
                    exc_info=True,
                )

    async def _surface_goal_recommendation(
        self,
        *,
        goal_id: str,
        recommendation: str,
        assessment: str,
    ) -> None:
        """Route the ego's goal status recommendation to the user.

        The reversible recommendations (``pause`` / ``deprioritize``) become
        an *approvable* ``goal_status_change`` proposal applied ONLY on user
        approval (see ``ego/goal_actions.py``) — with ONE additive-autonomy
        exception: a goal the genesis ego itself created
        (``origin='genesis_ego'``), reviewed from the genesis ego cycle, is
        paused/deprioritized directly with an audit observation instead of a
        proposal (see ``_propose_goal_status_change``). User-origin goals are
        NEVER mutated autonomously. Terminal/other recommendations (``close``
        → achieve vs abandon) stay a passive observation — that call is
        genuinely the user's, for every goal.
        """
        if recommendation in ("pause", "deprioritize"):
            await self._propose_goal_status_change(
                goal_id=goal_id,
                recommendation=recommendation,
                assessment=assessment,
            )
            return

        import uuid

        from genesis.db.crud import observations as obs_crud

        try:
            from genesis.db.crud import user_goals

            goal = await user_goals.get_by_id(self._db, goal_id)
            title = (goal.get("title") or "?") if goal else "?"
            content = (
                f"Goal review recommendation for '{title}': "
                f"**{recommendation}**\n\n"
                f"Assessment: {assessment[:500]}"
            )
            await obs_crud.create(
                self._db,
                id=str(uuid.uuid4()),
                # Provenance: whichever ego cycle produced the review —
                # hardcoding "user_ego" misattributed genesis-cycle output.
                source=self._source_tag,
                type="goal_recommendation",
                content=content,
                priority="medium",
                category="goal_review",
                created_at=datetime.now(UTC).isoformat(),
            )
            logger.info(
                "Goal recommendation surfaced: %s → %s",
                goal_id[:12],
                recommendation,
            )
        except Exception:
            logger.warning(
                "Failed to surface goal recommendation", exc_info=True,
            )

    async def _propose_goal_status_change(
        self,
        *,
        goal_id: str,
        recommendation: str,
        assessment: str,
    ) -> None:
        """Create an approvable ``goal_status_change`` proposal (recommend-only).

        Delivered out-of-band via the proposal workflow (``create_batch`` +
        ``send_digest``), bypassing the realist gate — mirrors how autonomy
        earn-back proposals are surfaced. The change is applied ONLY when the
        user approves the proposal (``ego/goal_actions.py``) — except for the
        additive-autonomy case: a ``genesis_ego``-origin goal reviewed from
        the genesis ego cycle is applied directly (``_apply_own_goal_change``)
        with an audit observation, no proposal. The approval gates themselves
        are untouched; the ego skips proposal CREATION only for its own
        additive artifacts, and only for reversible changes.
        """
        try:
            from genesis.db.crud import user_goals

            # Anti-spam: don't stack a second status-change proposal on a goal
            # that already has one open (pending or awaiting dispatch-approval).
            if await ego_crud.has_open_goal_status_change(self._db, goal_id):
                logger.info(
                    "goal_status_change already open for %s — skipping",
                    goal_id[:12],
                )
                return

            goal = await user_goals.get_by_id(self._db, goal_id)
            title = (goal.get("title") or "?") if goal else "?"

            if recommendation == "pause":
                change, value, verb = "status", "paused", "Pause"
            else:  # deprioritize — drop priority one notch (reversible)
                current = (goal.get("priority") or "medium") if goal else "medium"
                lower = {
                    "critical": "high", "high": "medium",
                    "medium": "low", "low": "low",
                }
                value, change, verb = lower.get(current, "low"), "priority", "Deprioritize"

            # Additive autonomy (2026-07-16): the genesis ego pauses/
            # deprioritizes a goal IT created without a proposal. Both gates
            # must hold: goal.origin='genesis_ego' (never a user directive —
            # origin is immutable, stamped at create) AND this is the genesis
            # ego cycle ("its OWN goals" — a user-ego recommendation on an
            # ego goal still proposes). Reversible changes only; close/
            # priority-increase/delete have no autonomous path.
            origin = ((goal.get("origin") if goal else None) or "user")
            if origin == "genesis_ego" and self._source_tag == "genesis_ego_cycle":
                await self._apply_own_goal_change(
                    goal_id=goal_id, title=title, change=change,
                    value=value, verb=verb, assessment=assessment,
                )
                return

            prop = {
                "action_type": "goal_status_change",
                "action_category": "goal_management",
                "content": (
                    f"{verb} goal '{title}'.\n\n"
                    f"Assessment: {assessment[:400]}\n\n"
                    f"Approve to apply ({change} → {value}); reject to keep as-is."
                ),
                "rationale": (
                    "Goal-review recommendation on a stale/stuck goal. "
                    "Recommend-only — applied only if you approve."
                ),
                "confidence": 0.7,
                "urgency": "low",
                "goal_id": goal_id,
                "expected_outputs": {"change": change, "value": value},
            }

            batch_id, ids, _ = await self._proposals.create_batch(
                [prop], ego_source=self._source_tag,
            )
            if ids:
                await self._proposals.send_digest(
                    batch_id, ego_source=self._source_tag,
                )
                logger.info(
                    "Goal status-change proposal surfaced: %s %s→%s",
                    goal_id[:12], change, value,
                )
        except Exception:
            logger.warning(
                "Failed to surface goal status-change proposal", exc_info=True,
            )

    async def _apply_own_goal_change(
        self,
        *,
        goal_id: str,
        title: str,
        change: str,
        value: str,
        verb: str,
        assessment: str,
    ) -> None:
        """Directly apply a pause/deprioritize to a genesis_ego-owned goal.

        The additive-autonomy path (2026-07-16): no proposal is created, but
        the action is audited — an observation records what was applied and
        why, and surfaces to the user via the morning report's unsurfaced-
        observation pipeline (the type is deliberately NOT in
        INTERNAL_OBS_TYPES — visibility, NOT an approval prompt). Reuses goal_actions' validated
        value sets so the autonomous path can never apply a value the gated
        path couldn't. Reversible by the user at any time (resume/re-raise
        via ego_goal_update).
        """
        import uuid

        from genesis.db.crud import observations as obs_crud
        from genesis.db.crud import user_goals as goals_crud
        from genesis.ego.goal_actions import _VALID_PRIORITY, _VALID_STATUS

        valid = _VALID_STATUS if change == "status" else _VALID_PRIORITY
        if change not in ("status", "priority") or value not in valid:
            logger.warning(
                "Autonomous goal change rejected (invalid %s=%r) for %s",
                change, value, goal_id[:12],
            )
            return

        applied = await goals_crud.update(self._db, goal_id, **{change: value})
        if not applied:
            logger.warning(
                "Autonomous goal change: update failed for %s", goal_id[:12],
            )
            return

        logger.info(
            "Autonomously applied %s to own goal %s (%s → %s)",
            verb.lower(), goal_id[:12], change, value,
        )
        try:
            await obs_crud.create(
                self._db,
                id=str(uuid.uuid4()),
                source=self._source_tag,
                type="goal_autonomous_action",
                content=(
                    f"Autonomously applied {verb.lower()} to own goal "
                    f"'{title}' ({change} → {value}). The goal is ego-created "
                    f"(origin=genesis_ego); user goals are never touched "
                    f"autonomously. Assessment: {assessment[:400]}"
                ),
                priority="medium",
                category="goal_review",
                created_at=datetime.now(UTC).isoformat(),
            )
        except Exception:
            logger.warning(
                "Failed to write autonomous goal-change audit observation",
                exc_info=True,
            )

    # -- Output processing --------------------------------------------------

    async def _process_cycle_output(
        self,
        output: object,
        model: CCModel,
        session_id: str | None,
    ) -> EgoCycle:
        """Post-invocation processing for ego cycles.

        Handles: parse → focus sanitize → store cycle → complete session →
        record last_run → realist gate → proposals → table/withdraw/unboard →
        execution briefs → follow-ups → directives → knowledge → escalations.

        Parameters
        ----------
        output:
            CC output object with .text, .cost_usd, .input_tokens, etc.
        model:
            CCModel used for the invocation (fallback for model_used).
        session_id:
            Background session ID, or None if dispatched via autonomous route.
        """
        # 6. Parse output
        parsed = self._parse_output(output.text)

        # 6b. (Removed) Focus sanitization no longer needed — focus_summary
        # is system-computed from DB state, not ego-authored. The ego's
        # output focus is logged in ego_cycles for audit but not persisted
        # to ego_state. See computed_focus.py.

        # 7. Store cycle (realist cost added below after _filter_proposals)
        self._last_realist_cost_usd = 0.0
        focus = parsed.get("focus_summary", "") if parsed else ""
        proposals_json = json.dumps(parsed.get("proposals", [])) if parsed else "[]"
        cycle = EgoCycle(
            output_text=output.text,
            proposals_json=proposals_json,
            focus_summary=focus,
            model_used=output.model_used or model.value,
            cost_usd=output.cost_usd,
            input_tokens=output.input_tokens,
            output_tokens=output.output_tokens,
            duration_ms=output.duration_ms,
            ego_source=self._source_tag,
        )
        await self._compaction.store_cycle(cycle)

        if session_id is not None:
            # Output the cycle could not read is a failed cycle, whatever the
            # session reported; otherwise its own report decides.
            from genesis.cc import final_status

            if parsed is None:
                outcome, reason = "failed", "unparseable_output"
            else:
                outcome, reason = final_status.outcome_of_output(output)
            await self._session_manager.complete(
                session_id,
                cost_usd=output.cost_usd,
                input_tokens=output.input_tokens,
                output_tokens=output.output_tokens,
                outcome=outcome,
                outcome_reason=reason,
            )

            # 8. Record last run for neural monitor
            try:
                from genesis.observability.call_site_recorder import record_last_run

                await record_last_run(
                    self._db,
                    self._call_site,
                    provider="cc",
                    model_id=output.model_used or model.value,
                    response_text=output.text[:500] if output.text else "",
                    input_tokens=output.input_tokens,
                    output_tokens=output.output_tokens,
                )
            except Exception:
                logger.warning("Failed to record ego last_run", exc_info=True)

        # 8b. Extract goal_assessment for Learn phase (goal_review cycles).
        # Stored in ego_cycle_outcomes.assessment by _record_cycle_outcome().
        self._last_goal_assessment = (
            parsed.get("goal_assessment") if parsed else None
        )

        # 9. Process proposals
        if parsed:
            proposals = parsed.get("proposals", [])
            # PR-5 reconcile stage (observe-only): match drafts against the
            # pending board + covered-work and LOG verdicts. Applies nothing
            # (verdict application lands in PR-6); returns drafts unchanged.
            proposals = await self._reconcile_drafts(proposals)
            # Cost observability for the reconcile CC call (mirrors the
            # realist cost line); tracked via logging since EgoCycle is frozen.
            if self._last_reconcile_cost_usd > 0:
                logger.info(
                    "Reconcile cost: $%.4f (ego cycle: $%.4f)",
                    self._last_reconcile_cost_usd,
                    cycle.cost_usd,
                )
            # communication_decision is intentionally per-cycle and NOT
            # persisted to ego_state. It controls THIS cycle's delivery only.
            comm_decision = parsed.get("communication_decision", "send_digest")
            if proposals:
                # Realist ALWAYS runs — no blanket directive bypass. The
                # directive-scoped exemption is applied INSIDE the realist:
                # active critical/high directives are shown to it, and it
                # suspends zombie/duplicate rejection only for drafts that
                # actually address one (see _filter_proposals). Feasibility,
                # actionability, and domain-boundary checks always apply.
                proposals = await self._filter_proposals(proposals)
                # Log realist cost for observability (cycle dataclass is frozen,
                # so cost is tracked via logging; negligible vs ego cycle cost)
                if self._last_realist_cost_usd > 0:
                    logger.info(
                        "Realist cost: $%.4f (ego cycle: $%.4f)",
                        self._last_realist_cost_usd,
                        cycle.cost_usd,
                    )
                # Domain enforcement: Genesis ego can only propose on
                # infrastructure/operations. User-domain proposals
                # (content, career, etc.) are rejected and auto-escalated.
                if proposals and self._source_tag == "genesis_ego_cycle":
                    proposals = self._enforce_domain_boundary(proposals)
                    # Operate-vs-develop scope was stamped on each proposal by
                    # the realist (_realist_scope); _process_proposals enforces
                    # it structurally at create (unstamped → dropped fail-closed;
                    # develop + self-dev-disabled → created-then-tabled).
                elif proposals and self._source_tag == "user_ego_cycle":
                    proposals = await self._enforce_user_domain_boundary(proposals)

                if proposals:
                    await self._process_proposals(
                        proposals,
                        cycle.id,
                        communication_decision=comm_decision,
                    )

            # 9a. Process notifications (informational, no approval gate)
            notifications = parsed.get("notifications", [])
            if isinstance(notifications, list) and notifications:
                await self._process_notifications(notifications)

            # 9a2. Process questions (ask-user channel — direct delivery with
            # reply capture, NO approval gate; the reply returns as a reactive
            # signal next cycle)
            questions = parsed.get("questions", [])
            if isinstance(questions, list) and questions:
                await self._process_questions(questions)

            # 9b. Process tabled/withdrawn proposal IDs
            tabled_ids = parsed.get("tabled", [])
            if isinstance(tabled_ids, list):
                for pid in tabled_ids:
                    if isinstance(pid, str) and pid:
                        # 24h guard: don't table proposals delivered < 24h ago
                        prop = await ego_crud.get_proposal(self._db, pid)
                        if prop:
                            created = prop.get("created_at", "")
                            if created:
                                try:
                                    age = datetime.now(UTC) - datetime.fromisoformat(created)
                                    if age.total_seconds() < 86400:  # 24 hours
                                        logger.info(
                                            "Proposal %s tabling blocked (%.1fh old, <24h guard)",
                                            pid, age.total_seconds() / 3600,
                                        )
                                        continue
                                except (ValueError, TypeError):
                                    pass  # Unparseable timestamp — allow tabling

                        ok = await ego_crud.table_proposal(self._db, pid)
                        if ok:
                            logger.info("Proposal %s tabled by ego", pid)
                            try:
                                from genesis.db.crud import intervention_journal as journal_crud

                                await journal_crud.resolve(
                                    self._db,
                                    pid,
                                    outcome_status="tabled",
                                )
                            except Exception:
                                pass

            withdrawn_ids = parsed.get("withdrawn", [])
            if isinstance(withdrawn_ids, list):
                for pid in withdrawn_ids:
                    if isinstance(pid, str) and pid:
                        # 24h guard: don't withdraw proposals delivered < 24h ago
                        prop = await ego_crud.get_proposal(self._db, pid)
                        if prop:
                            created = prop.get("created_at", "")
                            if created:
                                try:
                                    age = datetime.now(UTC) - datetime.fromisoformat(created)
                                    if age.total_seconds() < 86400:  # 24 hours
                                        logger.info(
                                            "Proposal %s withdrawal blocked (%.1fh old, <24h guard)",
                                            pid, age.total_seconds() / 3600,
                                        )
                                        continue
                                except (ValueError, TypeError):
                                    pass  # Unparseable timestamp — allow withdrawal

                        ok = await ego_crud.withdraw_proposal(self._db, pid)
                        if ok:
                            logger.info("Proposal %s withdrawn by ego", pid)
                            try:
                                from genesis.db.crud import intervention_journal as journal_crud

                                await journal_crud.resolve(
                                    self._db,
                                    pid,
                                    outcome_status="withdrawn",
                                )
                            except Exception:
                                pass

            # 9b-2. Process unboarded proposals (remove from board, keep pending)
            unboarded_ids = parsed.get("unboarded", [])
            if isinstance(unboarded_ids, list):
                for pid in unboarded_ids:
                    if isinstance(pid, str) and pid:
                        ok = await ego_crud.unboard_proposal(self._db, pid)
                        if ok:
                            logger.info(
                                "Proposal %s unboarded by ego (remains pending)",
                                pid,
                            )

            # 9c. Process execution briefs (ego-as-executor)
            execution_briefs = parsed.get("execution_briefs", [])
            if isinstance(execution_briefs, list) and execution_briefs:
                await self._process_execution_briefs(execution_briefs)

            # 10. Record follow_ups (deduped against existing pending)
            follow_ups = parsed.get("follow_ups", [])
            if follow_ups:
                await self._dispatcher.record_follow_ups(follow_ups, cycle.id)

            # 10b. Resolve follow_ups the ego marked as done
            resolved_follow_ups = parsed.get("resolved_follow_ups", [])
            if isinstance(resolved_follow_ups, list) and resolved_follow_ups:
                await self._dispatcher.resolve_follow_ups(
                    resolved_follow_ups,
                    cycle.id,
                )

            # 10c. Resolve directives the ego addressed
            resolved_directives = parsed.get("resolved_directives", [])
            if isinstance(resolved_directives, list):
                for rd in resolved_directives:
                    if isinstance(rd, dict) and "id" in rd:
                        try:
                            await ego_crud.resolve_directive(
                                self._db, rd["id"],
                                status="completed",
                                resolution=rd.get("resolution", ""),
                            )
                            logger.info(
                                "Directive %s resolved by ego", rd["id"],
                            )
                        except Exception:
                            logger.debug(
                                "Failed to resolve directive %s",
                                rd.get("id"), exc_info=True,
                            )

            # 10d. Process deferred intentions (both egos). Called even when
            # the output drops the intentions block — expiry and the
            # implicit-keep aging sweep must run every cycle so max_cycles
            # is a mechanical TTL, not one dependent on LLM compliance.
            intentions_data = parsed.get("intentions")
            if not isinstance(intentions_data, dict):
                intentions_data = {}
            await self._process_intentions(intentions_data)

            # 10e. Additive ego autonomy — the genesis ego's OWN goal lane
            # (origin='genesis_ego'). Both handlers hard-gate on source_tag
            # internally; for any other session the keys are ignored+logged.
            own_creations = parsed.get("own_goal_creations", [])
            if isinstance(own_creations, list) and own_creations:
                await self._process_own_goal_creations(own_creations, cycle.id)
            own_reviews = parsed.get("own_goal_reviews", [])
            if isinstance(own_reviews, list) and own_reviews:
                await self._process_own_goal_reviews(own_reviews)

            # 11. Compute and store factual focus summary.
            # The ego's authored focus is already logged in ego_cycles
            # (step 7 above). We compute a DB-derived factual summary
            # to prevent self-reinforcing behavioral loops.
            try:
                from genesis.ego.computed_focus import compute_focus_summary

                computed = await compute_focus_summary(
                    self._db, self._focus_summary_key,
                )
                await ego_crud.set_state(
                    self._db,
                    key=self._focus_summary_key,
                    value=computed,
                )
            except Exception:
                logger.warning(
                    "Failed to compute focus summary", exc_info=True,
                )

            # 12. Process escalations (Genesis ego → observations for user ego)
            escalations = parsed.get("escalations", [])
            if isinstance(escalations, list) and escalations:
                await self._process_escalations(escalations, cycle.id)
        else:
            logger.warning(
                "Ego output could not be parsed — cycle %s stored with no proposals",
                cycle.id,
            )
            # Age intentions on a parse-failure cycle too: expiry and the
            # implicit-keep sweep must run EVERY cycle so max_cycles is a
            # mechanical TTL, not one dependent on the LLM emitting parseable
            # output. (The parsed path runs this at step 10d above.)
            await self._process_intentions({})

        logger.info(
            "Ego cycle %s completed (cost=$%.4f, proposals=%d, tokens=%d+%d)",
            cycle.id,
            output.cost_usd,
            len(parsed.get("proposals", [])) if parsed else 0,
            output.input_tokens,
            output.output_tokens,
        )
        return cycle

    # -- Prompt building ---------------------------------------------------

    def _build_focused_prompt(
        self,
        *,
        dynamic_context: str,
        focus: FocusResult,
    ) -> str:
        """Build a focus-specific user message for ego cycles.

        The system prompt is the static identity only (cacheable).
        All dynamic content goes here in the user message.  The focus
        directive comes from the perceive phase (FocusSelector output).

        Parameters
        ----------
        dynamic_context:
            Assembled operational context from compaction engine.
        focus:
            FocusResult with focus_type, focus_id, rationale.
        """
        directive = (
            f"Your focus this cycle: **{focus.focus_type}** — {focus.rationale}\n\n"
            "Review the operational context below with this focus in mind. "
            "Check your open threads and use your MCP tools to verify "
            "any beliefs before proposing actions. End with valid JSON "
            "matching the ego output schema."
        )

        # Focus-specific instructions
        if focus.focus_type == "daily_briefing":
            directive += (
                "\n\nThis is a DAILY BRIEFING cycle. Prioritize what the "
                "user needs today: review upcoming events, deadlines, and "
                "open threads, and propose the highest-value actions for "
                "the day. The morning report itself is produced by a "
                "separate pipeline — do not write one."
            )
        elif focus.focus_type == "goal_review":
            directive += (
                "\n\nThis is a GOAL REVIEW cycle. Assess progress on the "
                "focused goal, identify blockers, and propose goal-advancing "
                "actions. If this goal is too broad, suggest specific subgoals "
                "in your goal_assessment that the user can create. Include "
                "the goal_assessment field with your analysis of the goal's "
                "current state. Include goal_status_recommendation: one of "
                '"continue", "pause", "deprioritize", or "close".'
            )
        elif focus.focus_type == "reactive":
            directive += (
                "\n\nThis is a REACTIVE cycle. Respond to the event(s) that "
                "triggered this cycle."
            )
        elif focus.focus_type == "dispatch_outcome":
            directive += (
                "\n\nThis cycle was triggered by a dispatch outcome. "
                "Assess the result and determine next steps."
            )
        elif focus.focus_type == "escalation":
            directive += (
                "\n\nThis is an ESCALATION cycle. Assess the health issue "
                "or system alert and propose remediation actions."
            )
        elif focus.focus_type == "capability_improvement":
            # Name the exact weak domain (focus.focus_id) — the capability map
            # renders only the top rows BY CONFIDENCE, so the weakest (target)
            # domain is otherwise absent from the context. The genesis context
            # builder also surfaces its row via the "Focused deficiency" line.
            target = focus.focus_id or "one of your capabilities"
            directive += (
                "\n\nThis is a CAPABILITY IMPROVEMENT cycle (ADVISORY). Your "
                f"**{target}** capability is scoring low in your self-model "
                "(see the Focused deficiency line under Capability Performance "
                "for its confidence, trend, and evidence). You MAY consider — "
                "but are not required to propose — a concrete improvement for "
                f"{target}: a better procedure, a skill refinement, or a "
                "targeted experiment. This is a nudge to reflect on a "
                "deficiency, never a mandate to act, and NEVER a reason to do "
                "less, lower your standards, or propose fewer actions elsewhere."
            )

        return f"{directive}\n\n---\n\n{dynamic_context}"

    # -- Output parsing ----------------------------------------------------

    @staticmethod
    def _parse_output(raw_text: str) -> dict | None:
        """Extract structured JSON from ego output.

        Three-step fallback:
        1. Direct ``json.loads()``
        2. Extract from markdown code block (```json ... ```)
        3. Find first ``{`` to last ``}`` and parse

        Returns parsed dict or None on failure.
        """
        if not raw_text or not raw_text.strip():
            return None

        text = raw_text.strip()

        # Step 1: direct parse
        try:
            result = json.loads(text)
            if isinstance(result, dict):
                return _validate_output(result)
        except json.JSONDecodeError:
            pass

        # Step 2: markdown code block
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
        if match:
            try:
                result = json.loads(match.group(1).strip())
                if isinstance(result, dict):
                    return _validate_output(result)
            except json.JSONDecodeError:
                pass

        # Step 3: brace extraction
        first_brace = text.find("{")
        last_brace = text.rfind("}")
        if first_brace != -1 and last_brace > first_brace:
            try:
                result = json.loads(text[first_brace : last_brace + 1])
                if isinstance(result, dict):
                    return _validate_output(result)
            except json.JSONDecodeError:
                pass

        logger.error(
            "Failed to parse ego output (length=%d): %.200s...",
            len(text),
            text,
        )
        return None

    # -- Helpers -----------------------------------------------------------

    def _cc_caller_tag(self, stage: str) -> str:
        """``cc.invocation_failed`` caller tag naming THIS ego and the stage.

        Both egos share this class, so a fixed tag would make their failures
        unattributable and coalesce one behind the other. Derived from the
        per-instance source tag: ``user_ego_cycle`` -> ``user_ego.<stage>``.
        """
        return f"{self._source_tag.removesuffix('_cycle')}.{stage}"

    async def _run_gate_cc(self, prompt: str, *, label: str):
        """Run a lightweight in-cycle gate CC call (reconcile/realist), returning
        the CC output or None on error. Mirrors the realist's fail-open envelope
        (OPUS/MEDIUM, expect_output for silent-cap detection). PR-6 migrates the
        realist call site onto this shared helper when it touches the realist for
        the history widen.
        """
        try:
            invocation = CCInvocation(
                prompt=prompt,
                expect_output=True,
                model=CCModel.OPUS,
                effort=EffortLevel.MEDIUM,
                skip_permissions=True,
                working_dir=background_session_dir(),
                caller_tag=self._cc_caller_tag(f"gate.{label.lower()}"),
            )
            output = await run_with_overload_retry(self._invoker, invocation)
            if output.is_error:
                logger.warning("%s CC call failed: %s", label, output.error_message)
                return None
            return output
        except Exception:
            logger.warning("%s CC call raised, treating as unavailable", label, exc_info=True)
            return None

    async def _gather_covered_work(self) -> dict:
        """Deterministic covered-work snapshot (NOT memory) for the reconcile
        stage: active user_jobs, jobs running-but-not-succeeding, and recently
        merged-PR coverage annotations. Each source is fail-soft to empty so a
        missing table on a fresh install degrades cleanly to an empty snapshot.
        """
        from genesis.db.crud import job_health as job_health_crud
        from genesis.db.crud import repo_pulse as repo_pulse_crud
        from genesis.db.crud import user_jobs as user_jobs_crud

        snapshot: dict = {"jobs": [], "stale_jobs": [], "merged_prs": []}
        with contextlib.suppress(Exception):
            jobs = await user_jobs_crud.list_jobs(self._db, status="active")
            snapshot["jobs"] = [
                {
                    "title": j.get("title"),
                    "status": j.get("last_status") or j.get("status"),
                    "last_run": j.get("last_run_at"),
                }
                for j in jobs
            ]
        with contextlib.suppress(Exception):
            snapshot["stale_jobs"] = await job_health_crud.get_stale_jobs(
                self._db, threshold_days=3
            )
        with contextlib.suppress(Exception):
            anns = await repo_pulse_crud.list_annotations(
                self._db, status="confirmed", limit=50
            )
            snapshot["merged_prs"] = [
                {
                    "pr_number": a.get("pr_number"),
                    "pr_title": a.get("pr_title"),
                    "item_text": a.get("item_text"),
                }
                for a in anns
            ]
        return snapshot

    async def _reconcile_drafts(self, proposals: list[dict]) -> list[dict]:
        """Reconcile stage. Match this cycle's drafts against the ego-scoped
        pending board + a deterministic covered-work snapshot, get a per-draft
        verdict (new/reaffirm/revise/withdraw), and — in ``live`` mode — apply
        the board verdicts, returning only the surviving drafts (those still to
        be created). Fully fail-open: any error passes the drafts through
        untouched.

        Gated by the ego_reconcile settings lever:
          - ``off``    — the stage does not run (no extra CC call).
          - ``shadow`` — run + LOG the verdicts, apply NOTHING; drafts returned
            unchanged (the default; the observation signal for the replay gate).
          - ``live``   — apply verdicts via ``_apply_reconcile_verdicts``:
            reaffirm/revise the matched board item, withdraw covered work, and
            drop the reconciled drafts; only ``new``/unresolved drafts survive to
            the realist → create. Live-``revise`` depends on the resolve-side
            ``expected_revision`` guards (PR-6a) being deployed — the flip is
            gated on that (see reconcile_config).
        """
        self._last_reconcile_cost_usd = 0.0
        if not proposals:
            return proposals
        from genesis.ego import reconcile_config

        mode = reconcile_config.effective_mode()
        if mode == "off":
            return proposals
        try:
            board = await ego_crud.list_pending_proposals(
                self._db, ego_source=self._source_tag
            )
            covered = await self._gather_covered_work()
            prompt = _build_reconcile_prompt(
                proposals, board, covered, ego_source=self._source_tag
            )
            output = await self._run_gate_cc(prompt, label="Reconcile")
            if output is None:
                return proposals
            self._last_reconcile_cost_usd = output.cost_usd
            verdicts = _parse_reconcile_response(output.text, len(proposals))
            self._log_reconcile_verdicts(mode, verdicts, proposals, board, covered)
            if mode == "live":
                # PR-6b: apply board verdicts and return ONLY the surviving
                # drafts (those still to create). Everything before the apply
                # loop is read-only, so an error here still fails open safely.
                return await self._apply_reconcile_verdicts(
                    proposals, verdicts, board
                )
        except Exception:
            logger.warning(
                "Reconcile stage failed, passing drafts through", exc_info=True
            )
        return proposals

    def _log_reconcile_verdicts(
        self,
        mode: str,
        verdicts: dict[int, dict],
        proposals: list[dict],
        board: list[dict],
        covered: dict,
    ) -> None:
        """Structured observation log of reconcile verdicts — the PR-5 shadow
        signal the replay gate reviews. Never mutates anything."""
        counts: dict[str, int] = {}
        for i in range(len(proposals)):
            v = verdicts.get(i, {"verdict": "new"})
            counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
        logger.info(
            "Reconcile[%s] %s: %d drafts vs %d board items, "
            "%d active jobs / %d stale / %d merged-PRs — verdicts=%s",
            mode,
            self._source_tag,
            len(proposals),
            len(board),
            len(covered.get("jobs", [])),
            len(covered.get("stale_jobs", [])),
            len(covered.get("merged_prs", [])),
            counts,
        )
        for i, prop in enumerate(proposals):
            v = verdicts.get(i)
            if not v or v["verdict"] == "new":
                continue
            logger.info(
                "Reconcile[%s] draft[%d] -> %s target=%s :: %s | %s",
                mode,
                i,
                v["verdict"],
                (v.get("target_id") or "")[:12],
                str(prop.get("content", ""))[:80].replace("\n", " "),
                str(v.get("reason", ""))[:120],
            )

    async def _apply_reconcile_verdicts(
        self,
        proposals: list[dict],
        verdicts: dict[int, dict],
        board: list[dict],
    ) -> list[dict]:
        """PR-6b LIVE apply of reconcile verdicts. Returns the SURVIVING drafts
        (those still to be created), which flow to the realist -> create_batch
        exactly as today. Board verdicts (reaffirm/withdraw/revise) are applied
        here and their drafts dropped from the returned list.

        Per-draft fail-open: each draft is KEPT-as-new unless a mutation SUCCEEDS
        and warrants dropping it. One draft's failure fails open THAT draft only
        and never abandons an already-committed board decision — so a mid-loop
        error cannot bubble to the caller's outer except and return the full
        input list (which would double-create a draft whose board twin was
        already mutated). All DB writes happen inside the per-draft try; the only
        code before the loop (prefix_map build) is read-only.

        target_id resolution: the reconcile prompt renders board ids truncated to
        12 chars, so the model can only ever emit a 12-char prefix. We map that
        prefix back to the FULL id from the exact board snapshot reconcile was
        shown; an unmatched or ambiguous prefix downgrades the verdict to "new"
        (fail-safe), so a hallucinated/mistranscribed id never mutates the wrong
        proposal.
        """
        prefix_map: dict[str, list[tuple[str, dict]]] = {}
        for b in board:
            bid = str(b.get("id", "") or "")
            if bid:
                prefix_map.setdefault(bid[:12], []).append((bid, b))

        survivors: list[dict] = []
        for i, draft in enumerate(proposals):
            try:
                v = verdicts.get(i) or {}
                verdict = v.get("verdict", "new")
                raw_target = v.get("target_id")

                if verdict == "new":
                    survivors.append(draft)
                    continue

                # withdraw with NO board target = covered-work invalidated a
                # FRESH draft that has no board twin -> DROP the draft (do not
                # create it). This is NOT a board withdrawal, and is decoupled
                # from the 24h guard: the draft is covered regardless of any
                # board item's age.
                if verdict == "withdraw" and not raw_target:
                    logger.info(
                        "Reconcile[live] draft[%d] dropped — covered-work, no board twin :: %s",
                        i,
                        str(draft.get("content", ""))[:80].replace("\n", " "),
                    )
                    continue

                matches = (
                    prefix_map.get(str(raw_target)[:12]) if raw_target else None
                )
                if not matches or len(matches) != 1:
                    logger.info(
                        "Reconcile[live] draft[%d] verdict=%s target=%r unresolved "
                        "-> keep as new",
                        i,
                        verdict,
                        raw_target,
                    )
                    survivors.append(draft)
                    continue
                full_id, board_row = matches[0]

                if verdict == "reaffirm":
                    from genesis.ego.config import next_revalidate_at

                    ok = await ego_crud.reaffirm_proposal(
                        self._db,
                        full_id,
                        revalidate_at=next_revalidate_at(
                            board_row.get("urgency", "normal"),
                        ),
                    )
                    logger.info(
                        "Reconcile[live] draft[%d] reaffirm %s (ok=%s)",
                        i,
                        full_id[:12],
                        ok,
                    )
                    # Board item covers it -> drop the fresh re-derivation. A
                    # False ok means the board item is no longer pending
                    # (approved/withdrawn/tabled) — re-creating it would either
                    # duplicate approved work or resurrect a rejected one, so
                    # dropping is correct in every case.
                    continue

                if verdict == "withdraw":
                    retired = await self._reconcile_withdraw(
                        full_id, board_row, v.get("reason")
                    )
                    logger.info(
                        "Reconcile[live] draft[%d] withdraw %s (board_retired=%s)",
                        i,
                        full_id[:12],
                        retired,
                    )
                    # Duplicate of an invalidated/covered item -> drop the draft
                    # whether or not the board retire fired (24h guard may defer).
                    continue

                if verdict == "revise":
                    # A revise mutates the board item's content + bumps
                    # revision_num, which only stays TOCTOU-safe if every pending
                    # digest for that item is revision-snapshot-protected (so a
                    # stale reply refuses). A digest sent before #1257 shipped
                    # snapshotting has none — resolve_proposals then falls back to
                    # expected_revision=None (unguarded). For such an item, revise
                    # would reopen the approve-time race; reaffirm instead (keep
                    # the board item as-is, drop the duplicate draft) — no TOCTOU
                    # and no duplicate. Only the sharpening is deferred until the
                    # item is next re-digested (with a snapshot) or resolved.
                    if not await self._revision_snapshot_exists(
                        board_row.get("batch_id")
                    ):
                        from genesis.ego.config import next_revalidate_at

                        ok = await ego_crud.reaffirm_proposal(
                            self._db,
                            full_id,
                            revalidate_at=next_revalidate_at(
                                board_row.get("urgency", "normal"),
                            ),
                        )
                        logger.info(
                            "Reconcile[live] draft[%d] revise->reaffirm %s "
                            "(digest not snapshot-protected; TOCTOU-safe) ok=%s",
                            i,
                            full_id[:12],
                            ok,
                        )
                        continue  # drop the duplicate draft
                    applied = await self._reconcile_revise(
                        full_id, board_row, draft, v.get("reason"),
                        scope=v.get("scope"),
                    )
                    if applied:
                        continue  # board item sharpened in place -> drop draft
                    survivors.append(draft)  # race/dedup/non-pending -> keep new
                    continue

                survivors.append(draft)  # unknown verdict -> keep
            except Exception:
                logger.warning(
                    "Reconcile[live] draft[%d] apply failed — keeping as new",
                    i,
                    exc_info=True,
                )
                survivors.append(draft)
        return survivors

    async def _reconcile_withdraw(
        self, proposal_id: str, board_row: dict, reason: str | None
    ) -> bool:
        """Withdraw a board item invalidated by covered-work, honoring the 24h
        user-protection guard (mirrors the ego-directed withdraw path,
        session.py withdrawn-ids loop): no withdraw of an item delivered < 24h
        ago. Returns True iff the board item was retired. The caller drops the
        draft regardless (reconcile judged it a duplicate/covered)."""
        created = str(board_row.get("created_at", "") or "")
        if created:
            try:
                age = datetime.now(UTC) - datetime.fromisoformat(created)
                if age.total_seconds() < 86400:
                    logger.info(
                        "Reconcile[live] withdraw of %s deferred (%.1fh old, <24h guard)",
                        proposal_id[:12],
                        age.total_seconds() / 3600,
                    )
                    return False
            except (ValueError, TypeError):
                pass  # unparseable timestamp — allow withdrawal
        ok = await ego_crud.withdraw_proposal(
            self._db,
            proposal_id,
            user_response=(reason or "reconcile: covered by shipped/active work"),
        )
        if ok:
            with contextlib.suppress(Exception):
                from genesis.db.crud import intervention_journal as journal_crud

                await journal_crud.resolve(
                    self._db, proposal_id, outcome_status="withdrawn"
                )
        return ok

    async def _revision_snapshot_exists(self, batch_id: object) -> bool:
        """True iff the proposal's delivery batch has a revision snapshot — i.e.
        its digest was sent after #1257 shipped snapshotting, so a resolve of it
        is revision-guarded. A missing snapshot (pre-#1257 digest, or never
        digested) means a resolve would be unguarded, so a live revise of that
        item is unsafe. Fail-closed (return False) on any error."""
        if not batch_id:
            return False
        try:
            snap = await ego_crud.get_state(
                self._db, f"revision_snapshot:{batch_id}"
            )
            return bool(snap)
        except Exception:
            return False

    async def _reconcile_revise(
        self, proposal_id: str, board_row: dict, draft: dict, reason: str | None,
        *, scope: str | None = None,
    ) -> bool:
        """Apply a reconcile 'revise' verdict: sharpen a pending board item in
        place with the draft's content. Architect ruling A — apply directly; the
        USER APPROVAL on the pending board is the safety gate, the realist is a
        quality pre-filter only, and action_type is immutable in revise_proposal.

        Guard-first via revise_proposal (pending + revision-num atomic guard, no
        revert path). Hash-dedup pre-check (revise_proposal does NOT dedup): if
        the sharpened content already exists on another pending/approved
        proposal, skip the revise and keep the draft as new — create_batch's own
        hash-dedup then collapses it. Returns True only if the revise applied.

        Scope re-judgment (genesis-ego): reconcile runs BEFORE the realist, so a
        revise's sharpened content is never realist-scoped — it must carry a
        scope from the reconcile verdict, or an operate board item could be
        mutated into develop work that then dispatches (the revise bypass).
        Fail closed: if the scope is missing, or is develop while
        self-development is disabled, do NOT apply the revise — return False so
        the draft survives to the realist, which scopes it and routes it through
        the normal create/table path. A valid operate (or develop-with-flag-on)
        scope is written onto the revised row (pinned to the new revision)."""
        from genesis.ego.integrity import content_hash as _content_hash

        new_content = str(draft.get("content", "") or "")
        if not new_content:
            return False

        _is_genesis = self._source_tag == "genesis_ego_cycle"
        if _is_genesis:
            # Scope the MERGED row, not just the draft. revise_proposal COALESCEs
            # execution_plan, so a draft that omits it RETAINS the board item's
            # existing plan — and a develop plan retained under an operate stamp
            # would ride past the dispatch guard. Re-derive scope against the
            # EFFECTIVE (post-COALESCE) plan: (1) the SELF_MODIFY fast-path on
            # that plan forces develop (mirrors the realist apply-loop); (2) a
            # board item already stamped develop cannot be silently downgraded
            # to operate when its develop plan is being retained (draft supplies
            # no replacement plan).
            _draft_plan = str(draft.get("execution_plan") or "").strip()
            _effective_plan = _draft_plan or str(
                board_row.get("execution_plan") or ""
            )
            try:
                from genesis.autonomy.classification import classify_domain
                from genesis.autonomy.types import ActionDomain

                if classify_domain(
                    board_row.get("action_type", ""), _effective_plan,
                ) in (ActionDomain.SELF_MODIFY, ActionDomain.AUTONOMOUS_BUILD):
                    scope = "develop"
            except Exception:
                logger.warning(
                    "reconcile revise scope fast-path failed", exc_info=True,
                )
            if board_row.get("scope") == "develop" and not _draft_plan:
                scope = "develop"  # retained develop plan → no silent downgrade

            if scope not in ("operate", "develop"):
                logger.info(
                    "Reconcile[live] revise of %s NOT applied — sharpened "
                    "content unscoped; keeping draft for the realist to scope",
                    proposal_id[:12],
                )
                return False
            if scope == "develop" and not self._self_development_enabled():
                logger.info(
                    "Reconcile[live] revise of %s NOT applied — sharpened "
                    "content is develop-scope and self-development is disabled; "
                    "keeping draft (routed to tabled via the normal path)",
                    proposal_id[:12],
                )
                return False
        if await ego_crud.has_pending_proposal_with_hash(
            self._db, _content_hash(new_content)
        ):
            logger.info(
                "Reconcile[live] revise of %s skipped — content duplicates an "
                "existing pending item",
                proposal_id[:12],
            )
            return False
        try:
            expected = int(board_row.get("revision_num", 1) or 1)
        except (ValueError, TypeError):
            expected = 1
        from genesis.ego.config import next_revalidate_at
        from genesis.ego.proposals import ensure_deliverable_spec

        new_rev = await ego_crud.revise_proposal(
            self._db,
            proposal_id,
            expected_revision=expected,
            content=new_content,
            rationale=draft.get("rationale"),
            confidence=draft.get("confidence"),
            # Normalize a present-but-empty plan to None so COALESCE RETAINS the
            # existing plan (an empty string is not SQL NULL and would overwrite
            # it). Keeps the persisted plan consistent with the "no replacement
            # plan → retain" judgment above; LLM drafts routinely emit "".
            execution_plan=(str(draft.get("execution_plan") or "").strip() or None),
            # Deliverable-floor parity with create_batch: serialize the draft's
            # spec AND inject the default if it's unusable, so a live-revise
            # never strips a valid deliverable down to an unverifiable one.
            expected_outputs=ensure_deliverable_spec(
                draft.get("expected_outputs"),
                proposal_id=proposal_id,
                action_type=board_row.get("action_type", "unknown"),
                ego_source=self._source_tag,
            ),
            revised_by=self._source_tag,
            reason=(reason or "reconcile: sharpened from a fresh blind draft"),
            # A revise IS a premise re-validation — advance the cadence clock.
            revalidate_at=next_revalidate_at(
                board_row.get("urgency", "normal"),
            ),
            # Re-scope the sharpened content, pinned to the new revision (the
            # genesis-ego fail-closed checks above guarantee a valid scope here).
            scope=scope if _is_genesis else None,
            scope_revision=(expected + 1) if (_is_genesis and scope) else None,
        )
        if new_rev is None:
            logger.info(
                "Reconcile[live] revise of %s not applied "
                "(race/non-pending/rev-mismatch) -> keep draft",
                proposal_id[:12],
            )
            return False
        logger.info(
            "Reconcile[live] revised %s -> rev %d", proposal_id[:12], new_rev
        )
        return True

    async def _filter_proposals(
        self,
        proposals: list[dict],
    ) -> list[dict]:
        """Realist gate — LLM evaluates proposals against recent history.

        The dreamer proposes freely; the realist catches:
        1. Read-only investigations disguised as proposals (investigate is free)
        2. Zombie proposals (same topic proposed + withdrawn/tabled/expired)
        3. Infeasible proposals (requires capabilities Genesis doesn't have)
        4. Vague proposals that need amendment with concrete steps

        Annotations are stored on proposals that pass (via _realist_verdict
        and _realist_reasoning keys). The ego sees these in its next cycle's
        proposal history context, forming the outer dreamer→realist loop.

        Gracefully degrades to pass-through on ANY failure (DB, CC, parse).
        """
        if not proposals:
            return proposals

        # Fetch recent history for zombie/duplicate detection.
        #
        # When blind drafting is active (reconcile mode != "off") the ego no
        # longer sees the pending board while drafting, so the realist becomes
        # the SOLE enforcing deduplicator. The legacy 2-day/LIMIT-20 GLOBAL
        # window would let a pending item older than two days (or displaced by
        # newer rows) slip past Rule #2 and be re-inserted (Codex P1). In that
        # mode widen to the FULL ego-scoped board — all pending + approved, any
        # age (the dedup targets that matter) — plus this ego's recently-resolved
        # rows (7d, the zombie signal), board-first and bounded. In "off" mode
        # keep the exact legacy query (pre-PR-5 behavior).
        from genesis.ego import reconcile_config

        blind = reconcile_config.effective_mode() != "off"
        try:
            if blind:
                cursor = await self._db.execute(
                    "SELECT action_type, content, status, created_at "
                    "FROM ego_proposals "
                    "WHERE (ego_source = ? OR ego_source IS NULL) "
                    "AND (status IN ('pending', 'approved') "
                    "     OR created_at >= datetime('now', '-7 days')) "
                    "ORDER BY "
                    "  CASE WHEN status IN ('pending', 'approved') THEN 0 ELSE 1 END, "
                    "  created_at DESC "
                    "LIMIT 35",
                    (self._source_tag,),
                )
            else:
                cursor = await self._db.execute(
                    "SELECT action_type, content, status, created_at "
                    "FROM ego_proposals "
                    "WHERE created_at >= datetime('now', '-2 days') "
                    "ORDER BY created_at DESC LIMIT 20",
                )
            recent = [dict(r) for r in await cursor.fetchall()]
        except Exception:
            logger.warning("Realist: failed to fetch history, passing through")
            return proposals

        # Directive-scoped exemption: fetch active critical/high directives for
        # THIS ego so the realist can suspend zombie/duplicate rejection for
        # drafts that address an explicit user directive. Fail-open to no
        # exemption on any error.
        active_directives: list[dict] = []
        try:
            # Generous limit: list_directives orders newest-first and the
            # critical/high filter runs in Python, so a small limit could drop
            # an older critical/high directive behind a burst of newer
            # low/normal ones. Active directives per ego are realistically a
            # handful; 50 is ample headroom on a tiny indexed table.
            dirs = await ego_crud.list_directives(
                self._db,
                ego_target=self._source_tag.replace("_cycle", ""),
                statuses=("active",),
                limit=50,
            )
            active_directives = [
                d for d in dirs if d.get("priority") in ("critical", "high")
            ]
        except Exception:
            logger.warning("Realist: failed to fetch directives, no exemption")

        prompt = _build_realist_prompt(
            proposals,
            recent,
            ego_source=self._source_tag,
            active_directives=active_directives,
            widened=blind,
        )

        try:
            invocation = CCInvocation(
                prompt=prompt,
                expect_output=True,  # silent-cap detection (realist gate needs verdict text)
                model=CCModel.OPUS,
                effort=EffortLevel.MEDIUM,
                skip_permissions=True,
                working_dir=background_session_dir(),
                caller_tag=self._cc_caller_tag("realist"),
            )
            output = await run_with_overload_retry(self._invoker, invocation)
            # Track realist cost for cycle accounting
            self._last_realist_cost_usd = output.cost_usd
            if output.is_error:
                logger.warning("Realist CC call failed: %s", output.error_message)
                return proposals

            verdicts = _parse_realist_response(output.text, len(proposals))

            filtered = []
            rejected_count = 0
            amended_count = 0
            for i, prop in enumerate(proposals):
                verdict = verdicts.get(i, {"verdict": "pass", "reasoning": ""})
                prop["_realist_verdict"] = verdict["verdict"]
                prop["_realist_reasoning"] = verdict.get("reasoning", "")

                # Scope stamp (genesis-ego only). The LLM's scope judgment,
                # OVERRIDDEN by the deterministic SELF_MODIFY/AUTONOMOUS_BUILD
                # fast-path — a structured code_change/refactor action-type (or
                # a src/genesis path in the plan) is develop regardless of how
                # the proposal is phrased. Left as None when neither fires;
                # create_batch drops an unstamped genesis-ego draft (fail-closed).
                if self._source_tag == "genesis_ego_cycle":
                    _scope = verdict.get("scope")
                    try:
                        from genesis.autonomy.classification import classify_domain
                        from genesis.autonomy.types import ActionDomain

                        _dom = classify_domain(
                            prop.get("action_type", ""),
                            prop.get("execution_plan") or "",
                        )
                        if _dom in (
                            ActionDomain.SELF_MODIFY,
                            ActionDomain.AUTONOMOUS_BUILD,
                        ):
                            _scope = "develop"
                    except Exception:
                        logger.warning(
                            "scope fast-path classify failed", exc_info=True,
                        )
                    prop["_realist_scope"] = _scope

                if verdict["verdict"] == "amend" and verdict.get("amended_content"):
                    prop["_original_content"] = prop["content"]
                    prop["content"] = verdict["amended_content"]
                    amended_count += 1

                if verdict["verdict"] != "reject":
                    filtered.append(prop)
                else:
                    rejected_count += 1
                    logger.info(
                        "Realist rejected: %s — %s",
                        prop.get("content", "")[:80],
                        verdict.get("reasoning", "")[:100],
                    )
                    # Create redirect observation for genesis ego so it
                    # picks up the topic in its next cycle. Any realist
                    # rejection of a genesis ego proposal creates a
                    # redirect — the wording of the rejection may vary.
                    if self._source_tag == "genesis_ego_cycle":
                        with contextlib.suppress(Exception):
                            await self._create_redirect_observation(
                                prop,
                                redirect_type="realist_redirect",
                            )

            if rejected_count or amended_count:
                logger.info(
                    "Realist: %d/%d passed (%d rejected, %d amended)",
                    len(filtered),
                    len(proposals),
                    rejected_count,
                    amended_count,
                )

        except Exception:
            logger.warning("Realist filter failed, passing through", exc_info=True)
            filtered = proposals  # fail-open: use unfiltered list

        # The realist (Opus) is the sole proposal quality gate. A separate
        # LLM-judge "quality gate" used to run here, but it was an eval-harness
        # primitive mis-applied as a realist-for-the-realist: redundant with the
        # Opus realist, it only filtered digest visibility (never execution), and
        # on a fragile judge chain it silently quarantined every proposal during a
        # provider outage. Removed. The eval harness still uses that judge; the
        # proposal pipeline does not. Do NOT re-add a judge gate here.
        return filtered

    # Genesis ego allowed action categories (infrastructure/operations only)
    _GENESIS_EGO_ALLOWED_CATEGORIES = frozenset({
        "system_health", "infrastructure", "performance",
        "maintenance", "security", "cost_protection",
        "system_monitoring", "genesis_maintenance",
    })

    @staticmethod
    def _self_development_enabled() -> bool:
        """Read the roadmap self-development flag, fail-closed.

        A config read failure returns False (LESS autonomy): develop proposals
        stay tabled and undispatchable rather than shipping on a bad read.
        """
        try:
            from genesis.ego.config import load_ego_config

            return bool(load_ego_config().genesis_self_development_enabled)
        except Exception:
            logger.warning(
                "self-development flag read failed — treating as disabled",
                exc_info=True,
            )
            return False

    def _enforce_domain_boundary(
        self,
        proposals: list[dict],
    ) -> list[dict]:
        """Filter out-of-domain proposals from the Genesis ego.

        The Genesis ego (COO) may only propose on infrastructure and
        operations. User-domain proposals (content, career, communication)
        are logged as domain violations and dropped. The ego's prompt
        already states this boundary; this is the architectural backstop.
        """
        allowed = []
        for p in proposals:
            category = p.get("action_category", "")
            if category in self._GENESIS_EGO_ALLOWED_CATEGORIES:
                allowed.append(p)
            else:
                logger.warning(
                    "Genesis ego domain violation: proposal with "
                    "action_category=%r dropped (content: %s)",
                    category,
                    p.get("content", "")[:80],
                )
        return allowed

    async def _enforce_user_domain_boundary(
        self,
        proposals: list[dict],
    ) -> list[dict]:
        """Redirect infrastructure proposals from the user ego.

        The user ego (CEO) should not propose on infrastructure domains.
        When it does, the proposal is redirected as an observation for the
        genesis ego to pick up, preserving the signal without polluting
        the user ego's proposal queue.
        """
        allowed = []
        for p in proposals:
            category = p.get("action_category", "")
            if _normalize_to_infra(category):
                logger.info(
                    "User ego infra redirect: category=%r → observation (content: %s)",
                    category,
                    p.get("content", "")[:80],
                )
                with contextlib.suppress(Exception):
                    await self._create_redirect_observation(
                        p, redirect_type="cross_domain_redirect",
                    )
            else:
                allowed.append(p)
        return allowed

    async def _create_redirect_observation(
        self,
        proposal: dict,
        *,
        redirect_type: str = "cross_domain_redirect",
    ) -> None:
        """Create a redirect observation for a cross-domain proposal.

        Uses dedup (skip_if_duplicate) and 3-day TTL so redirects
        auto-expire if the target ego doesn't act on them.
        """
        try:
            from genesis.db.crud import observations as obs_crud

            content = (
                f"Redirected from {self._source_tag}: "
                f"{proposal.get('content', '')[:300]}"
            )
            expires = (datetime.now(UTC) + timedelta(days=3)).isoformat()
            await obs_crud.create(
                self._db,
                id=uuid.uuid4().hex,
                source=f"ego_domain_redirect:{self._source_tag}",
                type=redirect_type,
                content=content,
                # Map proposal urgency to observation priority.
                # Proposal uses "normal"; observations use "medium".
                priority={"normal": "medium"}.get(
                    proposal.get("urgency", "medium"),
                    proposal.get("urgency", "medium"),
                ),
                created_at=datetime.now(UTC).isoformat(),
                category="infrastructure",
                expires_at=expires,
                skip_if_duplicate=True,
            )
        except Exception:
            logger.warning(
                "Failed to create redirect observation", exc_info=True,
            )

    async def _process_proposals(
        self,
        proposals: list[dict],
        cycle_id: str,
        *,
        communication_decision: str = "send_digest",
    ) -> None:
        """Create proposal batch, optionally send to Telegram.

        The ego's ``communication_decision`` gates delivery:
        - ``send_digest`` / ``urgent_notify``: create batch + send
        - ``stay_quiet``: create batch only (proposals stored, not sent)
        """
        try:
            # Auto-table oldest unranked proposals when queue exceeds cap.
            # Respects the 24h guard — proposals < 24h old are not tabled.
            # The cap is TOTAL across both egos (one user-facing board of 15),
            # so the count is global; eviction is global-oldest-unranked-first
            # regardless of which ego authored the tabled item.
            try:
                all_pending = await ego_crud.list_pending_proposals(self._db)
                # Informational eval rows (j9/gauntlet) are acknowledge-only and
                # must not consume the approval-queue cap — otherwise a burst of
                # eval regressions could auto-table real, actionable proposals.
                pending, _informational = partition_informational(all_pending)
                max_pending = getattr(self._config, "max_pending_proposals", 15)
                # Count only incoming that will REMAIN pending, so the cap never
                # evicts a real row to make room for one that instantly leaves.
                # Genesis-ego: 'operate' stays; unstamped is dropped at create
                # (never counts); 'develop' is tabled when self-dev is disabled
                # (doesn't count) but STAYS pending when enabled (counts, so an
                # enabled install's develop proposals are subject to the cap like
                # any other). All user-ego drafts count.
                _self_dev_on = self._self_development_enabled()

                def _stays_pending(p: dict) -> bool:
                    if self._source_tag != "genesis_ego_cycle":
                        return True
                    sc = p.get("_realist_scope")
                    if sc == "operate":
                        return True
                    if sc == "develop":
                        return _self_dev_on
                    return False  # unstamped → dropped at create

                _incoming = sum(1 for p in proposals if _stays_pending(p))
                if len(pending) + _incoming > max_pending:
                    unranked = [
                        p for p in pending if p.get("rank") is None
                    ]
                    excess = len(pending) + _incoming - max_pending
                    oldest = sorted(
                        unranked, key=lambda x: x.get("created_at", ""),
                    )
                    for p in oldest[:excess]:
                        created = p.get("created_at", "")
                        if created:
                            try:
                                age = datetime.now(UTC) - datetime.fromisoformat(created)
                                if age.total_seconds() < 86400:
                                    continue  # 24h guard
                            except (ValueError, TypeError):
                                pass
                        await ego_crud.table_proposal(self._db, p["id"])
                        logger.info(
                            "Auto-tabled proposal %s (queue cap %d)",
                            p["id"][:12], max_pending,
                        )
            except Exception:
                logger.debug("Pending cap check failed, proceeding", exc_info=True)

            batch_id, ids, created = await self._proposals.create_batch(
                proposals,
                cycle_id=cycle_id,
                ego_source=self._source_tag,
            )
            logger.info(
                "Created proposal batch %s with %d proposals",
                batch_id,
                len(ids),
            )

            # Record intervention journal entries (fire-and-forget)
            try:
                from genesis.db.crud import intervention_journal as journal_crud

                now = datetime.now(UTC).isoformat()
                for pid, prop in zip(ids, created, strict=False):
                    await journal_crud.create(
                        self._db,
                        ego_source=self._source_tag,
                        proposal_id=pid,
                        cycle_id=cycle_id,
                        action_type=prop.get("action_type", "unknown"),
                        action_summary=prop.get("content", "")[:500],
                        expected_outcome=prop.get("rationale", ""),
                        confidence=prop.get("confidence", 0.0),
                        created_at=now,
                    )
            except Exception:
                logger.warning("Failed to create intervention journal entries", exc_info=True)

            # Develop-scope tabling (roadmap gate): a develop-stamped proposal
            # created while self-development is disabled was created above (so
            # it exists as a recoverable tabled record — never deleted) and is
            # tabled here, BEFORE the digest send; send_digest ships only
            # still-pending rows.
            for pid, prop in zip(ids, created, strict=False):
                if prop.get("_table_after_create"):
                    try:
                        await ego_crud.table_proposal(self._db, pid)
                        logger.info(
                            "Tabled develop-scope proposal %s — "
                            "self-development disabled",
                            pid[:12],
                        )
                        # Mirror every other tabling path: resolve the journal
                        # row so it doesn't sit open forever.
                        try:
                            from genesis.db.crud import (
                                intervention_journal as journal_crud,
                            )

                            await journal_crud.resolve(
                                self._db,
                                pid,
                                outcome_status="tabled",
                            )
                        except Exception:
                            pass
                    except Exception:
                        logger.warning(
                            "Failed to table develop-scope proposal %s",
                            pid,
                            exc_info=True,
                        )

            # Structural validation — annotates digest, doesn't block
            validation_issues = await self._proposals.validate_batch(proposals)
            if validation_issues:
                logger.warning(
                    "Proposal validation issues in batch %s: %s",
                    batch_id,
                    "; ".join(validation_issues),
                )

            if communication_decision in ("send_digest", "urgent_notify"):
                delivery = await self._proposals.send_digest(
                    batch_id,
                    validation_warnings=validation_issues or None,
                    ego_source=self._source_tag,
                )
                if delivery:
                    logger.info("Ego digest sent (delivery_id=%s)", delivery)
                else:
                    logger.warning(
                        "Ego digest NOT delivered for batch %s (send_digest "
                        "returned None): proposals stored but undelivered — "
                        "check for all-quality_held, digest rate-limit, or a "
                        "topic-send failure.",
                        batch_id,
                    )
            else:
                logger.info(
                    "Ego decided stay_quiet — batch %s stored only",
                    batch_id,
                )
        except Exception:
            logger.error("Failed to process ego proposals", exc_info=True)

    async def _process_execution_briefs(
        self,
        briefs: list[dict],
    ) -> None:
        """Dispatch approved proposals via DirectSessionRunner.

        The ego outputs execution_briefs referencing approved proposal IDs.
        For each brief, we verify the proposal is actually approved, then
        spawn a background session. On success the proposal transitions to
        'executed'; on failure it transitions to 'failed'.
        """
        if self._direct_session_runner is None:
            logger.warning("No DirectSessionRunner — cannot dispatch execution briefs")
            return

        from genesis.cc.direct_session import VALID_PROFILES, DirectSessionRequest
        from genesis.cc.types import CCModel, EffortLevel

        for brief in briefs:
            if not isinstance(brief, dict):
                continue
            proposal_id = brief.get("proposal_id", "")
            prompt = brief.get("prompt", "")
            if not proposal_id or not prompt:
                continue

            # Never-dispatch guard (defense-in-depth, gate-independent): the
            # approved-sweep path has an action_type blocklist; this path did
            # not. Apply-at-approval action_types (resolved + marked 'executed'
            # by their handler) must NEVER be auto-run as a session — this holds
            # even if the autonomy gate below is absent or fails open. On a load
            # failure we skip (conservative): we can't confirm it's safe.
            try:
                _brief_prop = await ego_crud.get_proposal(self._db, proposal_id)
            except Exception:
                logger.warning(
                    "Execution brief %s: proposal load failed (blocklist check) — skipping",
                    proposal_id, exc_info=True,
                )
                continue
            if (_brief_prop is not None
                    and _brief_prop.get("action_type") in _NEVER_DISPATCH_ACTION_TYPES):
                logger.info(
                    "Execution brief %s skipped — action_type %r is apply-at-approval "
                    "(never dispatched as a session)",
                    proposal_id, _brief_prop.get("action_type"),
                )
                continue

            # The ego-authored brief prompt does not necessarily mention the
            # proposal's expected_outputs — append the same required-files
            # block _build_dispatch_prompt renders, or the dispatched session
            # is never told the deliverable path that verification will check.
            _eo_block = _required_outputs_block(
                _brief_prop.get("expected_outputs") if _brief_prop else None,
            )
            if _eo_block:
                prompt = f"{prompt}\n{_eo_block}"

            # Append content firewall rules to ego-authored dispatch prompt.
            # The ego writes the brief prompt directly — this safety net
            # catches information that slips through the ego's own judgment.
            prompt = f"{prompt}\n\n{_CONTENT_FIREWALL_RULES}"

            # Map profile from brief, falling back to action_type inference.
            # The ego may omit profile from the brief; defaulting to
            # "observe" silently killed code-change dispatches (6 instances).
            brief_profile = brief.get("profile", "")
            if brief_profile in VALID_PROFILES:
                profile = brief_profile
            else:
                # Infer from proposal action_type if available
                brief_action = brief.get("action_type", "")
                profile = _infer_profile(brief_action)
                # SAY SO. The substitute has a DIFFERENT tool scope, not a smaller
                # one: measured against the removed `steward`, `research` gains
                # `Write` and `interact` gains `Write` plus browser tools, while
                # both correctly lose Bash. So the work runs with capabilities the
                # brief did not ask for, and the session's outcome is recorded as
                # this proposal's outcome — a proposal can be marked executed by a
                # session that could not do what it described.
                #
                # Logged rather than refused because refusing is a design decision
                # about what the ego's dispatchable set IS, not a repair; that is
                # tracked separately. The unknown-MODEL fallback nine lines below
                # already warns on exactly this shape, so this is the missing half
                # of an existing convention, not a new one.
                if brief_profile:
                    logger.warning(
                        "Execution brief %s requested profile %r, which is not "
                        "registered — running as %r instead, whose tool scope "
                        "differs. The outcome will be recorded against this "
                        "proposal regardless.",
                        proposal_id, brief_profile, profile,
                    )
            # Resolve straight from the enum so any valid tier (incl. fable) is
            # honored; an unknown value logs and falls back to sonnet rather than
            # silently downgrading a real tier.
            model_str = brief.get("model", "sonnet")
            try:
                model = CCModel(model_str)
            except ValueError:
                logger.warning(
                    "Execution brief %s specified unknown model %r — using sonnet",
                    proposal_id, model_str,
                )
                model = CCModel.SONNET

            # Autonomy dispatch gate — same check as sweep_approved_inner.
            # Load full proposal to evaluate action domain against current
            # autonomy level. Gate fires BEFORE the atomic claim so blocked
            # proposals stay 'approved' (ego-invisible).
            if self._proposal_gate is not None:
                # Bind before the try so the except handler can't hit an
                # UnboundLocalError (or read a stale prior-iteration value) if
                # get_proposal() itself raises. None => unresolved => the except
                # treats it as high-risk (fail-closed).
                prop_row = None
                try:
                    prop_row = await ego_crud.get_proposal(self._db, proposal_id)
                    if prop_row is None:
                        # Proposal disappeared — skip (don't dispatch ungated)
                        logger.warning(
                            "Execution brief %s: proposal not found — skipping",
                            proposal_id,
                        )
                        continue
                    decision = await self._proposal_gate.evaluate(prop_row)
                    if not decision.allowed:
                            logger.info(
                                "Execution brief %s blocked by dispatch gate: %s (domain=%s)",
                                proposal_id,
                                decision.reason,
                                decision.action_domain,
                            )
                            if self._event_bus:
                                from genesis.observability.types import Severity, Subsystem
                                await self._event_bus.emit(
                                    Subsystem.AUTONOMY,
                                    Severity.INFO,
                                    "autonomy.dispatch_gate.block",
                                    f"Blocked execution brief: {decision.reason}",
                                    proposal_id=proposal_id,
                                    action_domain=str(decision.action_domain),
                                    rule_id=decision.rule_id,
                                )
                            continue
                except Exception:
                    # Gate eval raised. Fail CLOSED for high-risk domains
                    # (external / self-modify), stay resilient (allow) for benign
                    # ones so a transient error can't wedge the ego cycle.
                    if prop_row is None or gate_failure_is_blocking(prop_row):
                        logger.error(
                            "Proposal gate failed for execution brief %s — "
                            "BLOCKING dispatch (fail-closed, high-risk domain)",
                            proposal_id,
                            exc_info=True,
                        )
                        if self._event_bus:
                            from genesis.observability.types import Severity, Subsystem
                            await self._event_bus.emit(
                                Subsystem.AUTONOMY,
                                Severity.ERROR,
                                "autonomy.dispatch_gate.fail_closed",
                                "Gate eval error — execution brief blocked (fail-closed)",
                                proposal_id=proposal_id,
                            )
                        continue
                    logger.error(
                        "Proposal gate failed for execution brief %s — allowing "
                        "dispatch (resilient: benign domain)",
                        proposal_id,
                        exc_info=True,
                    )

            # Atomically claim the proposal BEFORE spawning to prevent
            # double-dispatch (sweep_approved_proposals is a second path).
            # Scope last line: a develop-stamped row is unclaimable while
            # self-development is disabled (both dispatch paths pass the flag).
            claimed = await ego_crud.claim_proposal_for_dispatch(
                self._db, proposal_id,
                allow_develop=self._self_development_enabled(),
            )
            if not claimed:
                logger.info(
                    "Execution brief for proposal %s skipped — already claimed",
                    proposal_id,
                )
                continue

            try:
                request = DirectSessionRequest(
                    prompt=prompt,
                    profile=profile,
                    model=model,
                    effort=EffortLevel.HIGH,
                    notify=True,
                    source_tag="ego_dispatch",
                    caller_context=f"ego_proposal:{proposal_id}",
                )
                session_id = await self._direct_session_runner.spawn(request)
                await ego_crud.record_dispatch_session(
                    self._db, proposal_id, session_id=f"session:{session_id}",
                )
                try:
                    from genesis.db.crud import intervention_journal as journal_crud

                    await journal_crud.resolve(
                        self._db,
                        proposal_id,
                        outcome_status="executed",
                        actual_outcome=f"Dispatched as session:{session_id}",
                    )
                except Exception:
                    logger.warning("Journal resolve failed for %s", proposal_id)
                logger.info(
                    "Dispatched proposal %s → session %s",
                    proposal_id,
                    session_id,
                )
            except Exception:
                logger.error(
                    "Failed to dispatch proposal %s — reverting to approved",
                    proposal_id,
                    exc_info=True,
                )
                try:
                    await ego_crud.revert_failed_dispatch(
                        self._db, proposal_id,
                    )
                except Exception:
                    logger.error(
                        "Failed to revert proposal %s — stuck at executed",
                        proposal_id,
                        exc_info=True,
                    )
                try:
                    from genesis.db.crud import intervention_journal as journal_crud

                    await journal_crud.resolve(
                        self._db,
                        proposal_id,
                        outcome_status="failed",
                        actual_outcome="Dispatch failed",
                    )
                except Exception:
                    logger.warning("Journal resolve failed for %s", proposal_id)

    async def _process_escalations(
        self,
        escalations: list[dict],
        cycle_id: str,
    ) -> None:
        """Write escalations as observations for the user ego to see.

        Only the Genesis ego produces escalations. Each escalation becomes
        an observation with type='escalation_to_user_ego' so the user ego
        context builder can query and display them.

        Deduplication: before creating a new escalation, check if an
        unresolved one with similar content exists in the last 24 hours.
        This prevents the Genesis ego from re-escalating the same issue
        every cycle (e.g., 3 "backup failing" escalations in 30 minutes).
        """
        import uuid

        from genesis.db.crud import observations as obs_crud

        # Fetch recent unresolved escalations for dedup (24h window)
        try:
            cursor = await self._db.execute(
                "SELECT content FROM observations "
                "WHERE type = 'escalation_to_user_ego' "
                "AND resolved_at IS NULL "
                "AND created_at > datetime('now', '-24 hours')"
            )
            recent_contents = [
                row[0].lower()[:100] for row in await cursor.fetchall()
            ]
        except Exception:
            recent_contents = []  # Fail open — allow all escalations

        created = 0
        deduped = 0
        for esc in escalations:
            if not isinstance(esc, dict):
                continue
            content_parts = [esc.get("content", "")]
            ctx = esc.get("context")
            if ctx:
                content_parts.append(f"Context: {ctx}")
            suggested = esc.get("suggested_action")
            if suggested:
                content_parts.append(f"Suggested: {suggested}")

            full_content = "\n".join(content_parts)

            # Dedup: check if the first 100 chars (lowered) of the main
            # content match any recent unresolved escalation.
            main_content_prefix = esc.get("content", "").lower()[:100]
            if any(
                main_content_prefix and existing.startswith(main_content_prefix[:50])
                for existing in recent_contents
            ):
                deduped += 1
                continue

            try:
                await obs_crud.create(
                    self._db,
                    id=str(uuid.uuid4()),
                    source="genesis_ego",
                    type="escalation_to_user_ego",
                    content=full_content,
                    priority="high",
                    created_at=datetime.now(UTC).isoformat(),
                    category="escalation",
                )
                # Add to recent for intra-batch dedup
                recent_contents.append(main_content_prefix)
                created += 1
            except Exception:
                logger.error(
                    "Failed to write escalation from cycle %s",
                    cycle_id,
                    exc_info=True,
                )

        if escalations:
            logger.info(
                "Genesis ego cycle %s: %d escalation(s) — %d created, %d deduped",
                cycle_id,
                len(escalations),
                created,
                deduped,
            )

    async def _process_notifications(self, notifications: list[dict]) -> None:
        """Submit ego notifications to the outreach pipeline.

        Notifications are informational messages that don't need user approval.
        They route through the outreach pipeline with NOTIFICATION category,
        subject to governance (dedup, rate limit, quiet hours) but exempt from
        salience threshold and engagement throttle.

        Fire-and-forget: errors are logged but never block the ego cycle.
        """
        if self._outreach_pipeline is None:
            logger.warning(
                "OutreachPipeline not available — skipping %d notification(s)",
                len(notifications),
            )
            return

        from genesis.outreach.types import OutreachCategory, OutreachRequest

        submitted = 0
        for notif in notifications:
            if not isinstance(notif, dict):
                continue
            content = notif.get("content", "").strip()
            # Strip one layer of matched wrapping quotes (straight or smart) —
            # the ego LLM sometimes wraps its whole message in literal quote
            # characters, which then render verbatim in the user's DM.
            if len(content) >= 2 and (content[0], content[-1]) in (
                ('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"),
            ):
                content = content[1:-1].strip()
            if not content:
                continue
            # Cap content length to prevent runaway LLM output from
            # flooding the outreach pipeline with megabyte-sized payloads.
            if len(content) > 2000:
                content = content[:2000]

            # Map ego urgency to salience score so governance thresholds
            # can differentiate. NOTIFICATION threshold is 0.0 by default
            # so all pass, but this preserves the signal for future tuning.
            urgency = notif.get("urgency", "normal")
            salience = {"low": 0.3, "normal": 0.6, "high": 0.9}.get(urgency, 0.6)

            try:
                request = OutreachRequest(
                    category=OutreachCategory.NOTIFICATION,
                    topic=content[:100],
                    context=content,
                    salience_score=salience,
                    signal_type="ego_notification",
                    channel="telegram",
                    # The ego already composed `content` — deliver it exactly,
                    # never re-word an ego notification through the drafter.
                    verbatim=True,
                )
                await self._outreach_pipeline.submit(request)
                submitted += 1
            except Exception:
                logger.warning(
                    "Failed to submit ego notification: %s",
                    content[:80],
                    exc_info=True,
                )

        if submitted:
            logger.info(
                "Submitted %d/%d ego notification(s) to outreach pipeline",
                submitted,
                len(notifications),
            )

    # -- Ego questions (ask-user channel) -----------------------------------

    # User attention is the scarce resource this cap protects — an ego cycle
    # that wants to ask more than this has an attention-budget problem, not a
    # channel problem.
    _MAX_QUESTIONS_PER_CYCLE = 2

    def set_reply_signal_sink(self, sink) -> None:
        """Wire the callable that routes a captured user reply back to this
        ego as a reactive signal (init wires it to the cadence manager's
        ``push_reactive_event``)."""
        self._reply_signal_sink = sink

    def _emit_question_signal(self, *, kind: str, summary: str, urgency: str) -> None:
        """Wake THIS ego with the OUTCOME of a question it asked — answer,
        no-reply, or not-delivered. The durable ego_question observation is the
        record; this reactive signal ensures a cycle actually RUNS to see it,
        because the 4h context section is opportunistic (a cycle may not fire
        inside the window) and the failure outcomes have no other wake path
        (Codex #1499 P1-c-3)."""
        sink = self._reply_signal_sink
        if sink is None:
            return
        priority = {"low": "low", "normal": "medium", "high": "high"}.get(urgency, "low")
        try:
            sink({
                "type": kind,
                "summary": summary,
                "priority": priority,
                "source": "ego_question",
            })
        except Exception:
            logger.warning(
                "Reply signal sink failed for ego question (%s)", kind, exc_info=True,
            )

    async def _process_questions(self, questions: list[dict]) -> None:
        """Deliver ego questions to the user with reply capture.

        Questions are direct asks — no approval gate (asking the user for
        input is NOTIFY_USER-class, not an external effect). Validated
        questions are handed to ONE background task that delivers them
        SEQUENTIALLY through the outreach pipeline's send-and-wait path
        (governance still applies: dedup, rate limit, quiet hours) so the
        ego cycle never blocks. Sequential matters: two concurrent waiters
        in the same chat/topic make a standalone (non-quote) reply
        ambiguous — ``resolve_scoped_pending`` resolves only when exactly
        one waiter is eligible, so parallel questions would BOTH time out
        even though the user answered. A captured reply becomes an
        observation + a reactive signal to THIS ego; a timeout or an
        undelivered question becomes a low-priority observation.

        Known limit (accepted): the reply waiter is in-memory — a server
        restart mid-wait orphans the question, and a late reply falls
        through to normal conversation triage.
        """
        if self._outreach_pipeline is None:
            logger.warning(
                "OutreachPipeline not available — skipping %d question(s)",
                len(questions),
            )
            return
        if not hasattr(self._outreach_pipeline, "submit_and_wait"):
            logger.warning(
                "Outreach pipeline lacks submit_and_wait — skipping questions"
            )
            return
        # submit_and_wait silently degrades to fire-and-forget when no reply
        # waiter is wired (returns immediately, reply always None) — a question
        # would be "sent" yet unanswerable. Skip rather than mislead the ego with
        # an instant no_reply (Codex #1499 P2#10).
        _supports = getattr(self._outreach_pipeline, "supports_reply_wait", None)
        if callable(_supports) and _supports() is False:
            logger.warning(
                "Outreach pipeline has no reply-wait infra — skipping %d question(s)",
                len(questions),
            )
            return

        accepted: list[tuple[str, str]] = []
        for q in questions:
            if not isinstance(q, dict):
                continue
            raw = q.get("content")
            # The output parser accepts any JSON value here — a non-string
            # (dict/number/list) would blow up .strip(); skip it rather than raise.
            if not isinstance(raw, str):
                continue
            content = raw.strip()
            # Strip one layer of matched wrapping quotes (same LLM quirk as
            # notifications).
            if len(content) >= 2 and (content[0], content[-1]) in (
                ('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"),
            ):
                content = content[1:-1].strip()
            if not content:
                continue
            if len(content) > 1000:
                content = content[:1000]
            if len(accepted) >= self._MAX_QUESTIONS_PER_CYCLE:
                logger.warning(
                    "Question cap (%d/cycle) reached — dropping: %s",
                    self._MAX_QUESTIONS_PER_CYCLE, content[:80],
                )
                continue
            urgency = q.get("urgency", "normal")
            if urgency not in ("low", "normal", "high"):
                urgency = "normal"
            accepted.append((content, urgency))

        if not accepted:
            return

        from genesis.util.tasks import tracked_task

        task = tracked_task(
            self._deliver_questions_sequentially(accepted),
            name=f"ego-questions-{self._source_tag}",
            logger=logger,
        )
        # Strong refs until done: a bare task result can be GC'd mid-wait.
        self._question_tasks.add(task)
        task.add_done_callback(self._question_tasks.discard)
        logger.info(
            "Spawned question task for %d ego question(s)", len(accepted)
        )

    async def _deliver_questions_sequentially(
        self, items: list[tuple[str, str]],
    ) -> None:
        """Deliver questions one at a time — question 2 goes out only after
        question 1's reply arrived or timed out (standalone-reply ambiguity,
        see ``_process_questions``)."""
        for content, urgency in items:
            await self._deliver_question_and_route(content, urgency)

    async def _deliver_question_and_route(
        self, content: str, urgency: str,
    ) -> None:
        """Deliver one question, await the reply, route the outcome.

        Runs as a fire-and-forget task — every failure mode is contained
        here (logged, never raised into the event loop).
        """
        import uuid
        from datetime import UTC, datetime

        from genesis.db.crud import observations as obs_crud
        from genesis.outreach.reply_waiter import DEFAULT_REPLY_TIMEOUT_S
        from genesis.outreach.types import OutreachCategory, OutreachRequest

        try:
            salience = {"low": 0.3, "normal": 0.6, "high": 0.9}.get(urgency, 0.6)
            # Per-question correlation id → a UNIQUE outreach topic, so the
            # pipeline in-flight de-dup guard (_awaited_dup_key keys on
            # signal_type+topic) never collapses two DISTINCT questions that share
            # a 100-char lead-in. Questions are never de-duped by design
            # (governance _DEDUP_WINDOWS["ego_question"]=0); this closes the
            # in-flight path too (Codex #1499 P2#7).
            q_id = uuid.uuid4().hex[:8]
            # The waiter is quote-reply-only (standalone_resolvable=False below),
            # so the DELIVERED text must tell the user to reply-to-this-message —
            # a plain next-DM answer would hit no waiter. `content` stays clean
            # (it is what the outcome observations record); the instruction lives
            # only in the outreach context (Codex #1499 P2#8).
            delivered_text = f"{content}\n\n(Reply to this message to answer.)"
            request = OutreachRequest(
                category=OutreachCategory.NOTIFICATION,
                # `topic` is an internal correlation/de-dup key, NOT display text
                # (the user sees `context`); it only surfaces as a subject line on
                # email-ish channels, and questions are telegram-only.
                topic=f"{content[:80]} · {q_id}",
                context=delivered_text,
                salience_score=salience,
                signal_type="ego_question",
                channel="telegram",
                # The ego composed the question — deliver it exactly.
                verbatim=True,
            )
            result, reply = await self._outreach_pipeline.submit_and_wait(
                request,
                timeout_s=DEFAULT_REPLY_TIMEOUT_S,
                # Quote-reply-only: the question is delivered into the owner's
                # general DM, where an unrelated standalone message would
                # otherwise be silently consumed as the answer (resolve_scoped_
                # pending resolves the single pending waiter for ANY bare text in
                # that chat). Requiring an explicit Telegram quote-reply also
                # removes cross-cycle waiter ambiguity, so questions no longer
                # need serialized delivery for correctness.
                standalone_resolvable=False,
            )
            if result.status.value != "delivered":
                # Not a silent drop: the contract promises delivery, so the
                # ego must be able to SEE that governance (quiet hours,
                # quota, dedup) held the question back and reason about a
                # retry. Ego-authored content → first_party.
                logger.info(
                    "Ego question not delivered (%s): %s",
                    result.status.value, content[:80],
                )
                await obs_crud.create(
                    self._db,
                    id=str(uuid.uuid4()),
                    source="ego_question",
                    type="not_delivered",
                    origin_class="first_party",
                    content=(
                        f"Ego question NOT delivered "
                        f"(status={result.status.value}"
                        + (f", reason: {result.error}" if result.error else "")
                        + f"): {content}"
                    ),
                    priority="low",
                    category="ego_question",
                    created_at=datetime.now(UTC).isoformat(),
                )
                self._emit_question_signal(
                    kind="question_not_delivered",
                    summary=(
                        f"Your question was NOT delivered "
                        f"(status={result.status.value}) — reconsider/retry: {content[:70]}"
                    ),
                    urgency=urgency,
                )
                return

            if reply:
                # origin_class="owner": the waiter resolves ONLY the owner's
                # explicit Telegram quote-reply (standalone_resolvable=False
                # above) — stamped explicitly at the write site, never
                # allowlisted, because the content embeds user text. This
                # observation is the DURABLE channel the asking ego reads the
                # answer from (see UserEgoContextBuilder._ego_question_section /
                # the genesis observations section).
                try:
                    await obs_crud.create(
                        self._db,
                        id=str(uuid.uuid4()),
                        source="ego_question",
                        type="user_reply",
                        origin_class="owner",
                        content=(
                            f"Ego asked: {content}\nUser replied: {reply}"
                        ),
                        priority="high" if urgency == "high" else "medium",
                        category="ego_question",
                        created_at=datetime.now(UTC).isoformat(),
                    )
                except Exception:
                    # The durable record failed (e.g. SQLite briefly
                    # unavailable). The reactive signal below still fires, but its
                    # summary is NOT rendered into the ego prompt (FocusResult
                    # carries no summary field) — so on this rare path the answer
                    # would otherwise be lost entirely. Log the FULL reply so it
                    # is at least recoverable from the operational log, and the
                    # ego is still woken (it can re-ask if it can't find it).
                    logger.warning(
                        "Failed to persist ego_question reply observation for "
                        "%r — captured reply (recoverable here): %r",
                        content[:120],
                        reply[:500],
                        exc_info=True,
                    )
                self._emit_question_signal(
                    kind="user_reply",
                    summary=(
                        f"User answered your question "
                        f"({content[:60]}): {reply[:120]}"
                    ),
                    urgency=urgency,
                )
            else:
                await obs_crud.create(
                    self._db,
                    id=str(uuid.uuid4()),
                    source="ego_question",
                    type="no_reply",
                    origin_class="first_party",
                    content=(
                        f"Ego question unanswered after "
                        f"{int(DEFAULT_REPLY_TIMEOUT_S / 3600)}h: {content}"
                    ),
                    priority="low",
                    category="ego_question",
                    created_at=datetime.now(UTC).isoformat(),
                )
                self._emit_question_signal(
                    kind="question_no_reply",
                    summary=(
                        f"Your question went unanswered after "
                        f"{int(DEFAULT_REPLY_TIMEOUT_S / 3600)}h: {content[:70]}"
                    ),
                    urgency=urgency,
                )
        except Exception:
            logger.warning(
                "Ego question delivery failed: %s", content[:80], exc_info=True,
            )

    # -- Deferred intentions ------------------------------------------------

    async def _process_intentions(
        self,
        intentions_data: dict,
    ) -> None:
        """Process the ego's intentions output: review existing + create new.

        Actions in review: keep (increment cycle_count), fire (mark fired),
        withdraw (mark withdrawn), renew (reset cycle_count).
        """
        try:
            from genesis.db.crud import ego_intentions

            # 1. Auto-expire overdue intentions FIRST — clean the working set
            # before the ego's review actions take effect. Uses strict > so
            # an intention at exactly max_cycles survives one final review.
            expired = await ego_intentions.expire_overdue(
                self._db, self._source_tag,
            )
            if expired:
                logger.info(
                    "Auto-expired %d intention(s) for %s",
                    expired, self._source_tag,
                )

            # 2. Review existing intentions (filtered to this ego's source)
            reviewed_ids: list[str] = []
            reviews = intentions_data.get("review", [])
            if isinstance(reviews, list):
                for entry in reviews:
                    if not isinstance(entry, dict):
                        continue
                    iid = entry.get("id")
                    action = entry.get("action")
                    if not iid or action not in ("keep", "fire", "withdraw", "renew"):
                        continue
                    reviewed_ids.append(iid)

                    if action == "keep":
                        new_count = await ego_intentions.increment_cycle_count(
                            self._db, iid, ego_source=self._source_tag,
                        )
                        logger.debug("Intention %s kept (cycle %d)", iid, new_count)
                    elif action == "fire":
                        ok = await ego_intentions.fire(
                            self._db, iid, ego_source=self._source_tag,
                        )
                        if ok:
                            logger.info("Intention %s fired", iid)
                        else:
                            logger.warning("Intention %s fire failed (not active?)", iid)
                    elif action == "withdraw":
                        ok = await ego_intentions.withdraw(
                            self._db, iid, ego_source=self._source_tag,
                        )
                        if ok:
                            logger.info("Intention %s withdrawn", iid)
                    elif action == "renew":
                        ok = await ego_intentions.renew(
                            self._db, iid, ego_source=self._source_tag,
                        )
                        if ok:
                            logger.info("Intention %s renewed (counter reset)", iid)

            # 2b. Implicit-keep: age every active row the review output did
            # NOT mention (kept rows were bumped explicitly; fired/withdrawn
            # rows are no longer active; renewed rows are excluded so their
            # reset sticks). Without this, an unmentioned row never ages and
            # max_cycles depends on LLM compliance instead of mechanics.
            bumped = await ego_intentions.increment_unreviewed(
                self._db, self._source_tag, reviewed_ids,
            )
            if bumped:
                logger.debug(
                    "Implicit-keep aged %d unreviewed intention(s) for %s",
                    bumped, self._source_tag,
                )

            # 3. Create new intentions
            new_intentions = intentions_data.get("new", [])
            if isinstance(new_intentions, list):
                for item in new_intentions:
                    if not isinstance(item, dict):
                        continue
                    content = (item.get("content") or "").strip()[:500]
                    trigger = (item.get("trigger_condition") or "").strip()[:500]
                    if not content or not trigger:
                        logger.warning("Skipping intention with empty content/trigger")
                        continue

                    try:
                        max_cycles = min(int(item.get("max_cycles", 20)), 50)
                    except (ValueError, TypeError):
                        max_cycles = 20
                    priority = item.get("priority", "normal")
                    if priority not in ("low", "normal", "high"):
                        priority = "normal"

                    iid = await ego_intentions.create(
                        self._db,
                        content=content,
                        trigger_condition=trigger,
                        ego_source=self._source_tag,
                        reasoning=str(item.get("reasoning", ""))[:500],
                        priority=priority,
                        max_cycles=max_cycles,
                    )
                    if iid:
                        logger.info("Created intention %s for %s", iid, self._source_tag)
                    # None return means cap reached — already logged by CRUD

            await self._db.commit()
        except Exception:
            logger.error("Failed to process intentions", exc_info=True)

    # -- Approved proposal sweep --------------------------------------------

    async def sweep_approved_proposals(self) -> list[str]:
        """Mechanically dispatch approved proposals via DirectSessionRunner.

        Called on a fixed 30-minute interval by EgoCadenceManager AND
        after user approval via Telegram or dashboard (5-min grace).
        The sweep lock prevents concurrent execution (double-dispatch
        guard).

        Returns list of dispatched proposal IDs.
        """
        async with self._sweep_lock:
            return await self._sweep_approved_inner()

    async def _sweep_approved_inner(self) -> list[str]:
        """Inner sweep logic — must be called under self._sweep_lock."""
        if self._direct_session_runner is None:
            return []

        from genesis.cc.direct_session import DirectSessionRequest

        approved = await ego_crud.list_proposals(
            self._db,
            status="approved",
            limit=5,
        )
        if not approved:
            return []

        dispatched: list[str] = []
        for prop in approved:
            # Autonomy earn-back and goal-status-change proposals are resolved
            # (applied + marked executed) at approval time and must NEVER be
            # dispatched as a session. Defense-in-depth in case one is still
            # 'approved' here.
            if prop.get("action_type") in _NEVER_DISPATCH_ACTION_TYPES:
                continue
            # Staleness guard — skip proposals approved more than 7 days ago.
            # Proposals go stale by clock only as a safety net; semantic
            # staleness (premise invalid) is the ego's job to evaluate.
            try:
                approved_at = datetime.fromisoformat(prop["resolved_at"])
                if datetime.now(UTC) - approved_at > timedelta(days=7):
                    continue
            except (KeyError, TypeError, ValueError):
                continue

            # Autonomy dispatch gate — silently skip proposals that exceed
            # the current autonomy level for their action domain.
            # The ego never learns about blocks; proposals stay 'approved'
            # and expire via the 7-day staleness guard naturally.
            if self._proposal_gate is not None:
                try:
                    decision = await self._proposal_gate.evaluate(prop)
                    if not decision.allowed:
                        logger.info(
                            "Proposal %s blocked by dispatch gate: %s (domain=%s)",
                            prop["id"],
                            decision.reason,
                            decision.action_domain,
                        )
                        # Emit event for observability (user-visible, ego-invisible)
                        if self._event_bus:
                            from genesis.observability.types import Severity, Subsystem
                            await self._event_bus.emit(
                                Subsystem.AUTONOMY,
                                Severity.INFO,
                                "autonomy.dispatch_gate.block",
                                f"Blocked proposal: {decision.reason}",
                                proposal_id=prop["id"],
                                action_type=prop.get("action_type"),
                                action_domain=str(decision.action_domain),
                                rule_id=decision.rule_id,
                            )
                        continue
                except Exception:
                    # Gate eval raised. Fail CLOSED for high-risk domains,
                    # stay resilient (allow) for benign ones — same risk-tiered
                    # policy as the execution-brief path above.
                    if gate_failure_is_blocking(prop):
                        logger.error(
                            "Proposal gate evaluation failed for %s — BLOCKING "
                            "dispatch (fail-closed, high-risk domain)",
                            prop["id"],
                            exc_info=True,
                        )
                        if self._event_bus:
                            from genesis.observability.types import Severity, Subsystem
                            await self._event_bus.emit(
                                Subsystem.AUTONOMY,
                                Severity.ERROR,
                                "autonomy.dispatch_gate.fail_closed",
                                "Gate eval error — proposal blocked (fail-closed)",
                                proposal_id=prop["id"],
                            )
                        continue
                    logger.error(
                        "Proposal gate evaluation failed for %s — allowing "
                        "dispatch (resilient: benign domain)",
                        prop["id"],
                        exc_info=True,
                    )

            # Content integrity check — detect degradation since creation.
            # Log-only for now; tighten to a gate if we see real degradation.
            stored_hash = prop.get("content_hash")
            stored_size = prop.get("content_size")
            if stored_hash is not None and stored_size is not None:
                from genesis.ego.integrity import content_hash as _chash
                from genesis.ego.integrity import content_size as _csize

                current_hash = _chash(prop["content"])
                current_size = _csize(prop["content"])
                if current_hash != stored_hash:
                    logger.warning(
                        "Proposal %s content hash mismatch — content may "
                        "have been modified since creation",
                        prop["id"],
                    )
                if stored_size > 0:
                    shrinkage = (stored_size - current_size) / stored_size * 100
                    if shrinkage > 15:
                        logger.warning(
                            "Proposal %s content shrank %.0f%% "
                            "(was %d, now %d bytes)",
                            prop["id"], shrinkage, stored_size, current_size,
                        )

            prompt = await self._build_dispatch_prompt(prop)
            action_type = prop.get("action_type", "")
            profile = _infer_profile(action_type)

            # Model selection: config override > profile-based default.
            # Investigations need Opus for deeper reasoning (verify APIs,
            # query event tables, question suspicious signals).
            model_override = self._config.dispatch_model_overrides.get(action_type)
            if model_override:
                model = CCModel(model_override)
            elif profile == "interact":
                model = CCModel.OPUS
            else:
                model = CCModel.SONNET

            # Atomically claim the proposal BEFORE spawning to prevent
            # double-dispatch (_process_execution_briefs is a second path,
            # and sweep can be triggered from cadence, Telegram, and dashboard).
            # Scope last line: a develop-stamped row is unclaimable while
            # self-development is disabled.
            claimed = await ego_crud.claim_proposal_for_dispatch(
                self._db, prop["id"],
                allow_develop=self._self_development_enabled(),
            )
            if not claimed:
                logger.debug(
                    "Proposal %s already claimed — skipping",
                    prop["id"],
                )
                continue

            try:
                request = DirectSessionRequest(
                    prompt=prompt,
                    profile=profile,
                    model=model,
                    effort=EffortLevel.HIGH,
                    notify=True,
                    source_tag="ego_dispatch",
                    caller_context=f"ego_proposal:{prop['id']}",
                )
                session_id = await self._direct_session_runner.spawn(request)
                await ego_crud.record_dispatch_session(
                    self._db, prop["id"], session_id=f"session:{session_id}",
                )
                dispatched.append(prop["id"])
                logger.info(
                    "Sweep dispatched proposal %s → session %s",
                    prop["id"],
                    session_id,
                )
                # Send execution notification to ego_proposals topic
                await self._notify_execution(prop, session_id)
            except Exception:
                logger.error(
                    "Sweep failed to dispatch proposal %s — reverting to approved",
                    prop["id"],
                    exc_info=True,
                )
                try:
                    # Revert so sweep can retry on next cycle
                    await ego_crud.revert_failed_dispatch(
                        self._db, prop["id"],
                    )
                except Exception:
                    logger.error(
                        "Failed to revert proposal %s — stuck at executed",
                        prop["id"],
                        exc_info=True,
                    )

        if dispatched:
            logger.info("Sweep dispatched %d approved proposal(s)", len(dispatched))
        return dispatched

    async def _build_dispatch_prompt(self, prop: dict) -> str:
        """Build enriched dispatch prompt with world model context."""
        parts = [
            f"Execute this approved proposal:\n\n{prop['content']}",
            f"\nExecution plan: {prop.get('execution_plan') or 'N/A'}",
            f"\nRationale: {prop.get('rationale') or ''}",
        ]

        # Post-dispatch verification context (shared renderer — the
        # execution-brief path appends the same block).
        eo_block = _required_outputs_block(prop.get("expected_outputs"))
        if eo_block:
            parts.append(eo_block)

        # World model context — ONLY for non-content dispatches.
        # Content dispatches get minimal context to prevent information
        # leakage (goals, contacts, events are leak vectors for published
        # content). The proposal content + exec plan + rationale is sufficient.
        if not _is_content_dispatch(prop):
            try:
                from genesis.db.crud import user_goals

                # origin="user": dispatched-session prompts label these as
                # the user's goals — ego-authored text must never masquerade
                # as a user directive downstream (injection surface).
                goals = await user_goals.list_active(self._db, origin="user")
                if goals:
                    goal_lines = [
                        f"- {g['title']} ({g['category']}, {g['priority']})" for g in goals[:5]
                    ]
                    parts.append("\n\nUser's active goals:\n" + "\n".join(goal_lines))
            except Exception:
                pass

            try:
                from genesis.db.crud import user_contacts

                contacts = await user_contacts.recently_active(self._db, days=14)
                if contacts:
                    contact_lines = [
                        f"- {c['name']} ({c.get('relationship', 'contact')})" for c in contacts[:5]
                    ]
                    parts.append("\nRelevant contacts:\n" + "\n".join(contact_lines))
            except Exception:
                pass

            try:
                from genesis.db.crud import memory_events

                events = await memory_events.upcoming_user_events(self._db, days=14)
                if events:
                    event_lines = [
                        f"- {e['object']} ({e.get('event_date', 'TBD')})" for e in events[:5]
                    ]
                    parts.append("\nUpcoming events:\n" + "\n".join(event_lines))
            except Exception:
                pass

        # Append content firewall rules to all dispatches as safety net
        parts.append(f"\n\n{_CONTENT_FIREWALL_RULES}")

        return "\n".join(parts)

    async def _notify_execution(self, prop: dict, session_id: str) -> None:
        """Send structured notification to ego_dispatches topic."""
        try:
            import html as html_mod

            tm = self._proposals._topic_manager
            if tm is None:
                return
            content = html_mod.escape(prop.get("content", "")[:200])
            action = html_mod.escape(prop.get("action_type", "unknown"))
            msg = f"<b>Dispatched</b> [{action}]: {content}\n<i>Session:</i> {session_id}"
            await tm.send_to_category("ego_dispatches", msg)
        except Exception:
            logger.debug("Failed to send execution notification", exc_info=True)


# -- User ego domain boundary -----------------------------------------------

# User ego blocked categories — infrastructure belongs to genesis ego.
# Uses prefix matching: "infrastructure" matches "infrastructure_bug", etc.
_USER_EGO_INFRA_PREFIXES = frozenset({
    "system_health", "infrastructure", "performance",
    "maintenance", "security", "cost_protection",
    "system_monitoring", "genesis_maintenance",
})


def _normalize_to_infra(category: str) -> bool:
    """Check if a category belongs to the infrastructure domain.

    Uses prefix matching to catch LLM-generated variants like
    'infrastructure_maintenance', 'infrastructure_bug', etc.
    """
    if not category:
        return False
    cat_lower = category.lower()
    return any(cat_lower.startswith(prefix) for prefix in _USER_EGO_INFRA_PREFIXES)


# -- Content dispatch detection + firewall rules ----------------------------

_CONTENT_DISPATCH_KEYWORDS = frozenset({
    "publish", "article", "medium", "post", "draft", "blog",
})
# "content" omitted — too broad for substring matching (matches
# "content_hash", "content error rate"). Caught by action_type check.


def _required_outputs_block(eo_raw: str | dict | None) -> str:
    """Render ``expected_outputs`` as the "Required Output Files" prompt block.

    Shared by ``_build_dispatch_prompt`` and the execution-brief path so every
    dispatched session — whichever path built its prompt — is told the exact
    deliverable paths that post-dispatch verification will check (file
    existence is a hard verification signal; a session never told the path
    would fail verification through no fault of its own). Returns ``""`` when
    there is nothing valid to render.

    Renders through ``parse_expected_outputs`` — the SAME validator the
    post-dispatch verifier uses — so a structurally malformed spec
    (``{"files": 123}``, non-string ``required_strings``) yields an empty
    block rather than raising while iterating/joining, and the rendered block
    can never disagree with what verification will actually check.
    """
    from genesis.ego.verification import parse_expected_outputs

    raw = json.dumps(eo_raw) if isinstance(eo_raw, dict) else eo_raw
    try:
        parsed = parse_expected_outputs(raw)
    except (ValueError, TypeError):
        return ""
    if parsed is None:
        return ""
    eo_lines = [
        "\n## CRITICAL — Required Output Files",
        "You MUST save output to these EXACT file paths.",
        "The system auto-verifies these paths after completion.",
        "Do NOT rename, add suffixes, version numbers, or use",
        "different filenames.",
        "",
    ]
    eo_lines.extend(f"  - {fpath}" for fpath in parsed.files)
    if parsed.min_size_bytes:
        eo_lines.append(f"\nMin size: {parsed.min_size_bytes} bytes")
    if parsed.required_strings:
        eo_lines.append(
            f"Required content: {', '.join(parsed.required_strings)}"
        )
    return "\n".join(eo_lines)


def _is_content_dispatch(prop: dict) -> bool:
    """Check if a proposal is a content/publishing dispatch.

    Used to apply information minimization at the dispatch boundary —
    content dispatches should NOT receive world model context (goals,
    contacts, events) that could leak into published output.
    """
    action_type = (prop.get("action_type") or "").lower()
    if action_type in ("outreach", "dispatch", "content", "publish"):
        return True
    content = (prop.get("content") or "").lower()
    return any(kw in content for kw in _CONTENT_DISPATCH_KEYWORDS)


_CONTENT_FIREWALL_RULES = """
## Content Firewall (externally-shared content only)
Principle: release no more information than the task requires.
- Use generic descriptions for private events ("a recent panel", not
  the event name)
- Use roles for people ("an engineer", not personal names)
- Never reference active job search, applications, or career workflows
- Never include calendar details, internal codenames, or infrastructure
- Biographical detail: only if directly relevant to the thesis
- When in doubt, omit. The user reviews before publish.
""".strip()


# -- Realist prompt & parser -----------------------------------------------

_NEUTRAL_STATUS = NEUTRAL_STATUS  # re-export for backwards compat


def _build_reconcile_prompt(
    drafts: list[dict],
    board: list[dict],
    covered_work: dict,
    *,
    ego_source: str = "",
) -> str:
    """Prompt for the reconcile stage: classify each freshly-drafted proposal
    against the existing pending board and a deterministic covered-work snapshot.

    Verdicts (one per draft, index-aligned):
      - new       — genuinely novel; nothing on the board or covered-work matches.
      - reaffirm  — a board item already covers it; re-validate, do not duplicate.
      - revise    — a board item covers it but this draft sharpens/updates it.
      - withdraw  — a board item is INVALIDATED by covered-work evidence (a job
                    already does it, or a merged PR closed it) and should retire.

    PR-5 only LOGS these (applies nothing); PR-6 acts on them.
    """

    def _clip(text: object, n: int = 200) -> str:
        return str(text or "")[:n].replace("\n", " ").replace("|", "/")

    # A genesis-ego revise carries a scope judgment for the SHARPENED content,
    # so the reconcile LLM must see the COMPLETE draft (content + execution_plan)
    # — a scope stamp made on a clipped draft can mis-classify develop work that
    # lives in the plan or past the clip. User-ego drafts keep the compact clip.
    _genesis = ego_source == "genesis_ego_cycle"

    def _draft_line(i: int, d: dict) -> str:
        action = d.get("action_type", "")
        if _genesis:
            content = str(d.get("content", "") or "").replace("\n", " ").replace("|", "/")
            plan = str(d.get("execution_plan", "") or "").replace("\n", " ").replace("|", "/")
            line = f"[{i}] action={action} :: {content}"
            if plan:
                line += f"  || execution_plan: {plan}"
            return line
        return f'[{i}] action={action} :: {_clip(d.get("content", ""))}'

    draft_lines = [_draft_line(i, d) for i, d in enumerate(drafts)]
    _now_iso = datetime.now(UTC).isoformat()

    def _due(b: dict) -> str:
        # Revalidation-cadence flag (PR-6a): a pending proposal past its
        # revalidate_at is overdue for a premise re-check. Advisory only —
        # never a kill (locked decision #2). Both are isoformat() UTC
        # strings (+00:00), so lexical compare == chronological (same basis
        # as the created_at ordering used by list_pending_proposals).
        rv = b.get("revalidate_at")
        return " ⚠due" if rv and str(rv) < _now_iso else ""

    board_lines = [
        f'- id={str(b.get("id", ""))[:12]} rev={b.get("revision_num", 1)}{_due(b)} '
        f'action={b.get("action_type", "")} :: {_clip(b.get("content", ""))}'
        for b in board
    ] or ["(board is empty)"]
    job_lines = [
        f'- {_clip(j.get("title"), 80)} [status={j.get("status")}] last_run={j.get("last_run")}'
        for j in covered_work.get("jobs", [])
    ] or ["(no active jobs)"]
    stale_lines = [
        f'- {s.get("job_name")}: running but not succeeded in '
        f'{round(float(s.get("gap_days") or 0), 1)}d'
        for s in covered_work.get("stale_jobs", [])
    ]
    pr_lines = [
        f'- PR#{p.get("pr_number")} {_clip(p.get("pr_title"), 60)} — '
        f'closed: {_clip(p.get("item_text"), 80)}'
        for p in covered_work.get("merged_prs", [])
    ] or ["(no recent merged-PR coverage)"]

    ego_label = (
        "operations (COO)" if ego_source == "genesis_ego_cycle" else "user-facing (CEO)"
    )
    nl = "\n"

    return f"""You are the RECONCILE stage of Genesis's {ego_label} ego cycle.

The ego just drafted the proposals below WITHOUT seeing its pending board (blind
drafting). Match each draft against the existing pending board and the
deterministic covered-work snapshot, and decide whether it is genuinely new or
already handled.

## Freshly drafted proposals (index-aligned)
{nl.join(draft_lines) if draft_lines else "(none)"}

## Pending board (already awaiting user decision)
(A ⚠due flag = this pending item is overdue for premise re-validation;
prefer a verdict that re-checks it against current reality.)
{nl.join(board_lines)}

## Covered work — deterministic ground truth (NOT memory)
Active scheduled jobs:
{nl.join(job_lines)}
Jobs running but not succeeding:
{nl.join(stale_lines) if stale_lines else "(none)"}
Recently merged PRs (work already shipped):
{nl.join(pr_lines)}

## Your task
For EACH draft (by index) output exactly one verdict:
- "new": nothing above covers it — genuinely novel work.
- "reaffirm": a pending board item ALREADY covers it — put the board id in target_id.
- "revise": a board item covers it but this draft sharpens/updates it — target_id = board id.
  For a genesis-ego revise, ALSO emit "scope" ("operate" | "develop") judging the
  SHARPENED content: OPERATE = diagnose/pull a reversible lever/dispatch a
  specific-defect investigation whose deliverable is escalated findings; DEVELOP =
  write/refactor code, change a schema, edit an install script, alter a config
  *value*, or dev-artifact work even read-only (PR review, tracing source to scope
  a fix). When unsure, "develop".
- "withdraw": the work is ALREADY COVERED by covered-work (an active job already does it,
  or a merged PR closed it). If a pending board item covers the same work, set target_id =
  that board id to retire it. If NO board item matches but the draft itself is already
  covered by an active job or merged PR, still use "withdraw" with target_id = null — this
  drops the redundant draft (there is nothing on the board to retire, but the work is
  handled). Put the covering evidence in reason.

Judge the SEMANTIC match yourself; do not require identical wording. When unsure, prefer "new".

Output ONLY the JSON array — no preamble, no explanation, no code fence, no text
before or after it. One object per draft, index-aligned:
[{{"index": 0, "verdict": "new|reaffirm|revise|withdraw", "target_id": "<board id or null>", "reason": "<one line>", "scope": "operate|develop (genesis-ego revise only)"}}]
"""


def _parse_reconcile_response(
    raw_text: str,
    num_drafts: int,
) -> dict[int, dict]:
    """Parse the reconcile stage's JSON response into per-draft verdicts.

    Returns {index: {"verdict": str, "target_id": str|None, "reason": str}}.
    On parse failure returns empty dict (every draft treated as "new").
    """
    if not raw_text or not raw_text.strip():
        return {}
    text = raw_text.strip()

    parsed = None
    with contextlib.suppress(json.JSONDecodeError):
        parsed = json.loads(text)
    if parsed is None:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
        if match:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(match.group(1).strip())
    if parsed is None:
        # Robust extraction: anchor on the real array-of-objects start "[{"
        # (optional whitespace between), greedy to the last "}]". Immune to
        # preamble prose containing stray brackets like "The draft [0] ...",
        # which the naive find("[")/rfind("]") slice below mis-grabs → JSON
        # error → every draft silently defaults to "new" (PR-6b replay gate
        # measured this firing ~13% of the time, whenever the model preambles).
        match = re.search(r"\[\s*\{.*\}\s*\]", text, re.DOTALL)
        if match:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(match.group(0))
    if parsed is None:
        first = text.find("[")
        last = text.rfind("]")
        if first != -1 and last > first:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(text[first : last + 1])

    if not isinstance(parsed, list):
        logger.warning("Reconcile response is not a JSON array: %.200s", text)
        return {}

    verdicts: dict[int, dict] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("index", -1))
        except (ValueError, TypeError):
            continue
        if idx < 0 or idx >= num_drafts:
            continue
        verdict = entry.get("verdict", "new")
        if verdict not in ("new", "reaffirm", "revise", "withdraw"):
            verdict = "new"
        target = entry.get("target_id")
        verdicts[idx] = {
            "verdict": verdict,
            "target_id": str(target) if target else None,
            "reason": str(entry.get("reason", ""))[:500],
        }
        # Scope for a revise's sharpened content (genesis-ego). Invalid/absent
        # stays absent → _reconcile_revise fails closed (keeps the draft as a
        # survivor for the realist to scope, never mutates the board item).
        _scope = entry.get("scope")
        if _scope in ("operate", "develop"):
            verdicts[idx]["scope"] = _scope
    return verdicts


def _build_realist_prompt(
    proposals: list[dict],
    recent_history: list[dict],
    *,
    ego_source: str = "",
    active_directives: list[dict] | None = None,
    widened: bool = False,
) -> str:
    """Build the realist evaluation prompt.

    Kept as small as possible — the realist prompt is ~2-3K input tokens
    vs the ego's 50-80K, so cost is modest even at Opus pricing.
    """
    history_lines = []
    if recent_history:
        history_lines.append("| Type | Topic | Outcome | When |")
        history_lines.append("|------|-------|---------|------|")
        for h in recent_history:
            action = h.get("action_type", "?")
            content = (h.get("content") or "")[:100].replace("\n", " ").replace("|", "/")
            status = _NEUTRAL_STATUS.get(h.get("status", ""), h.get("status", "?"))
            created = (h.get("created_at") or "")[:16]
            history_lines.append(f"| {action} | {content} | {status} | {created} |")
    else:
        history_lines.append("*No recent proposals.*")

    proposal_lines = []
    # Genesis-ego proposals carry a scope judgment (rule 8), so the realist must
    # see the COMPLETE proposal — develop intent can live in the execution_plan
    # or past a truncation point, and a scope stamp made on partial input can
    # mis-classify develop work as operate. User-ego keeps the compact form
    # (no scope field, and cost matters more there).
    _genesis = ego_source == "genesis_ego_cycle"
    for i, p in enumerate(proposals):
        action = p.get("action_type", "?")
        conf = p.get("confidence", 0.0)
        if _genesis:
            content = (p.get("content") or "").replace("\n", " ")
            plan = (p.get("execution_plan") or "").replace("\n", " ")
            line = f"{i}. [{action}] (confidence: {conf:.2f}) {content}"
            if plan:
                line += f"  || execution_plan: {plan}"
            proposal_lines.append(line)
        else:
            content = (p.get("content") or "")[:300].replace("\n", " ")
            proposal_lines.append(
                f"{i}. [{action}] (confidence: {conf:.2f}) {content}"
            )

    # Domain boundary context — ego-specific jurisdiction framing.
    ego_section = ""
    if ego_source == "genesis_ego_cycle":
        ego_section = """
## Ego Source
These proposals are from the **Genesis ego (COO/operations)**.
Its jurisdiction is Genesis infrastructure ONLY: system health,
performance, maintenance, and operational reliability. It has NO
jurisdiction over the user's career, content publishing, social media,
marketing, outreach strategy, job applications, networking, conferences,
personal scheduling, or external platforms Genesis doesn't operate.

"""
    elif ego_source == "user_ego_cycle":
        ego_section = """
## Ego Source
These proposals are from the **User ego (CEO)**.
Its jurisdiction is user value ONLY: career, content, goals,
networking, and personal advancement. It has NO jurisdiction over
Genesis infrastructure, system health, cost tracking, performance
monitoring, or internal maintenance.

"""

    domain_rule = ""
    if ego_source == "genesis_ego_cycle":
        domain_rule = """
7. **Domain boundary (operations ego only).** These proposals come from
   the operations ego. REJECT any proposal outside Genesis infrastructure.
   Career, job applications, content publishing, social media, marketing,
   outreach strategy, networking, conferences, personal scheduling, and
   external platforms are user ego domain. If a proposal mentions a
   user-domain topic as context for an infrastructure fix (e.g., "CDP
   dropped during a job application session"), AMEND to focus on the
   infrastructure component only and remove the user-domain framing.
"""
    elif ego_source == "user_ego_cycle":
        domain_rule = """
7. **Domain boundary (user ego only).** These proposals come from the
   user ego. REJECT any proposal about Genesis infrastructure, system
   health, cost optimization, performance tuning, or internal
   maintenance. Those belong to the Genesis ego (COO).
"""

    # Operate-vs-develop rubric (genesis/operations ego only). Second gate
    # behind the identity doc's "Operate, Don't Develop" mandate — catches a
    # develop-class proposal (code/schema/install/config-value change) if one
    # slips through drafting. Err toward the doc: reject only CLEAR develop
    # work; remediation of a specific operational defect is operate, not
    # develop.
    operate_rule = ""
    if ego_source == "genesis_ego_cycle":
        operate_rule = """
8. **Scope stamp — operate vs develop (operations ego only).** For EACH
   proposal, judge whether it OPERATES the running Genesis system or DEVELOPS
   it, and emit a "scope" field ("operate" or "develop") on that proposal's
   output entry. This field is REQUIRED on every genesis-ego proposal.
   - OPERATE: diagnose health/performance/reliability, pull reversible
     operational levers (restart, clear a queue, flush a cache, re-run a job),
     or dispatch an investigation/remediation for a SPECIFIC operational defect
     whose deliverable is findings escalated to the user.
   - DEVELOP: write or refactor code, change a database schema, edit an install
     script, alter a configuration *value* (threshold, interval, routing
     weight, budget cap) — OR dev-artifact work even read-only: review/approve
     a pull request, trace source code to scope a fix or refactor, audit code
     quality or design. The test is the deliverable: a patch or patch-plan =
     develop.
   - Symptom carve-out: diagnosing a LIVE operational symptom (failing backup,
     stuck breaker, silent emitter) is OPERATE even when the trail leads into
     code, AS LONG AS the stated deliverable is an escalation of findings, not
     a code change.
   The scope field does NOT by itself reject a proposal — judge pass/amend/
   reject on the other rules (feasibility, duplication, actionability). Scope
   is enforced structurally downstream. When in doubt, stamp "develop" (the
   safe default: it routes to review, never silently ships).
"""

    # Genesis-ego entries carry the required scope field; user-ego omits it.
    scope_field = (
        ', "scope": "operate|develop"'
        if ego_source == "genesis_ego_cycle"
        else ""
    )

    # Build Rule #1 based on ego source — genesis ego is allowed to
    # propose investigation dispatches (background sessions for diagnosis),
    # while user ego should do read-only work in-cycle.
    if ego_source == "genesis_ego_cycle":
        rule_1 = """
1. **Dispatch investigations are valid proposals.** The genesis ego may
   propose dispatching investigation sessions for issues that require
   dedicated time beyond the current cycle. Pure in-cycle reads (health
   checks, observation queries) should still be done in-cycle, but
   proposing a background session to diagnose a complex issue is a
   legitimate maintenance action. PASS these unless they are clearly
   something the ego could resolve with a single MCP tool call. Every
   dispatch/investigate proposal must name a concrete deliverable in
   expected_outputs (the findings file the dispatched session will write);
   when one is missing, AMEND the proposal to add it rather than
   rejecting."""
    else:
        rule_1 = """
1. **Read operations are NOT proposals.** Investigating, researching, reading,
   profiling, querying, checking, monitoring — these are things the ego should
   do during its normal cycle without asking permission. If a proposal is
   purely investigative with no write/action/outreach component, REJECT it:
   "Read operation — do this during your cycle, don't propose it.\""""

    # Directive exemption block — only when active critical/high directives
    # exist for this ego. The realist itself judges whether a draft addresses
    # a directive; the ego cannot self-grant an exemption.
    directive_section = ""
    _dir_lines = []
    for d in active_directives or []:
        _prio = str(d.get("priority", "?")).upper()
        _content = (d.get("content") or "")[:200].replace("\n", " ").replace("|", "/")
        _did = d.get("id", "?")
        _dir_lines.append(f"- [{_prio}] (id={_did}) {_content}")
    if _dir_lines:
        directive_section = (
            "\n## Active User Directives\n"
            "The user explicitly flagged these as important for this ego:\n"
            + "\n".join(_dir_lines)
            + "\n\n**Directive exemption:** If a proposal DIRECTLY ADDRESSES "
            "one of the directives above, do NOT reject it as a Zombie or "
            "Duplicate (Rule #2) — the user explicitly wants this work, even if "
            "a similar proposal was tried before. Judge the match yourself. All "
            "other rules (feasibility, actionability, domain boundary) still "
            "apply.\n"
        )

    # Header describes the ACTUAL contents of the history table above, which
    # widens to the full board when blind drafting is active (see
    # _filter_proposals). Keeping it honest matters — the realist is told it
    # "only knows what is in the history table" (Rule #6).
    history_header = (
        "## Full Pending Board + Recently Resolved (7d)"
        if widened
        else "## Recent Proposal History (48h)"
    )

    return f"""You are the Realist — a quality gate for ego proposals. Evaluate each
proposal and return a JSON array of verdicts.
{ego_section}{directive_section}
## Rules
{rule_1}

2. **Check for zombies and duplicates.**
   - ZOMBIE: If a proposal covers substantially the same topic as a recent
     proposal that was recycled/withdrawn/deferred/expired, and nothing has
     changed in the circumstances, REJECT: "Zombie — proposed before with
     no change in circumstances."
   - DUPLICATE: If a proposal covers substantially the same **topic** as a
     currently **pending** or **approved** proposal in the history table,
     REJECT: "Duplicate — same topic already pending/approved." Note: two
     proposals about the same project but covering different aspects (e.g.,
     different paper sections, different pipeline stages) are NOT duplicates.

3. **Check feasibility.** If a proposal requires a capability Genesis
   genuinely doesn't have, AMEND with a feasible alternative.

4. **Check actionability.** If the proposal is too vague to execute,
   AMEND with concrete steps.

5. **Err on the side of passing.** When in doubt, PASS. The user is the
   final gate. Your job is to catch clear issues, not second-guess
   creative proposals.

6. **Do not confabulate system state.** You only know what is in the
   history table above. Do NOT make claims about whether infrastructure,
   pipelines, or capabilities are "broken" or "working" based on
   patterns in the history. A proposal that failed before may succeed
   now — circumstances change. Judge the proposal on its own merits,
   not on inferred system state.
{domain_rule}{operate_rule}
{history_header}
{chr(10).join(history_lines)}

## New Proposals to Evaluate
{chr(10).join(proposal_lines)}

## Output Format
Return ONLY a JSON array, one entry per proposal (same order as input):
[{{"index": 0, "verdict": "pass|amend|reject", "reasoning": "brief explanation", "amended_content": "only if verdict is amend"{scope_field}}}]"""


def _parse_realist_response(
    raw_text: str,
    num_proposals: int,
) -> dict[int, dict]:
    """Parse the realist's JSON response into per-proposal verdicts.

    Returns {index: {"verdict": str, "reasoning": str, "amended_content": str?}}.
    On parse failure, returns empty dict (all proposals pass through).
    """
    if not raw_text or not raw_text.strip():
        return {}

    text = raw_text.strip()

    # Try direct parse
    parsed = None
    with contextlib.suppress(json.JSONDecodeError):
        parsed = json.loads(text)

    # Try markdown code block
    if parsed is None:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
        if match:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(match.group(1).strip())

    # Try bracket extraction
    if parsed is None:
        first = text.find("[")
        last = text.rfind("]")
        if first != -1 and last > first:
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(text[first : last + 1])

    if not isinstance(parsed, list):
        logger.warning("Realist response is not a JSON array: %.200s", text)
        return {}

    verdicts: dict[int, dict] = {}
    for entry in parsed:
        if not isinstance(entry, dict):
            continue
        try:
            idx = int(entry.get("index", -1))
        except (ValueError, TypeError):
            continue
        if idx < 0 or idx >= num_proposals:
            continue

        verdict = entry.get("verdict", "pass")
        if verdict not in ("pass", "amend", "reject"):
            verdict = "pass"

        verdicts[idx] = {
            "verdict": verdict,
            "reasoning": str(entry.get("reasoning", ""))[:500],
        }
        if verdict == "amend" and entry.get("amended_content"):
            verdicts[idx]["amended_content"] = str(entry["amended_content"])[:2000]
        # Scope stamp (genesis-ego only; user-ego entries omit it). An invalid
        # or absent value stays absent → the create chokepoint treats an
        # unstamped genesis-ego draft as fail-closed (dropped).
        _scope = entry.get("scope")
        if _scope in ("operate", "develop"):
            verdicts[idx]["scope"] = _scope

    return verdicts


_VALID_URGENCIES = frozenset({"low", "normal", "high", "critical"})

# -- Behavioral focus detection --------------------------------------------
#
# focus_summary must describe a TOPIC the ego is thinking about, never a
# BEHAVIORAL state.  This is a broad structural safety net — it catches
# any focus starting with a self-referential behavioral verb (holding,
# Focus sanitization removed — focus_summary is now system-computed
# from DB state (computed_focus.py), not ego-authored. The ego cannot
# encode behavioral states into focus because it doesn't write it.
#
# essential_knowledge.py retains its own copy of _BEHAVIORAL_FOCUS_RE
# as defense-in-depth for the essential knowledge injection path.


_INTERACT_TYPES = frozenset({
    "outreach", "dispatch", "publish",
    "code_change", "refactor",
    "maintenance", "config", "optimize",
    "email", "apply",
    "notification", "alert",
    "content", "post",
    "purchase", "payment",
})
_RESEARCH_TYPES = frozenset({
    "investigate", "research", "analyze",
    "diagnose", "monitor",
})


def _infer_profile(action_type: str) -> str:
    """Map proposal action_type to a DirectSession profile.

    Covers all action_types from autonomy/classification.py's
    ACTION_TYPE_DOMAIN_MAP.  Defaults to ``research`` (not ``observe``)
    so unrecognized types can at least write findings.
    """
    if action_type in _INTERACT_TYPES:
        return "interact"
    if action_type in _RESEARCH_TYPES:
        return "research"
    return "research"


def _validate_output(data: dict) -> dict | None:
    """Minimal validation of ego output structure.

    Checks required fields exist with correct types.
    Sanitizes individual proposal fields to prevent DB constraint violations.
    Returns data if valid, None if not.
    """
    if not isinstance(data.get("proposals"), list):
        logger.warning("Ego output missing or invalid 'proposals' field")
        return None
    if not isinstance(data.get("focus_summary"), str):
        logger.warning("Ego output missing or invalid 'focus_summary' field")
        return None
    # follow_ups is no longer required in the output contract.
    # Accept presence or absence gracefully.
    if "follow_ups" in data and not isinstance(data["follow_ups"], list):
        data["follow_ups"] = []

    # Focus sanitization removed — focus_summary is system-computed
    # (computed_focus.py). The ego's authored focus is logged in
    # ego_cycles for audit but not persisted to ego_state.

    # Sanitize individual proposals to prevent DB constraint violations.
    for p in data["proposals"]:
        if not isinstance(p, dict):
            continue
        if p.get("urgency") not in _VALID_URGENCIES:
            p["urgency"] = "normal"
        try:
            p["confidence"] = float(p.get("confidence", 0.0))
        except (ValueError, TypeError):
            p["confidence"] = 0.0

    # Sanitize knowledge_updates — legacy field, log if ego still outputs it.
    if "knowledge_updates" in data:
        raw = data["knowledge_updates"]
        if isinstance(raw, list) and raw:
            logger.info(
                "Ego output contains %d knowledge_updates (notepad removed, ignored)",
                len(raw),
            )
        del data["knowledge_updates"]

    # Sanitize intentions — validate structure.
    if "intentions" in data:
        raw = data["intentions"]
        if not isinstance(raw, dict):
            data["intentions"] = {"review": [], "new": []}
        else:
            # Sanitize review entries
            review = raw.get("review", [])
            if not isinstance(review, list):
                review = []
            raw["review"] = [
                r for r in review
                if isinstance(r, dict)
                and isinstance(r.get("id"), str)
                and r.get("action") in ("keep", "fire", "withdraw", "renew")
            ]
            # Sanitize new entries
            new = raw.get("new", [])
            if not isinstance(new, list):
                new = []
            raw["new"] = [
                n for n in new
                if isinstance(n, dict)
                and isinstance(n.get("content"), str)
                and isinstance(n.get("trigger_condition"), str)
            ]
            data["intentions"] = raw

    # Sanitize resolved_directives — filter malformed entries.
    if "resolved_directives" in data:
        raw = data["resolved_directives"]
        if not isinstance(raw, list):
            data["resolved_directives"] = []
        else:
            data["resolved_directives"] = [
                r
                for r in raw
                if isinstance(r, dict)
                and isinstance(r.get("id"), str)
                and r["id"]
            ]

    # Sanitize goal_assessment — optional free text, string only.
    if "goal_assessment" in data and not isinstance(
        data["goal_assessment"], str
    ):
        data["goal_assessment"] = ""

    # Sanitize goal_status_recommendation — optional enum.
    _VALID_GOAL_RECS = ("continue", "pause", "deprioritize", "close")
    if (
        "goal_status_recommendation" in data
        and data["goal_status_recommendation"] not in _VALID_GOAL_RECS
    ):
        del data["goal_status_recommendation"]

    # Sanitize own_goal_creations / own_goal_reviews — the genesis ego's
    # additive-autonomy keys (PR-3b). Structural validation only (types,
    # enums, length clamps mirroring the user_goals CHECK constraints);
    # jurisdiction (source_tag), caps, and dedupe are enforced by the
    # handlers in _process_cycle_output.
    if "own_goal_creations" in data:
        raw = data["own_goal_creations"]
        cleaned: list[dict] = []
        if isinstance(raw, list):
            from genesis.ego.goal_actions import (
                VALID_GOAL_TYPES,
                VALID_OWN_GOAL_CATEGORIES,
            )

            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                title = entry.get("title")
                if not isinstance(title, str) or not title.strip():
                    continue
                # Operational lanes only — career/financial/relationship are
                # user-life categories, out of the genesis ego's jurisdiction
                # even for its own goals.
                if entry.get("category") not in VALID_OWN_GOAL_CATEGORIES:
                    continue
                # 'critical' is reserved for the user's goals — an own goal
                # never outranks a user directive by construction.
                if entry.get("priority", "medium") not in ("low", "medium", "high"):
                    entry["priority"] = "medium"
                if entry.get("goal_type", "milestone") not in VALID_GOAL_TYPES:
                    entry["goal_type"] = "milestone"
                entry["title"] = title.strip()[:120]
                desc = entry.get("description")
                entry["description"] = (
                    desc.strip()[:1000] if isinstance(desc, str) else None
                )
                cd = entry.get("cadence_days")
                if isinstance(cd, bool) or not isinstance(cd, int):
                    entry["cadence_days"] = None
                else:
                    # 3–60d: no self-assigned daily review churn, and never
                    # an unreviewable-forever horizon.
                    entry["cadence_days"] = max(3, min(60, cd))
                cleaned.append(entry)
        data["own_goal_creations"] = cleaned

    if "own_goal_reviews" in data:
        raw = data["own_goal_reviews"]
        data["own_goal_reviews"] = [
            r
            for r in (raw if isinstance(raw, list) else [])
            if isinstance(r, dict)
            and isinstance(r.get("goal_id"), str)
            and r["goal_id"]
            and r.get("recommendation") in _VALID_GOAL_RECS
        ]

    return data
