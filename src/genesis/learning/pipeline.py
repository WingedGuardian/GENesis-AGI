"""Triage pipeline factory — assembles Phase 6 learning components into a callable."""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

from genesis.learning.classification.attribution import route_learning_signals
from genesis.learning.classification.delta import DeltaAssessor
from genesis.learning.classification.outcome import OutcomeClassifier
from genesis.learning.events import LEARNING_EVENTS
from genesis.learning.harvesting.debrief import parse_debrief
from genesis.learning.observation_writer import ObservationWriter
from genesis.learning.procedural.extractor import extract_procedure
from genesis.learning.response_context import fenced
from genesis.learning.triage.classifier import TriageClassifier
from genesis.learning.triage.prefilter import should_skip
from genesis.learning.triage.summarizer import build_summary
from genesis.learning.types import OutcomeClass, TriageDepth
from genesis.observability.types import Severity, Subsystem

logger = logging.getLogger(__name__)


# Channels driven by Genesis's autonomous subsystems rather than direct user
# input. Used to gate behaviors that should fire only on autonomous activity
# (e.g., aggressive SUCCESS-path procedure extraction) and to gate behaviors
# that should fire only on foreground activity (e.g., the BIS correction log).
_AUTONOMOUS_CHANNELS = {"inbox", "mail", "reflection", "surplus"}

# WS-3: channel -> origin. An ALLOW-map of positively-owner channels (ChannelType
# StrEnum values; all four are owner-gated surfaces), defaulting fail-closed to
# external_untrusted -- deliberately the OPPOSITE polarity of _AUTONOMOUS_CHANNELS
# above, which is a deny-list that fails OPEN for any new/unlisted channel.
# `voice` is absent on purpose: ambient multi-speaker STT means user_text can be
# a non-owner human in the room. (It first classified the STEERING.local.md
# write, which this pipeline no longer makes.)
# WARNING to the next editor: _PROCEDURE_EXTRACTION_CHANNELS below derives its
# owner half from here. Adding a `"x": "owner"` entry grants `x` procedure-
# extraction eligibility, so the test pins that set literally; expect it to fail.
_CHANNEL_ORIGIN = {
    "terminal": "owner",
    "telegram": "owner",
    "whatsapp": "owner",
    "web": "owner",
    # Enumerated but deliberately NOT "owner": an agent-connector conversation
    # is external.
    "agent": "external_untrusted",
}

# Channels whose text may feed PROCEDURE EXTRACTION. The extractor's output
# becomes a stored procedure that later sessions recall and follow, so its input
# is restricted to the owner-map channels plus Genesis's own cognition:
#   - the owner half is DERIVED from _CHANNEL_ORIGIN (never retyped) so the two
#     cannot drift apart;
#   - reflection/surplus are Genesis's own cognition: the "user_text" there is
#     Genesis's own output, not anyone's input.
# Everything else is excluded, including `inbox` and `mail` (whose user_text is
# externally writable -- raw email subjects, raw inbox item content) and `voice`
# (excluded for the reason _CHANNEL_ORIGIN states above). ALLOW-list, not a
# deny-list, for that same stated reason: a deny-list fails OPEN for every
# channel nobody remembered to add.
#
# Scope, stated honestly rather than overclaimed: `_CHANNEL_ORIGIN`'s owner map
# is BROADER than `cc.types.is_owner_attended_channel`, which counts only
# terminal + telegram as owner-authenticated and names web/OpenClaw, WhatsApp
# and voice as gateway channels. So this set still admits `web` (live -- every
# OpenClaw HTTP completion arrives on it) and `whatsapp` (no caller constructs
# it today). Both reached the extractor before this gate existed, so neither is
# a regression, but neither is owner-AUTHENTICATED either. Narrowing to
# is_owner_attended_channel is a deliberate open question, not an oversight.
_SELF_COGNITION_CHANNELS = frozenset({"reflection", "surplus"})
_OWNER_CHANNELS = frozenset(
    channel for channel, origin in _CHANNEL_ORIGIN.items() if origin == "owner"
)
_PROCEDURE_EXTRACTION_CHANNELS = _OWNER_CHANNELS | _SELF_COGNITION_CHANNELS


def build_triage_pipeline(
    *,
    db: Any,
    triage_classifier: TriageClassifier,
    outcome_classifier: OutcomeClassifier,
    delta_assessor: DeltaAssessor,
    observation_writer: ObservationWriter,
    event_bus: Any | None = None,
    router: Any | None = None,
    runtime: Any | None = None,
) -> Callable[..., Coroutine[Any, Any, None]]:
    """Build the post-response triage pipeline callable.

    Returns an async function matching ConversationLoop's triage_pipeline
    signature: ``async (output, user_text, channel) -> None``.
    """

    async def pipeline(output: Any, user_text: str, channel: str) -> None:
        try:
            await _run_pipeline(output, user_text, channel)
            # Record successful execution so the neural monitor shows runs
            if runtime is not None:
                runtime.record_job_success("retrospective_triage")
            _record_call_site(triage_depth=None)
        except Exception as exc:
            if runtime is not None:
                # _fire_triage (inbox/monitor + cc/conversation) wraps this in a
                # tracked_task but SWALLOWS the re-raise with a bare except+log,
                # so no task.failed is ever emitted for this path. Let the funnel
                # emit job.failed — it is the only bus signal this failure gets.
                runtime.record_job_failure("retrospective_triage", "pipeline exception", exc=exc)
            raise

    async def _run_pipeline(output: Any, user_text: str, channel: str) -> None:
        # WS-3: origin for the observations this pipeline writes ABOUT the session.
        # retrospective/cc_debrief content characterizes the analyzed conversation,
        # so it must inherit THAT conversation's channel trust — owner-attended
        # (terminal/Telegram) → first_party; every gateway/inbox channel →
        # external_untrusted (fail-closed). Without this an inbox/mail session's
        # debrief "learnings" would stamp first_party and launder external content
        # into L1/reflection. Stamped explicitly here (not source-derived: the
        # source strings are channel-agnostic).
        from genesis.cc.types import observation_origin_for_channel

        obs_origin = observation_origin_for_channel(channel)

        # 1. Summarise
        summary = build_summary(
            output,
            session_id=output.session_id,
            user_text=user_text,
            channel=channel,
        )

        # 2. Pre-filter
        if should_skip(summary):
            return

        # 3. Triage classification
        triage = await triage_classifier.classify(summary)

        if triage.depth == TriageDepth.SKIP:
            return

        # 4. Emit triage event
        if event_bus is not None:
            await event_bus.emit(
                subsystem=Subsystem.LEARNING,
                severity=Severity.INFO,
                event_type=LEARNING_EVENTS["TRIAGE_CLASSIFIED"],
                message=f"Triage depth={triage.depth.value}: {triage.rationale}",
                depth=triage.depth.value,
            )

        # 5. Deep analysis (depth >= WORTH_THINKING)
        outcome = None
        delta = None
        if triage.depth >= TriageDepth.WORTH_THINKING:
            outcome = await outcome_classifier.classify(summary)
            if outcome == OutcomeClass.CLASSIFICATION_FAILED:
                # CLASSIFICATION_FAILED is an error sentinel, not a real
                # outcome. The execution_traces.outcome_class CHECK constraint
                # does not allow this value — by setting outcome to None here,
                # all downstream guards short-circuit and nothing tries to
                # serialize the sentinel to the DB.
                logger.warning(
                    "Outcome classification failed for session %s; "
                    "skipping downstream learning (delta, attribution, extraction).",
                    summary.session_id or "unknown",
                )
                outcome = None
            else:
                delta = await delta_assessor.assess(summary)

            # Proto-ledger prediction logging REMOVED (WS-2 P2b, Sunset S1). It
            # wrote unfalsifiable domain='triage' rows (a restatement of the
            # classifier's own verdict, no deadline, hard-coded confidence) that
            # nothing ever graded. The real ledger (ledger_predictions + the P2
            # grader) supersedes it.

        # 6. Observation + attribution routing (depth >= FULL_ANALYSIS)
        if triage.depth >= TriageDepth.FULL_ANALYSIS and outcome and delta:
            await observation_writer.write(
                db,
                source="retrospective",
                type=f"triage_depth_{triage.depth.value}",
                content=f"Outcome: {outcome.value}\n{triage.rationale}",
                priority="medium",
                category="learning",
                origin_class=obs_origin,
            )
            await route_learning_signals(
                db, delta, outcome, observation_writer, origin_class=obs_origin
            )

            # 6.1. Drive adaptation (error-isolated — must not crash pipeline)
            try:
                await _adapt_drives(db, outcome, delta)
            except Exception:
                logger.error("Drive adaptation failed (non-fatal)", exc_info=True)

            # 6.2. Autonomy calibration — REMOVED (WS-2 P2b, the A1 harm-removal).
            # direct_session earn-back evidence no longer eats the LLM
            # classifier's SUCCESS/APPROACH_FAILURE/CAPABILITY_GAP self-verdict
            # (Genesis grading its own state — the dominant WS-0 failure class).
            # The P2 grader now feeds direct_session record_success/correction
            # from *mechanically graded* task_execution rows (ledger/grader.py:
            # failure-only — lane 'completed'→success, 'phase:failed'→correction,
            # nothing on slowness/cancel — behind the shadow-first ws2_ledger
            # settings gate).

        # 6.5. Procedure extraction — DEPRECATED (30-day grace period)
        #
        # The new path runs in extraction_job.py via two streams:
        #   Stream 1: programmatic struggle detection (action spine + heuristics)
        #   Stream 2: SLM extraction prompt flagging (procedure_candidate type)
        # Both route through the Judge LLM on call site 38.
        #
        # This legacy path (500-char summary extractor) remains as a fallback
        # during the transition. Remove after 2026-07-09.
        is_autonomous = summary.channel in _AUTONOMOUS_CHANNELS
        if (
            router is not None
            # Fail-closed allow-list, checked BEFORE the outcome clauses: the
            # failure-class clauses below are channel-agnostic, so without this
            # an externally-writable user_text (inbox/mail) or a non-owner
            # speaker (voice) reached the extractor on any failure outcome.
            and summary.channel in _PROCEDURE_EXTRACTION_CHANNELS
            and (
                outcome in (OutcomeClass.APPROACH_FAILURE, OutcomeClass.WORKAROUND_SUCCESS)
                or (outcome == OutcomeClass.SUCCESS and is_autonomous)
            )
        ):
            try:
                logger.debug("Running deprecated procedure extraction (legacy 500-char path)")
                # Both fields are untrusted, and this prompt's output becomes a
                # STORED PROCEDURE that later sessions recall and follow — so an
                # injection here PERSISTS, where the same trick against a grader
                # skews one verdict. That makes it the highest-consequence
                # instance of the class the grader prompts already closed, and it
                # gets the SAME helper rather than a second mechanism: a
                # per-payload delimiter proven absent from the payload it fences.
                # Before this it was a bare f-string, so a response carrying
                # `RESPONSE>>>` ended the region early and its own `## Outcome`
                # heading landed where `_PROMPT_TEMPLATE`'s real one goes.
                #
                # The `[:500]` slice is PRE-EXISTING and deliberately left alone
                # here: it is a silent truncation with no marker (the defect this
                # PR fixed for the graders), but changing it would alter what this
                # legacy path feeds the extractor, which is a separate decision.
                # Fenced at the sliced value, so the delimiter is proven absent
                # from the text actually emitted rather than from its longer source.
                summary_text = "\n".join(
                    [
                        *fenced("Request", summary.user_text),
                        *fenced("Response", summary.response_text[:500]),
                    ]
                )
                await extract_procedure(
                    db,
                    summary_text=summary_text,
                    outcome=outcome.value,
                    router=router,
                    session_tools_count=len(summary.tool_calls),
                )
            except Exception:
                logger.error("Procedure extraction failed (non-fatal)", exc_info=True)

        # 6.6. Owner corrections. Learned rules are captured by the conversation
        # loop (cc/conversation.py); the pipeline never writes STEERING.local.md,
        # which only the owner edits (spec S6). BIS keeps the raw correction of a
        # foreground approach failure.
        if outcome == OutcomeClass.APPROACH_FAILURE and summary.channel not in _AUTONOMOUS_CHANNELS:
            # 6.7. BIS: capture raw correction for future theme clustering
            # GROUNDWORK(bis): Additive.
            try:
                await _record_behavioral_correction(
                    db,
                    summary,
                    observation_writer,
                )
            except Exception:
                logger.error("BIS correction capture failed (non-fatal)", exc_info=True)

        # 7. Parse debrief learnings from output
        learnings = parse_debrief(output.text)
        for learning in learnings:
            await observation_writer.write(
                db,
                source="cc_debrief",
                type="learning",
                content=learning,
                priority="low",
                category="learning",
                origin_class=obs_origin,
            )

    async def _record_behavioral_correction(
        db_conn: Any,
        summary: Any,
        obs_writer: ObservationWriter,
    ) -> None:
        """Capture a raw behavioral correction for BIS theme clustering.

        GROUNDWORK(bis): Purely additive — stores the raw user text and
        context in behavioral_corrections table for future vector-based
        theme clustering and treatment escalation.
        """
        from genesis.db.crud.behavioral import create_correction

        user_text = summary.user_text or ""
        if not user_text.strip():
            return

        context = (summary.response_text or "")[:500]
        await create_correction(
            db_conn,
            raw_user_text=user_text[:500],
            context=context,
            severity=0.5,  # Default; V4 will LLM-assess severity
        )
        logger.info("BIS: captured behavioral correction (%d chars)", len(user_text))

    def _record_call_site(*, triage_depth: str | None) -> None:
        """Best-effort record to call_site_last_run (async fire-and-forget)."""
        from genesis.util.tasks import tracked_task

        async def _record() -> None:
            from genesis.observability.call_site_recorder import record_last_run

            # 29_retrospective_triage — observability record for the triage classifier call.
            # Same call site as classifier.py:47 (the LIVE triage). NOT 2_triage (removed),
            # NOT 30_triage_calibration (rules update), NOT outreach_email_triage (outreach).
            await record_last_run(
                db,
                call_site_id="29_retrospective_triage",
                provider="pipeline",
                model_id="triage_classifier",
                response_text=f"depth={triage_depth}" if triage_depth else "executed",
            )

        tracked_task(_record(), name="triage-record-call-site")

    async def _adapt_drives(db_conn: Any, outcome: Any, delta: Any) -> None:
        """Adapt drive weights based on learning outcome and attribution.

        EMA-style updates with small α (0.005) so weights move slowly —
        dozens of interactions needed to shift meaningfully.
        Drive-outcome mapping:
          cooperation: user_model_gap, scope_underspecified → down; SUCCESS → up
          competence: genesis_capability → down; approach recovered → up
          curiosity: approach_failure (bad exploration) → down; novel finding → up
          preservation: external_blocker (system unreliable) → down
        """
        from genesis.db.crud import drive_weights

        _ALPHA = 0.005  # Small learning rate — slow adaptation

        attributions = set()
        if delta and hasattr(delta, "attributions"):
            attributions = {
                a.value if hasattr(a, "value") else str(a) for a in (delta.attributions or [])
            }

        outcome_val = outcome.value if hasattr(outcome, "value") else str(outcome)

        nudges: dict[str, float] = {}

        # Cooperation: up on success, down on user-model gaps
        if outcome_val == "success":
            nudges["cooperation"] = nudges.get("cooperation", 0) + _ALPHA
        if "user_model_gap" in attributions or "scope_underspecified" in attributions:
            nudges["cooperation"] = nudges.get("cooperation", 0) - _ALPHA

        # Competence: down on capability gap, up on workaround success
        if "genesis_capability" in attributions:
            nudges["competence"] = nudges.get("competence", 0) - _ALPHA
        if outcome_val == "workaround_success":
            nudges["competence"] = nudges.get("competence", 0) + _ALPHA

        # Curiosity: down on approach failure, up on success with novel attribution
        if outcome_val == "approach_failure":
            nudges["curiosity"] = nudges.get("curiosity", 0) - _ALPHA
        if outcome_val == "success" and "genesis_interpretation" not in attributions:
            nudges["curiosity"] = nudges.get("curiosity", 0) + _ALPHA * 0.5

        # Preservation: down on external blockers
        if "external_limitation" in attributions:
            nudges["preservation"] = nudges.get("preservation", 0) - _ALPHA

        for drive_name, delta_val in nudges.items():
            if abs(delta_val) > 1e-9:
                await drive_weights.adapt_weight(db_conn, drive_name, delta_val)

    return pipeline


class SkillEvolutionPipeline:
    """Orchestrates the full skill evolution lifecycle.

    Flow: analyze_all() → filter needs_review → propose() → apply().
    """

    def __init__(
        self,
        *,
        db: aiosqlite.Connection,
        router: Router,
        outreach_fn: object | None = None,
    ) -> None:
        self._db = db
        self._router = router
        self._outreach_fn = outreach_fn
        self._analyzer = SkillEffectivenessAnalyzer()
        self._refiner = SkillRefiner()
        self._applicator = SkillApplicator()

    async def run(self) -> dict:
        """Run the full pipeline: analyze → refine → apply.

        Returns summary dict with counts of analyzed, proposed, applied, staged.
        """
        reports = await self._analyzer.analyze_all(self._db)
        needs_review = [r for r in reports if self._analyzer.needs_review(r)]

        proposed = 0
        applied = 0
        staged = 0
        suppressed = 0
        revised = 0

        for report in needs_review:
            content = load_skill(report.skill_name)
            if content is None:
                logger.warning("Skill %s has no SKILL.md, skipping", report.skill_name)
                continue

            # Dampening: skip (and save the refiner LLM call) if an unresolved
            # proposal for this skill is already awaiting human review.
            if await self._has_pending_proposal(report.skill_name):
                logger.info(
                    "Skipping %s — an unresolved skill proposal is already pending review",
                    report.skill_name,
                )
                suppressed += 1
                continue

            # --- revision cycle: one re‑proposal if the prior run ---
            # needed revision.  We allow a single pass: propose → apply,
            # and if apply returns ``revision_needed``, re‑propose once more
            # before exiting the loop for this skill.
            in_revision = False

            while True:
                proposal = await self._refiner.propose(
                    report, content, router=self._router,
                )
                if proposal is None:
                    if not in_revision:
                        break  # no proposal, skip this skill entirely
                    else:
                        break  # re-proposal also failed → give up

                proposed += 1

                result = await self._applicator.apply(
                    proposal, self._db, router=self._router,
                    current_content=content,
                )

                if result["action"] == "applied":
                    applied += 1
                    break
                elif result["action"] == "revision_needed":
                    # Critic flagged — trigger one revision cycle.
                    revised += 1
                    in_revision = True
                    # Loop continues; the next iteration will re-propose and
                    # re-apply.  After this second attempt the loop exits
                    # regardless of outcome (staged / applied) via the break
                    # below.
                elif result["action"] == "staged":
                    staged += 1
                    # Notify via outreach for MODERATE+ proposals
                    if proposal.change_size != ChangeSize.MINOR:
                        await self._notify_proposal(proposal, result)
                    break

        summary = {
            "analyzed": len(reports),
            "needs_review": len(needs_review),
            "proposed": proposed,
            "applied": applied,
            "staged": staged,
            "suppressed": suppressed,
            "revised": revised,
        }
        logger.info("Skill evolution pipeline: %s", summary)
        return summary

    async def propose_for_skill(
        self,
        skill_name: str,
        failure_context: str = "",
    ) -> dict | None:
        """Targeted proposal for a specific skill after a failure.

        Called by the failure detector when a procedure linked to a skill
        accumulates enough failures to warrant a review.
        """
        report = await self._analyzer.analyze(self._db, skill_name)
        content = load_skill(skill_name)
        if content is None:
            return None

        # Dampening: skip if an unresolved proposal for this skill already awaits review.
        if await self._has_pending_proposal(skill_name):
            logger.info(
                "Skipping proposal for %s — one is already pending review", skill_name
            )
            return {"action": "suppressed", "skill_name": skill_name, "reason": "pending_proposal"}

        proposal = await self._refiner.propose(
            report, content, router=self._router,
        )
        if proposal is None:
            return None

        result = await self._applicator.apply(
            proposal, self._db, router=self._router,
            current_content=content,
        )

        if result["action"] == "staged" and proposal.change_size != ChangeSize.MINOR:
            await self._notify_proposal(proposal, result)
        elif result["action"] == "revision_needed":
            # One revision cycle: critic flagged, re-propose once more
            # with the improved prompt (references/ + section preservation).
            proposal2 = await self._refiner.propose(
                report, content, router=self._router,
            )
            if proposal2 is not None:
                result2 = await self._applicator.apply(
                    proposal2, self._db, router=self._router,
                    current_content=content,
                )
                if result2["action"] == "staged" and proposal2.change_size != ChangeSize.MINOR:
                    await self._notify_proposal(proposal2, result2)
            return result2 if result2 is not None else result

        return result

    async def _has_pending_proposal(self, skill_name: str) -> bool:
        """True if an UNRESOLVED skill proposal already awaits review for this skill.

        Propose-only dampening: don't re-propose (or spend the refiner LLM call)
        while a prior proposal for the same skill is still pending review. The
        window matches the ``skill_proposal`` 60d TTL so a pending proposal
        suppresses for its full review life. Indexed on ``observations.category``
        (stamped = ``skill_name``). Fails open (proceeds) on a query error — a
        staged proposal is low-harm under propose-only.
        """
        from genesis.db.crud import observations

        try:
            return await observations.exists_recent_by_type(
                self._db,
                source="skill_evolution",
                type="skill_proposal",
                window_minutes=60 * 24 * 60,  # 60 days — matches the proposal TTL
                # EXACT match — skill names can contain SQL LIKE metacharacters
                # (e.g. `user_evaluate`), so a LIKE would over-suppress siblings.
                category=skill_name,
            )
        except Exception:
            logger.warning(
                "dampening check failed for %s; proceeding with proposal",
                skill_name,
                exc_info=True,
            )
            return False
