"""Skill refinement — LLM-driven skill improvement proposals."""

from __future__ import annotations

import json
import logging
import os
import re
from typing import TYPE_CHECKING

from genesis.learning.skills.types import ChangeSize, SkillProposal, SkillReport
from genesis.learning.skills.wiring import load_skill, get_skill_path

if TYPE_CHECKING:
    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

# 33_skill_refiner — proposes improvements to learned skills.
# Shared with: (a) learning/skills/applicator.py:167 (second caller), and
# (b) bookmark_enrichment via the alias mapping in router.py:405.
_CALL_SITE = "33_skill_refiner"


def _load_references_content(skill_name: str) -> str:
    """Load the full contents of a skill's ``references/`` directory.

    Returns concatenated text of all .md files found under
    ``<skill_dir>/references/``, or ``""`` if the directory does not exist.
    """
    skill_path = get_skill_path(skill_name)
    if skill_path is None:
        return ""
    ref_dir = skill_path.parent / "references"
    if not ref_dir.is_dir():
        return ""
    parts: list[str] = []
    for f in sorted(ref_dir.glob("*.md")):
        try:
            rel = f.relative_to(ref_dir)
            parts.append(f"== {ref_dir.name}/{rel} ==\n")
            parts.append(f.read_text(encoding="utf-8"))
            parts.append("\n")
        except Exception:
            continue
    return "\n".join(parts)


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
                "into a shorter SKILL.md with references/ for detailed content."
            )

        # Encourage examples if missing
        if "## Example" not in current_content and "## Examples: Not Required" not in current_content:
            notes.append(
                "NOTE: This skill lacks an Examples section. Include at least one "
                "realistic input→output example in your proposed content to anchor "
                "expected behavior and prevent output drift."
            )

        # Load references/ content to ground the proposal in the skill's full substance
        references = _load_references_content(report.skill_name)
        if references:
            notes.append(
                "## References (full skill substance — DO NOT omit)\n"
                f"{references}\n"
                "The above references directory contains the core reference material "
                "that gives this skill its capability. Any proposal must preserve and "
                "build upon all concepts described herein; do not drop or redesign "
                "reference-backed rules without explicit owner justification."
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
            f"Analyze this skill and propose targeted improvements.\n\n"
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
            f"\n\nIMPORTANT: Your proposed_content MUST preserve every existing section "
            f"and capability from the current SKILL.md and references (name, description, "
            f"purpose, When to Use, Quick Mode, Modes, Stealth Mode, Workflow, Output "
            f"Format, Examples, Register, References). Only add, extend, or modernize — "
            f"never remove or re-scope sections unless the owner explicitly requests removal. "
            f"Treat the references content as sacred — do not drop any referenced rules, "
            "patterns, or guidance."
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
