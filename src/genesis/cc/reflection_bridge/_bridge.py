"""CCReflectionBridge — core orchestration class.

Dispatches Light/Deep/Strategic reflections to Claude Code background
sessions. Delegates prompt building to _prompts and output handling to
_output submodules.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.autonomy.autonomous_dispatch import AutonomousDispatchRequest
from genesis.autonomy.dispatch_gate import check_dispatch_preconditions
from genesis.autonomy.types import ActionClass, ApprovalDecision, AutonomyCategory
from genesis.awareness.types import Depth
from genesis.cc.constants import RATE_LIMIT_DEFERRAL_TTL_S
from genesis.cc.reflection_bridge._output import (
    format_topic_summary,
    route_deep_output,
    salvage_deep_reflection_json,
    send_light_topic_summary,
    send_to_topic,
    store_reflection_output,
)
from genesis.cc.reflection_bridge._prompts import (
    build_reflection_prompt,
    load_prompt_file,
    system_prompt_for_depth,
)
from genesis.cc.reflection_bridge.reflection_models_config import effort_for_depth, model_for_depth
from genesis.cc.types import CCInvocation, CCModel, EffortLevel, SessionType, background_session_dir
from genesis.db.crud import cc_sessions as cc_sessions_crud
from genesis.identity.learned_read import learned_text
from genesis.identity.paths import read_identity
from genesis.observability.call_site_recorder import record_last_run
from genesis.observability.session_context import set_session_id as _set_obs_session
from genesis.observability.spans import SpanKind, start_span
from genesis.perception.types import ReflectionResult
from genesis.util.inflight import inflight

if TYPE_CHECKING:
    from genesis.cc.protocol import AgentProvider
    from genesis.perception.context import ContextAssembler
    from genesis.reflection.context_gatherer import ContextGatherer
    from genesis.reflection.output_router import OutputRouter
    from genesis.resilience.cc_budget import CCBudgetTracker
    from genesis.resilience.deferred_work import DeferredWorkQueue

logger = logging.getLogger(__name__)

_DEPTH_TIMEOUT_S = {
    Depth.LIGHT: 600,
    Depth.DEEP: 1800,
    Depth.STRATEGIC: 3600,
}

_DEPTH_CALL_SITE = {
    Depth.DEEP: "5_deep_reflection",
    Depth.STRATEGIC: "6_strategic_reflection",
    Depth.LIGHT: "4_light_reflection",
}

_DOWNGRADE_RETRY_BACKOFF_S = 30

_DEFAULT_PROMPT_DIR = Path(__file__).resolve().parent.parent.parent / "identity"


# Session rows a reflection run has opened (see _rows_end_on_raise). None
# outside a run, so a row created elsewhere is never tracked here.
_OPEN_ROWS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "reflection_open_rows", default=None
)


def _track_row(session_id: str) -> None:
    rows = _OPEN_ROWS.get()
    if rows is not None:
        rows.append(session_id)


def _reflection_lockdown_kwargs(mcp_profile: str) -> dict:
    """Read-only reflection tool lockdown as CCInvocation kwargs.

    Every reflection entry point (the depth-based ``_reflect_inner`` path, the weekly
    self-assessment, and the quality-calibration arm) MUST route through this so no
    arm silently runs unrestricted. Returns a genesis-only ``mcp_config`` (the given
    profile), the derived read-only ``disallowed_tools`` denylist, and
    ``strict_mcp_config=True`` so ``--mcp-config`` is authoritative (user-scoped
    ``~/.claude.json`` servers never leak in — verified additive without strict).

    Fail-closed: on any config-generation error, points ``mcp_config`` at the shipped
    empty ``config/no_mcp.json`` (never None — avoids the untested bare-strict combo)
    and denies the built-ins + both reflection MCP servers wholesale.
    """
    from genesis.cc.session_config import SessionConfigBuilder

    try:
        _mcp = SessionConfigBuilder()
        mcp_path = _mcp.build_mcp_config(mcp_profile)
        reflection_disallowed = _mcp.build_reflection_disallowed()
        # Fail-closed: never leave mcp_config None under strict (see docstring).
        if mcp_path is None:
            mcp_path = _mcp.build_mcp_config("none")
    except Exception:
        logger.warning(
            "Reflection MCP/tool config generation failed, using fail-closed defaults",
            exc_info=True,
        )
        from genesis.cc.session_config import (
            _REFLECTION_DENY_BUILTINS,
            _REFLECTION_MCP_SERVERS,
        )
        from genesis.env import repo_root

        try:
            mcp_path = str(repo_root() / "config" / "no_mcp.json")
        except Exception:
            mcp_path = None  # last resort; strict_mcp_config still forces zero servers
        reflection_disallowed = list(_REFLECTION_DENY_BUILTINS) + [
            f"mcp__{server}__*" for server, _ in _REFLECTION_MCP_SERVERS
        ]
    return {
        "mcp_config": mcp_path,
        "disallowed_tools": reflection_disallowed,
        "strict_mcp_config": True,
    }


_DEPTH_AUTONOMY_LEVEL = {
    Depth.LIGHT: 1,
    Depth.DEEP: 2,
    Depth.STRATEGIC: 3,
}


class CCReflectionBridge:
    """Dispatches Light/Deep/Strategic reflections to Claude Code background sessions."""

    def __init__(
        self,
        *,
        session_manager,
        invoker: AgentProvider,
        db,
        event_bus=None,
        prompt_dir: Path | None = None,
        context_gatherer: ContextGatherer | None = None,
        output_router: OutputRouter | None = None,
        cc_budget: CCBudgetTracker | None = None,
        deferred_queue: DeferredWorkQueue | None = None,
    ):
        self._session_manager = session_manager
        self._invoker = invoker
        self._db = db
        self._event_bus = event_bus
        self._prompt_dir = prompt_dir or _DEFAULT_PROMPT_DIR
        self._context_gatherer = context_gatherer
        self._output_router = output_router
        self._cc_budget = cc_budget
        self._deferred_queue = deferred_queue
        self._context_assembler: ContextAssembler | None = None
        self._topic_manager = None
        self._autonomous_dispatcher = None
        # Model router (route_call) for the deep-reflection JSON salvage retry.
        self._router = None

    # ── Injection setters (for late binding) ──────────────────────────

    def set_context_gatherer(self, gatherer: ContextGatherer) -> None:
        self._context_gatherer = gatherer

    def set_output_router(self, router: OutputRouter) -> None:
        self._output_router = router

    def set_cc_budget(self, budget: CCBudgetTracker) -> None:
        self._cc_budget = budget

    def set_deferred_queue(self, queue: DeferredWorkQueue) -> None:
        self._deferred_queue = queue

    def set_context_assembler(self, assembler: ContextAssembler) -> None:
        """Set ContextAssembler for enriched light reflection prompts."""
        self._context_assembler = assembler

    def set_topic_manager(self, manager: object) -> None:
        """Set TopicManager for routing output to forum topics."""
        self._topic_manager = manager

    def set_autonomous_dispatcher(self, dispatcher: object) -> None:
        """Set the API-first autonomous dispatch router."""
        self._autonomous_dispatcher = dispatcher

    def set_router(self, router: object) -> None:
        """Set the model router (route_call) used for the deep-reflection JSON
        salvage retry. Optional — salvage no-ops when unset."""
        self._router = router

    # ── Main reflection entry point ───────────────────────────────────

    def _model_for_depth(self, depth: Depth) -> CCModel:
        return model_for_depth(depth)

    def _effort_for_context(
        self, depth: Depth, tick=None, escalation_source: str | None = None
    ) -> EffortLevel:
        """Effort level per depth — config-driven via the reflection_models domain."""
        # GROUNDWORK(v4-executor): escalation_source will drive executor effort.
        if depth == Depth.DEEP and escalation_source:
            logger.debug("Deep reflection triggered by %s", escalation_source)
        return effort_for_depth(depth) or EffortLevel.MEDIUM

    async def _check_throttle(self, priority: int, work_type: str) -> ReflectionResult | None:
        """Check CC budget throttling. Returns a deferred result if throttled, None otherwise."""
        if self._cc_budget is None:
            return None
        if not await self._cc_budget.should_throttle(requested_priority=priority):
            return None
        logger.warning("CC throttled, deferring %s", work_type)
        if self._deferred_queue:
            await self._deferred_queue.enqueue(
                work_type=work_type,
                call_site_id=None,
                priority=30 if work_type == "reflection" else 40,
                payload=json.dumps({"work_type": work_type}),
                reason="CC throttled",
                staleness_policy="ttl",
                staleness_ttl_s=RATE_LIMIT_DEFERRAL_TTL_S,
            )
        return ReflectionResult(success=False, reason=f"CC throttled — {work_type} deferred")

    def _check_dispatch_gate(
        self,
        depth: Depth,
        *,
        earned_level: int | None = None,
    ) -> ReflectionResult | None:
        """Pre-dispatch autonomy gate."""
        required_level = _DEPTH_AUTONOMY_LEVEL.get(depth, 1)
        if earned_level is None:
            earned_level = 3  # BACKGROUND_COGNITIVE ceiling
        decision = check_dispatch_preconditions(
            category=AutonomyCategory.BACKGROUND_COGNITIVE.value,
            required_level=required_level,
            action_class=ActionClass.REVERSIBLE,
            earned_level=earned_level,
        )
        if decision == ApprovalDecision.BLOCK:
            logger.warning(
                "Dispatch gate BLOCKED %s reflection (required L%d, ceiling exceeded)",
                depth.value,
                required_level,
            )
            return ReflectionResult(
                success=False,
                reason=f"Dispatch gate blocked {depth.value} reflection (L{required_level} exceeds ceiling)",
            )
        if decision == ApprovalDecision.PROPOSE:
            logger.info(
                "Dispatch gate PROPOSE for %s reflection (required L%d) — proceeding in V3",
                depth.value,
                required_level,
            )
        return None

    async def reflect(
        self,
        depth: Depth,
        tick,
        *,
        db,
        escalation_source: str | None = None,
        skip_approval: bool = False,
    ) -> ReflectionResult:
        """Run a reflection cycle (traced).

        Opens a ``reflection.cycle`` span so the LLM/CC spans this cycle triggers
        nest under it (one trace per cycle). Best-effort — a no-op when capture
        is disabled; never alters reflection behavior.
        """
        with (
            start_span(
                "reflection.cycle",
                SpanKind.OPERATION,
                attributes={"depth": getattr(depth, "value", str(depth))},
            ) as span,
            contextlib.ExitStack() as units,
        ):
            # A CLI reflection registers as in-flight work from its session's
            # creation until this returns: the corpus recording, routing and
            # delivery after the Claude run are lost to a restart too
            # (genesis.util.inflight). An API-only reflection registers nothing.
            async with self._rows_end_on_raise():
                result = await self._reflect_inner(
                    depth,
                    tick,
                    db=db,
                    escalation_source=escalation_source,
                    skip_approval=skip_approval,
                    inflight_units=units,
                )
            with contextlib.suppress(Exception):
                span.set_attr("success", result.success)
            return result

    async def _reflect_inner(
        self,
        depth: Depth,
        tick,
        *,
        db,
        escalation_source: str | None = None,
        skip_approval: bool = False,
        inflight_units: contextlib.ExitStack | None = None,
    ) -> ReflectionResult:
        """Run reflection via CC background session or API fallback."""
        # Check CC budget before proceeding
        throttle_result = await self._check_throttle(priority=2, work_type="reflection")
        if throttle_result is not None:
            return throttle_result

        # Pre-dispatch autonomy gate
        gate_result = self._check_dispatch_gate(depth)
        if gate_result is not None:
            return gate_result

        model = self._model_for_depth(depth)
        effort = self._effort_for_context(depth, tick=tick, escalation_source=escalation_source)

        # Check if there's pending work (Phase 7 enriched path)
        if self._context_gatherer and depth == Depth.DEEP:
            pending = await self._context_gatherer.detect_pending_work(db)
            if not pending.has_any_work:
                logger.info("Deep reflection skipped — no pending work")
                return ReflectionResult(
                    success=True,
                    reason="No pending work for deep reflection",
                )

        # 1. Build prompt
        prompt, gathered_obs_ids, gathered_surplus_ids = await build_reflection_prompt(
            depth,
            tick,
            db=db,
            context_gatherer=self._context_gatherer,
            context_assembler=self._context_assembler,
            prompt_dir=self._prompt_dir,
        )

        # 2. Prepare CLI invocation. Read-only tool lockdown via the shared helper
        # (single source of truth for ALL reflection entry points — this path plus
        # the weekly-assessment and quality-calibration arms). LIGHT loads no MCP;
        # DEEP/STRATEGIC load the genesis-only "reflection" profile. The helper
        # derives the read-only denylist and sets strict so user-scoped
        # ~/.claude.json servers can't leak in (--mcp-config is additive without it).
        _reflection_profile = "reflection" if depth in (Depth.DEEP, Depth.STRATEGIC) else "none"
        _lockdown = _reflection_lockdown_kwargs(_reflection_profile)
        invocation = CCInvocation(
            prompt=prompt,
            expect_output=True,  # silent-cap detection (reflection always emits text)
            model=model,
            effort=effort,
            timeout_s=_DEPTH_TIMEOUT_S.get(depth, 300),
            system_prompt=self._system_prompt_for_depth(depth),
            skip_permissions=True,
            disallowed_tools=_lockdown["disallowed_tools"],
            mcp_config=_lockdown["mcp_config"],
            strict_mcp_config=_lockdown["strict_mcp_config"],
            working_dir=background_session_dir(),
            report_status=True,
            stream_idle_timeout_ms=(
                _DEPTH_TIMEOUT_S.get(depth, 300) * 1000
                if depth in (Depth.DEEP, Depth.STRATEGIC)
                else None
            ),
        )
        output = None
        used_cli = True
        session_id = f"api:{depth.value.lower()}"
        if self._autonomous_dispatcher is not None:
            reflection_policy_id = f"reflection_{depth.value.lower()}"

            decision = await self._autonomous_dispatcher.route(
                request=AutonomousDispatchRequest(
                    subsystem="reflection",
                    policy_id=reflection_policy_id,
                    action_label=f"{depth.value.lower()} reflection",
                    messages=[
                        {"role": "system", "content": self._system_prompt_for_depth(depth)},
                        {"role": "user", "content": prompt},
                    ],
                    cli_invocation=invocation,
                    api_call_site_id=_DEPTH_CALL_SITE.get(depth),
                    cli_fallback_allowed=True,
                    approval_required_for_cli=not skip_approval,
                    approval_key_stable=True,
                    context={"depth": depth.value},
                ),
            )
            if decision.mode == "blocked":
                return ReflectionResult(success=False, reason=decision.reason)
            if decision.mode == "api":
                output = decision.output
                used_cli = False

        if output is None:
            skill_tags = [f"{depth.value.lower()}-reflection"]
            try:
                sess = await self._session_manager.create_background(
                    session_type=SessionType.BACKGROUND_REFLECTION,
                    model=model,
                    effort=effort,
                    source_tag=f"reflection_{depth.value.lower()}",
                    skill_tags=skill_tags,
                    dispatch_mode="cli",
                )
                session_id = sess["id"]
                _track_row(session_id)
                _set_obs_session(session_id)
                if inflight_units is not None:
                    inflight_units.enter_context(
                        inflight(
                            "reflection", f"reflection_{depth.value.lower()}", item_id=session_id
                        )
                    )
            except Exception:
                logger.exception("Failed to create background session for %s", depth.value)
                return ReflectionResult(success=False, reason="Session creation failed")

            async def _on_spawn(pid: int) -> None:
                try:
                    await cc_sessions_crud.set_pid(self._db, session_id, pid)
                except Exception:
                    logger.warning("set_pid failed for session %s", session_id[:8], exc_info=True)

            invocation = dataclasses.replace(invocation, on_spawn=_on_spawn)
            output = await self._invoker.run(invocation)

        # Model downgrade response (Layer 2)
        if used_cli and output.downgraded and depth == Depth.STRATEGIC:
            logger.warning(
                "Strategic reflection got downgraded model (%s -> %s), retrying after %ds backoff",
                model,
                output.model_used,
                _DOWNGRADE_RETRY_BACKOFF_S,
            )
            await asyncio.sleep(_DOWNGRADE_RETRY_BACKOFF_S)
            try:
                retry_output = await self._invoker.run(invocation)
            except Exception:
                logger.warning(
                    "Strategic reflection retry failed, using original downgraded output",
                    exc_info=True,
                )
                retry_output = None
            if retry_output is not None and not retry_output.downgraded:
                output = retry_output
            elif retry_output is not None:
                logger.warning(
                    "Strategic reflection retry still downgraded (%s), "
                    "proceeding with degraded output",
                    retry_output.model_used,
                )
                output = retry_output
                if self._event_bus:
                    from genesis.observability.types import Severity, Subsystem

                    await self._event_bus.emit(
                        Subsystem.REFLECTION,
                        Severity.WARNING,
                        "reflection.model_degraded",
                        f"Strategic reflection fell back from {model} to "
                        f"{retry_output.model_used} after retry",
                        requested_model=str(model),
                        actual_model=retry_output.model_used or "unknown",
                        depth=depth.value,
                    )
        elif used_cli and output.downgraded and depth == Depth.DEEP:
            logger.warning(
                "Deep reflection model downgraded (%s -> %s), proceeding with weaker model",
                model,
                output.model_used,
            )
            if self._event_bus:
                from genesis.observability.types import Severity, Subsystem

                await self._event_bus.emit(
                    Subsystem.REFLECTION,
                    Severity.WARNING,
                    "reflection.model_degraded",
                    f"Deep reflection fell back from {model} to {output.model_used}",
                    requested_model=str(model),
                    actual_model=output.model_used or "unknown",
                    depth=depth.value,
                )

        # Write cc_session_id after all retries resolve (Issue A: must be
        # after the retry block because retries produce new CC sessions).
        if used_cli and session_id and not session_id.startswith("api:") and output.session_id:
            try:
                await cc_sessions_crud.update_cc_session_id(
                    self._db,
                    session_id,
                    cc_session_id=output.session_id,
                )
            except Exception:
                logger.warning(
                    "Failed to write cc_session_id for %s",
                    session_id[:8],
                    exc_info=True,
                )

        if output.is_error:
            logger.error(
                "CC %s reflection failed: %s",
                depth.value,
                output.error_message,
            )
            if used_cli:
                await self._session_manager.fail(session_id, reason=output.error_message)
            return ReflectionResult(success=False, reason=output.error_message)

        if used_cli:
            if depth != Depth.DEEP:
                # A DEEP run ends its row after routing (below), whose verdict
                # can still turn it into a failure.
                await self._complete(session_id, output)

            await record_last_run(
                db,
                _DEPTH_CALL_SITE.get(depth, f"cc_reflection_{depth.value.lower()}"),
                provider="cc",
                model_id=output.model_used or str(model),
                response_text=output.text,
                input_tokens=output.input_tokens,
                output_tokens=output.output_tokens,
            )

        # 4b. Record corpus entry (prompt + raw output, before gating)
        try:
            from genesis.cc.reflection_bridge._prompts import _light_focus_area
            from genesis.db.crud import reflection_corpus

            _focus = _light_focus_area(tick) if depth == Depth.LIGHT else None
            await reflection_corpus.record(
                db,
                depth=depth.value,
                prompt_text=prompt,
                response_text=output.text or "",
                tick_id=getattr(tick, "tick_id", None),
                focus_area=_focus,
                model_used=output.model_used or str(model),
            )
        except Exception:
            logger.debug("Corpus recording failed (table may not exist yet)", exc_info=True)

        # 4c. Salvage: a DEEP session that ended in PROSE (no fenced JSON) fails
        # both parse sites and silently discards its cognitive output (~40% of
        # runs). Re-derive the structured JSON via one routed LLM call and use it
        # for BOTH routing and the topic summary. The RAW output.text is kept in
        # the corpus above for audit. Strictly additive: when no salvage is needed
        # (already parseable) or salvage fails, deep_text stays output.text and
        # behavior is unchanged.
        deep_text = output.text
        if depth == Depth.DEEP:
            salvaged = await salvage_deep_reflection_json(output.text, self._router)
            if salvaged is not None:
                deep_text = salvaged
                logger.info(
                    "Deep reflection ended in prose — structured JSON re-derived via salvage"
                )
                if self._event_bus:
                    from genesis.observability.types import Severity, Subsystem

                    await self._event_bus.emit(
                        Subsystem.REFLECTION,
                        Severity.WARNING,
                        "deep_reflection.salvaged",
                        "Deep reflection ended in prose; structured JSON re-derived via salvage",
                        depth=depth.value,
                    )

        # 5. Route output
        routing_failed = False
        if self._output_router and depth == Depth.DEEP:
            try:
                routing_summary = await route_deep_output(
                    deep_text,
                    db=db,
                    output_router=self._output_router,
                    gathered_obs_ids=gathered_obs_ids,
                    gathered_surplus_ids=gathered_surplus_ids,
                    tick_signal_names=({s.name for s in tick.signals} if tick.signals else None),
                )
                if routing_summary.get("parse_failed") or routing_summary.get("empty_output"):
                    routing_failed = True
            except Exception:
                logger.error(
                    "Deep output routing failed — falling back to legacy store",
                    exc_info=True,
                )
                await store_reflection_output(depth, tick, output, db=db)
        else:
            await store_reflection_output(depth, tick, output, db=db)
            # Mark influenced for non-deep paths (strategic, light) that
            # go through store_reflection_output instead of OutputRouter
            if gathered_obs_ids and output.text and output.text.strip():
                try:
                    from genesis.db.crud import observations

                    await observations.mark_influenced_batch(db, list(gathered_obs_ids))
                except Exception:
                    logger.warning("Failed to mark influenced observations", exc_info=True)

        if used_cli and depth == Depth.DEEP:
            # Output the router could not read (even after salvage) is a failed
            # run whatever the session reported, as in the weekly jobs.
            await self._complete(session_id, output, parse_failed=routing_failed)

        # 6. Send to topic — parsed-fields summary only, never raw output.text.
        # Use the salvaged JSON (deep_text) so a prose-ended deep reflection shows
        # a real summary instead of the "not parseable" stub. A light summary
        # the model flags unchanged is not posted while no condition changed
        # since the last full post (its output was stored above); a periodic
        # "no change" stub keeps the topic live.
        summary = format_topic_summary(depth, output, text=deep_text)
        if depth == Depth.LIGHT:
            await send_light_topic_summary(
                session_id,
                summary,
                source_text=output.text or "",
                topic_manager=self._topic_manager,
                db=db,
                tick=tick,
            )
        else:
            await send_to_topic(session_id, depth, summary, topic_manager=self._topic_manager)

        logger.info(
            "%s %s reflection completed (cost=$%.4f, tokens=%d+%d)",
            "CLI" if used_cli else "API",
            depth.value,
            output.cost_usd,
            output.input_tokens,
            output.output_tokens,
        )

        if routing_failed:
            return ReflectionResult(
                success=False,
                reason=f"{depth.value} reflection output was unparseable or empty — recorded as failure",
            )

        return ReflectionResult(
            success=True,
            reason=f"{'CLI' if used_cli else 'API'} {depth.value} reflection completed",
        )

    # ── Weekly jobs ───────────────────────────────────────────────────

    async def run_weekly_assessment(self, db) -> ReflectionResult:
        """Run weekly self-assessment via CC background session (registered as
        in-flight work for the whole call; genesis.util.inflight)."""
        with inflight("reflection", "weekly_assessment"):
            async with self._rows_end_on_raise():
                return await self._run_weekly_assessment(db)

    async def _run_weekly_assessment(self, db) -> ReflectionResult:
        throttle_result = await self._check_throttle(priority=3, work_type="weekly_assessment")
        if throttle_result is not None:
            return throttle_result

        gate_result = self._check_dispatch_gate(Depth.DEEP)
        if gate_result is not None:
            return gate_result

        if not self._context_gatherer:
            return ReflectionResult(success=False, reason="No context gatherer available")

        data = await self._context_gatherer.gather_for_assessment(db)

        try:
            sess = await self._session_manager.create_background(
                session_type=SessionType.BACKGROUND_REFLECTION,
                model=CCModel.SONNET,
                effort=EffortLevel.HIGH,
                source_tag="weekly_assessment",
                skill_tags=["self-assessment"],
            )
            _track_row(sess["id"])
            _set_obs_session(sess["id"])
        except Exception:
            logger.exception("Failed to create assessment session")
            return ReflectionResult(success=False, reason="Session creation failed")

        prompt = (
            "Perform a weekly self-assessment.\n\n"
            f"## Assessment Data\n\n```json\n{json.dumps(data, indent=2)}\n```\n\n"
            "Evaluate each of the 6 dimensions using this data."
        )

        # Read-only reflection lockdown (shared with _reflect_inner + calibration):
        # genesis health+memory read tools only, strict scoping, no user-scoped leak.
        _lockdown = _reflection_lockdown_kwargs("reflection")
        invocation = CCInvocation(
            prompt=prompt,
            expect_output=True,  # silent-cap detection (weekly assessment output)
            model=CCModel.SONNET,
            effort=EffortLevel.HIGH,
            system_prompt=load_prompt_file("SELF_ASSESSMENT.md", self._prompt_dir),
            skip_permissions=True,
            disallowed_tools=_lockdown["disallowed_tools"],
            mcp_config=_lockdown["mcp_config"],
            strict_mcp_config=_lockdown["strict_mcp_config"],
            working_dir=background_session_dir(),
            report_status=True,
        )
        output = await self._invoker.run(invocation)

        if output.is_error:
            await self._session_manager.fail(sess["id"], reason=output.error_message)
            return ReflectionResult(success=False, reason=output.error_message)

        parsed = None
        parse_raised = False
        if self._output_router:
            from genesis.reflection.output_router import parse_weekly_assessment_output

            try:
                parsed = parse_weekly_assessment_output(output.text)
            except Exception:
                # Parsed before the row is ended, so a raise must not strand it.
                logger.error("Weekly assessment output parser raised", exc_info=True)
                parsed = None
                parse_raised = True
        await self._complete(
            sess["id"], output, parse_failed=parse_raised or bool(parsed and parsed.parse_failed)
        )

        await record_last_run(
            db,
            "14_weekly_self_assessment",
            provider="cc",
            model_id=output.model_used or str(CCModel.SONNET),
            response_text=output.text,
            input_tokens=output.input_tokens,
            output_tokens=output.output_tokens,
        )

        if parse_raised or parsed is not None:
            if parse_raised or parsed.parse_failed:
                logger.error("Weekly assessment output could not be parsed")
                return ReflectionResult(
                    success=False,
                    reason="Weekly assessment output unparseable",
                )
            await self._output_router.route_assessment(parsed, db)

        logger.info("Weekly self-assessment completed")
        return ReflectionResult(success=True, reason="Weekly assessment completed")

    async def run_quality_calibration(self, db) -> ReflectionResult:
        """Run weekly quality calibration via CC background session (registered
        as in-flight work for the whole call; genesis.util.inflight)."""
        with inflight("reflection", "quality_calibration"):
            async with self._rows_end_on_raise():
                return await self._run_quality_calibration(db)

    async def _run_quality_calibration(self, db) -> ReflectionResult:
        throttle_result = await self._check_throttle(priority=3, work_type="quality_calibration")
        if throttle_result is not None:
            return throttle_result

        gate_result = self._check_dispatch_gate(Depth.DEEP)
        if gate_result is not None:
            return gate_result

        if not self._context_gatherer:
            return ReflectionResult(success=False, reason="No context gatherer available")

        data = await self._context_gatherer.gather_for_calibration(db)

        try:
            sess = await self._session_manager.create_background(
                session_type=SessionType.BACKGROUND_REFLECTION,
                model=CCModel.SONNET,
                effort=EffortLevel.HIGH,
                source_tag="quality_calibration",
                skill_tags=["strategic-reflection"],
            )
            _track_row(sess["id"])
            _set_obs_session(sess["id"])
        except Exception:
            logger.exception("Failed to create calibration session")
            return ReflectionResult(success=False, reason="Session creation failed")

        prompt = (
            "Perform a quality calibration check.\n\n"
            f"## Calibration Data\n\n```json\n{json.dumps(data, indent=2)}\n```\n\n"
            "Evaluate quality drift and identify quarantine candidates."
        )

        # Read-only reflection lockdown (shared with _reflect_inner + assessment):
        # genesis health+memory read tools only, strict scoping, no user-scoped leak.
        _lockdown = _reflection_lockdown_kwargs("reflection")
        invocation = CCInvocation(
            prompt=prompt,
            expect_output=True,  # silent-cap detection (quality calibration output)
            model=CCModel.SONNET,
            effort=EffortLevel.HIGH,
            system_prompt=load_prompt_file("QUALITY_CALIBRATION.md", self._prompt_dir),
            skip_permissions=True,
            disallowed_tools=_lockdown["disallowed_tools"],
            mcp_config=_lockdown["mcp_config"],
            strict_mcp_config=_lockdown["strict_mcp_config"],
            working_dir=background_session_dir(),
            report_status=True,
        )
        output = await self._invoker.run(invocation)

        if output.is_error:
            await self._session_manager.fail(sess["id"], reason=output.error_message)
            return ReflectionResult(success=False, reason=output.error_message)

        parsed = None
        parse_raised = False
        if self._output_router:
            from genesis.reflection.output_router import parse_quality_calibration_output

            try:
                parsed = parse_quality_calibration_output(output.text)
            except Exception:
                # Parsed before the row is ended, so a raise must not strand it.
                logger.error("Quality calibration output parser raised", exc_info=True)
                parsed = None
                parse_raised = True
        await self._complete(
            sess["id"], output, parse_failed=parse_raised or bool(parsed and parsed.parse_failed)
        )

        await record_last_run(
            db,
            "16_quality_calibration",
            provider="cc",
            model_id=output.model_used or str(CCModel.SONNET),
            response_text=output.text,
            input_tokens=output.input_tokens,
            output_tokens=output.output_tokens,
        )

        if parse_raised or parsed is not None:
            if parse_raised or parsed.parse_failed:
                logger.error("Quality calibration output could not be parsed")
                return ReflectionResult(
                    success=False,
                    reason="Quality calibration output unparseable",
                )
            await self._output_router.route_calibration(parsed, db)

        logger.info("Quality calibration completed")
        return ReflectionResult(success=True, reason="Quality calibration completed")

    @contextlib.asynccontextmanager
    async def _rows_end_on_raise(self):
        """End, as failed, any session row this run opened that a raise left open.

        The run's own paths end their row (``fail`` on an error output,
        ``_complete`` on success). Some failures raise instead: a spent usage
        quota or a timeout from the Claude call, or an error while routing or
        storing its output. Before this, such a row stayed ``active`` until the
        idle sweep expired it hours later, and the report read "expired_idle"
        rather than what stopped it. A row already ended is left as it is, so
        nothing is ended twice. Cancellation is not caught here; the idle sweep
        still covers a run cancelled mid-flight.

        However the run ends, cancellation included, the CC failure counts its
        sessions still owe are flushed here (#5141).
        """
        from genesis.cc.invoker import flush_session_failure_counts

        rows: list[str] = []
        token = _OPEN_ROWS.set(rows)
        try:
            yield
        except Exception as exc:
            text = getattr(exc, "raw_text", None) or str(exc)
            reason = f"{type(exc).__name__}: {text}" if text else type(exc).__name__
            for session_id in rows:
                try:
                    row = await cc_sessions_crud.get_by_id(self._db, session_id)
                    if row is not None and row.get("status") == "active":
                        await self._session_manager.fail(session_id, reason=reason)
                except Exception:
                    logger.warning(
                        "Could not record failure for session %s",
                        session_id[:8],
                        exc_info=True,
                    )
            raise
        finally:
            _OPEN_ROWS.reset(token)
            for session_id in rows:
                # Observability only: it must not mask the run's own outcome.
                with contextlib.suppress(Exception):
                    await flush_session_failure_counts(session_id)

    async def _complete(self, session_id: str, output, *, parse_failed: bool = False) -> None:
        """End a reflection's session row with its outcome.

        Output the router cannot read is a failed run, whatever the session
        reported; otherwise the session's own report decides (cc/final_status.py).
        """
        from genesis.cc import final_status

        if parse_failed:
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

    # ── Prompt delegation ─────────────────────────────────────────────

    def _system_prompt_for_depth(self, depth: Depth) -> str:
        depth_prompt = system_prompt_for_depth(depth, self._prompt_dir)
        # Deep/Strategic API path gets only the instruction file — no identity.
        # Prepend SOUL.md + USER.md + STEERING.md so the model knows who it is.
        if depth in (Depth.DEEP, Depth.STRATEGIC):
            identity = self._load_identity_block()
            if identity:
                return f"{identity}\n\n---\n\n{depth_prompt}"
        # Light: condensed identity — 32B model doesn't need full philosophy.
        elif depth == Depth.LIGHT:
            return (
                "You are Genesis, an autonomous AI cognitive agent "
                "analyzing system health for your user.\n\n---\n\n" + depth_prompt
            )
        return depth_prompt

    def _load_identity_block(self) -> str:
        """Load SOUL.md + USER.md + STEERING.md from identity directory, then the
        rules learned from the owner's corrections (empty unless the lever is live)."""
        parts: list[str] = []
        for fname in ("SOUL.md", "USER.md", "STEERING.md"):
            content = (read_identity(fname, self._prompt_dir) or "").strip()
            if content:
                parts.append(content)
        learned = learned_text("global").strip()
        if learned:
            parts.append(learned)
        return "\n\n".join(parts)

    def _load_prompt_file(self, filename: str) -> str:
        return load_prompt_file(filename, self._prompt_dir)
