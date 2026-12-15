"""Skill refinement — LLM-driven skill improvement proposals."""

from __future__ import annotations

import json
import logging
import re
from typing import TYPE_CHECKING

from genesis.learning.skills.types import ChangeSize, SkillProposal, SkillReport

if TYPE_CHECKING:
    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# 33_skill_refiner — proposes improvements to learned skills.
# Shared with: (a) learning/skills/applicator.py:167 (second caller), and
# (b) bookmark_enrichment via the alias mapping in router.py:405.
_CALL_SITE = "33_skill_refiner"

#: Standing rules for every proposal (owner ruling 2026-12-13, #5356): the
#: evolver evolves a skill; it does not maul it. It rewords or adds, and removes
#: only what is certainly obsolete or what added content replaces.
_EVOLVE_RULES = (
    "## Rules: evolve the skill, do not maul it\n"
    "- Keep every existing rule, guard, boundary, example, reference, path and "
    "section. You may reword for clarity or add content.\n"
    "- Remove something only when it is certainly obsolete, or when you add "
    "content that covers the same ground. Name each removal and what replaces "
    "it in the rationale.\n"
    "- Never invent facts: no made-up numbers, dates, URLs, versions, tools or "
    "libraries anywhere in the proposal.\n"
    "- Keep the file's characters: do not swap plain hyphens, quotes or dashes "
    "for typographic ones, and keep every file path and name exactly as written.\n"
    "- Base the change on why the skill failed. If the report gives no failure "
    "pattern, prefer a minor, additive change."
)


class SkillRefiner:
    """Proposes skill improvements via LLM analysis."""

    async def propose(
        self,
        report: SkillReport,
        current_content: str,
        *,
        router: Router | None = None,
    ) -> SkillProposal | None:
        """Generate a skill improvement proposal.

        Uses LLM (call site 33) to analyze the skill report and current
        content, then propose changes. Returns None if the LLM call fails
        or no improvements are warranted.
        """
        if router is None:
            logger.warning("No router available for skill refinement")
            return None

        prompt = self._build_prompt(report, current_content)

        try:
            result = await router.route_call(
                call_site_id=_CALL_SITE,
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception:
            logger.exception("Skill refiner LLM call failed")
            return None

        # An exhausted chain returns success=False with content=None; treat it
        # like any other failed call rather than parsing a missing body.
        if not result.success or not result.content:
            logger.warning(
                "Skill refiner got no usable response for %s: %s",
                report.skill_name, result.error or "empty content",
            )
            return None

        return self._parse_response(
            report.skill_name,
            result.content,
            provenance_trace=self._build_provenance(report),
        )

    @staticmethod
    def _build_provenance(report: SkillReport) -> str:
        """Summarize the SkillReport signals that triggered this refinement.

        Recorded with the mutation so the cognitive-mod ledger captures *why*
        the skill changed, not just the diff.
        """
        parts = [
            f"usage={report.usage_count}",
            f"success_rate={report.success_rate:.0%}",
            f"trend={report.trend.value}",
        ]
        if report.baseline_success_rate is not None:
            parts.append(f"baseline={report.baseline_success_rate:.0%}")
        if report.failure_patterns:
            parts.append(f"failure_patterns={', '.join(report.failure_patterns)}")
        if report.sessions_since_last_refined:
            parts.append(f"sessions_since_refined={report.sessions_since_last_refined}")
        return "; ".join(parts)

    def _build_prompt(self, report: SkillReport, current_content: str) -> str:
        lines = len(current_content.splitlines())
        notes: list[str] = []

        if lines > 500:  # noqa: PLR2004
            notes.append(
                "IMPORTANT: This skill is over 500 lines. Consider restructuring "
                "into a shorter SKILL.md with references/ for detailed content. "
                "Restructuring MOVES content; it never drops it."
            )

        # An example helps only when it is grounded; an invented one teaches
        # invented facts (owner ruling 2026-12-13, #5356).
        if "## Example" not in current_content and "## Examples: Not Required" not in current_content:
            notes.append(
                "NOTE: This skill lacks an Examples section. Add one only if you can "
                "build it entirely from what the skill itself says, and only if a "
                "missing example plausibly explains the failures. Never invent "
                "numbers, dates, URLs, versions, tools or libraries in an example."
            )

        notes_block = "\n\n".join(notes)
        if notes_block:
            notes_block = f"\n\n{notes_block}"

        baseline_str = (
            f"\n- Baseline: {report.baseline_success_rate:.1%}"
            if report.baseline_success_rate is not None
            else ""
        )

        return (
            f"Analyze this skill and propose improvements.\n\n"
            f"{_EVOLVE_RULES}\n\n"
            f"## Skill Report\n"
            f"- Name: {report.skill_name}\n"
            f"- Usage: {report.usage_count} sessions\n"
            f"- Success rate: {report.success_rate:.1%}"
            f"{baseline_str}\n"
            f"- Trend: {report.trend.value}\n"
            f"- Failure patterns: {', '.join(report.failure_patterns) or 'none'}\n"
            f"- Tools used: {', '.join(report.tools_used) or 'none'}\n"
            f"- Tools declared: {', '.join(report.tools_declared) or 'none'}\n"
            f"{notes_block}\n\n"
            f"## Current Content ({lines} lines)\n```\n{current_content}\n```\n\n"
            f"Respond with JSON:\n"
            f'{{"proposed_content": "...", "rationale": "...", '
            f'"change_size": "minor|moderate|major", '
            f'"confidence": 0.0-1.0, '
            f'"failure_patterns_addressed": ["..."]}}'
        )

    def _parse_response(
        self, skill_name: str, text: str | None, *, provenance_trace: str | None = None
    ) -> SkillProposal | None:
        try:
            match = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
            raw = match.group(1) if match else text
            data = json.loads(raw)
        except (json.JSONDecodeError, AttributeError, TypeError):
            logger.warning("Failed to parse skill refiner response")
            return None
        if not isinstance(data, dict):
            logger.warning("Skill refiner response was not a JSON object")
            return None

        # Every field below comes from an LLM reply; a wrong type must degrade
        # to a default or a skip, never raise and fail the whole pipeline run.
        change_size_str = data.get("change_size", "minor")
        try:
            change_size = ChangeSize(change_size_str)
        except (ValueError, TypeError):
            change_size = ChangeSize.MINOR

        proposed = data.get("proposed_content", "")
        if not isinstance(proposed, str) or not proposed:
            return None

        try:
            confidence = float(data.get("confidence", 0.7))
        except (TypeError, ValueError):
            confidence = 0.7

        rationale = data.get("rationale", "")
        patterns = data.get("failure_patterns_addressed", [])
        if not isinstance(patterns, list):
            patterns = []

        return SkillProposal(
            skill_name=skill_name,
            proposed_content=proposed,
            rationale=rationale if isinstance(rationale, str) else "",
            change_size=change_size,
            confidence=confidence,
            failure_patterns_addressed=[p for p in patterns if isinstance(p, str)],
            provenance_trace=provenance_trace,
        )
