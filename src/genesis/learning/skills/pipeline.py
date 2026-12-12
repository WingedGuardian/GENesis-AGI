"""Skill evolution pipeline — orchestrates analysis, refinement, and application.

Wires together SkillEffectivenessAnalyzer, SkillRefiner, and SkillApplicator
into a single callable pipeline. Runs on a weekly schedule as a backup trigger
and can be invoked on-demand (e.g., by the failure detector via propose_for_skill).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from genesis.learning.skills.applicator import SkillApplicator
from genesis.learning.skills.effectiveness import SkillEffectivenessAnalyzer
from genesis.learning.skills.refiner import SkillRefiner
from genesis.learning.skills.types import ChangeSize, SkillProposal
from genesis.learning.skills.wiring import load_skill
from genesis.util.text import clip_sentences

if TYPE_CHECKING:
    import aiosqlite

    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

#: Rationale budget in the staged-proposal alert, cut on a sentence boundary.
_ALERT_RATIONALE_CHARS = 800


def _critic_details(critic: dict) -> str:
    """``score 0.5; catastrophic forgetting, …`` — the parts the critic gave."""
    parts = []
    score = critic.get("score")
    if isinstance(score, (int, float)):
        parts.append(f"score {score:g}")
    pathologies = critic.get("pathologies") or []
    if pathologies:
        parts.append(", ".join(str(p).replace("_", " ") for p in pathologies))
    return "; ".join(parts)


def _proposal_alert(proposal: SkillProposal, result: dict) -> str:
    """The verbatim alert for a staged proposal.

    Skill, size and a flagged verdict lead, inside the ``context[:200]`` prefix
    governance dedups on; the observation id goes last so it does not make
    every alert unique to that dedup.
    """
    critic = result.get("critic")
    verdict = (critic or {}).get("verdict")
    details = _critic_details(critic) if critic else ""
    header = f"Skill '{proposal.skill_name}': {proposal.change_size.value} improvement proposal"
    if verdict == "flagged":
        header += " FLAGGED by the critic" + (f" ({details})" if details else "")
    lines = [
        header + ".",
        f"Rationale: {clip_sentences(proposal.rationale, _ALERT_RATIONALE_CHARS)}",
    ]
    if critic and verdict != "flagged":
        lines.append(f"Critic verdict: {verdict}" + (f" ({details})" if details else "") + ".")
    lines.append(
        f"Staged for review as observation {result.get('observation_id')}; "
        "nothing was applied."
    )
    return "\n".join(lines)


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

            result, proposal, was_revised, attempts = await self._propose_and_apply(
                report, content
            )
            proposed += attempts
            if was_revised:
                revised += 1
            if result is None or proposal is None:
                continue
            if result["action"] == "applied":
                applied += 1
            elif result["action"] == "staged":
                staged += 1
            # revision_needed (last result) / rejected_preservation: terminal
            # for this skill — already bounded inside _propose_and_apply.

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

        result, proposal, _was_revised, _attempts = await self._propose_and_apply(
            report, content
        )
        if proposal is None:
            return None
        return result

    async def _propose_and_apply(
        self, report, content: str
    ) -> tuple[dict | None, SkillProposal | None, bool, int]:
        """Propose → apply with ONE bounded revision cycle (#5356).

        At most two attempts: if the first apply returns
        ``revision_needed`` (Critic-flagged or preservation failure), the
        refiner is called again with the rejected proposal and the Critic /
        validation feedback. The second attempt is final — a second flag
        stages for the owner with its verdict, a preservation failure is
        rejected — so this never loops on a persistently flagged skill.

        Returns ``(result, proposal, revised, attempts)``; ``result`` and
        ``proposal`` are the last attempt's, or ``None`` if the refiner
        produced no proposal.
        """
        previous_proposal: SkillProposal | None = None
        critic_feedback: dict | None = None
        revised = False
        attempts = 0
        result: dict | None = None
        proposal: SkillProposal | None = None

        for attempt in range(2):  # noqa: PLR2004 — exactly one revision
            proposal = await self._refiner.propose(
                report,
                content,
                router=self._router,
                previous_proposal=previous_proposal,
                critic_feedback=critic_feedback,
            )
            if proposal is None:
                # Keep the prior attempt's result (revision_needed) if the
                # re-proposal itself failed; never read an unset variable.
                return result, previous_proposal, revised, attempts
            attempts += 1

            result = await self._applicator.apply(
                proposal,
                self._db,
                router=self._router,
                current_content=content,
                final_attempt=attempt == 1,
            )

            if result["action"] == "revision_needed":
                revised = True
                previous_proposal = proposal
                critic_feedback = {
                    "critic": result.get("critic"),
                    "validation_failures": result.get("validation_failures") or [],
                }
                continue

            if (
                result["action"] == "staged"
                and proposal.change_size != ChangeSize.MINOR
            ):
                await self._notify_proposal(proposal, result)
            return result, proposal, revised, attempts

        return result, previous_proposal, revised, attempts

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

    async def _notify_proposal(self, proposal: SkillProposal, result: dict) -> None:
        """Send outreach notification for a staged proposal (``result`` from apply)."""
        if self._outreach_fn is None:
            return

        try:
            from genesis.outreach.types import OutreachCategory, OutreachRequest

            request = OutreachRequest(
                category=OutreachCategory.ALERT,
                topic=f"Skill improvement: {proposal.skill_name}",
                context=_proposal_alert(proposal, result),
                salience_score=0.6,
                signal_type="skill_proposal",
                verbatim=True,  # composed proposal summary — never reword
            )
            await self._outreach_fn(request)
        except Exception:
            logger.warning(
                "Failed to send outreach for skill proposal %s",
                proposal.skill_name,
                exc_info=True,
            )
