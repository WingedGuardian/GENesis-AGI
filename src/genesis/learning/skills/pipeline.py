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
