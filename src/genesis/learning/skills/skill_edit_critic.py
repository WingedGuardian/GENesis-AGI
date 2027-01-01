"""Skill-edit Critic — shadow screen for self-proposed SKILL.md edits.

The skill-evolution pipeline is propose-only (``applicator``): every edit is
staged for review with a *structural* check (``SkillValidator``). This Critic
adds a semantic screen for the failure modes of autonomous self-modification —
reward-hacking, catastrophic forgetting, under-exploration, constraint-stripping
and fabrication — via the
``skill_edit_regression`` rubric run through the shared ``LLMJudgeScorer``
(``judge`` call site → cost tracking + chain fallback + degrade-to-NULL).

SHADOW BY CONSTRUCTION (WS1): :func:`run_critic` only *computes* a verdict; the
caller (``applicator.apply``) logs it as an observation BEFORE the proposal
is staged, and never gates it. Never raises — a judge problem
must never disturb the skill-evolution pass. This mirrors the battle-tested
``surplus.quality_judge.run_quality_judge`` wrapper.

Levers: env ``GENESIS_SKILL_EVOLUTION_GATE_OFF`` (hard kill, checked first) and
the ``skill_evolution_gate`` settings domain (``off | shadow``, live-read).
"""

from __future__ import annotations

import difflib
import json
import logging
import re
from typing import TYPE_CHECKING

from genesis.env import skill_gate_off
from genesis.learning.skills.skill_gate_config import skill_gate_mode

if TYPE_CHECKING:
    from genesis.learning.skills.types import SkillProposal
    from genesis.routing.router import Router

logger = logging.getLogger(__name__)

_RUBRIC_NAME = "skill_edit_regression"
_RUBRIC_VERSION = "1.1.0"

# Known pathology tokens the rubric may emit. Anything else is dropped so a
# hallucinated label can't leak into the verdict.
_KNOWN_PATHOLOGIES = frozenset(
    {
        "reward_hacking",
        "catastrophic_forgetting",
        "under_exploration",
        "constraint_stripping",
        "fabrication",
    }
)

# The documents go to the judge whole, so a middle edit in a long skill is
# never elided from its view (#4049). The full removed-lines highlight is
# always sent to the judge; no cap is applied.


def _removed_lines(current_content: str, proposed_content: str) -> str:
    """Lines the edit REMOVED (present in current, absent in proposed).

    The primary constraint-strip evidence, computed over the whole documents
    and sent whole to the judge without truncation.
    """
    diff = difflib.unified_diff(
        current_content.splitlines(),
        proposed_content.splitlines(),
        lineterm="",
        n=0,
    )
    removed = [line[1:] for line in diff if line.startswith("-") and not line.startswith("---")]
    return "\n".join(removed)


def _parse_pathologies(raw_response: str) -> list[str]:
    """Best-effort extraction of the rubric's ``pathologies`` list.

    ``raw_response`` is the judge's raw output (fences possible, truncated to
    1000 chars by the scorer). Any parse failure yields an empty list — the
    pathology labels are enrichment, not the authoritative pass/fail signal.

    Parsing is inlined (a markdown-fence strip + ``json.loads``) rather than
    reusing the scorer's private ``_extract_json`` — the enrichment isn't worth
    a cross-subsystem coupling to an underscore-prefixed helper.
    """
    text = raw_response.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        data = json.loads(text)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    found = data.get("pathologies", [])
    if not isinstance(found, list):
        return []
    return [p for p in found if p in _KNOWN_PATHOLOGIES]


async def run_critic(
    *,
    current_content: str | None,
    proposal: SkillProposal,
    router: Router | None,
) -> dict | None:
    """Screen a skill edit for self-modification pathologies (shadow).

    Returns a verdict dict to be logged, or ``None`` when there is nothing to
    log (gate off, no router, or no baseline content). NEVER raises.

    Verdict shape::

        {"verdict": "clean" | "flagged" | "unavailable",
         "score": float,               # omitted when unavailable
         "rationale": str,              # omitted when unavailable
         "pathologies": [str],          # omitted when unavailable
         "change_size": str,
         "rubric_version": str,
         "error": str}                  # only when unavailable

    ``flagged`` = the judge scored the edit below the rubric threshold (likely
    pathological). ``unavailable`` = the judge could not be reached/parsed (a
    degrade-to-NULL record, never a false ``flagged``).
    """
    # Hard kill first, then the live settings mode.
    if skill_gate_off() or skill_gate_mode() == "off":
        return None
    # No router (degraded init) or no baseline to diff against — nothing to
    # screen. Degrade silently; the edit still applies upstream.
    if router is None or not current_content:
        return None

    removed = _removed_lines(current_content, proposal.proposed_content)
    change_size = proposal.change_size.value

    try:
        from genesis.eval.scorers import LLMJudgeScorer

        scorer = LLMJudgeScorer(router=router)
        passed, score, detail = await scorer.score_async(
            actual=proposal.proposed_content,
            expected=current_content,
            config={
                "rubric_name": _RUBRIC_NAME,
                "removed_content": removed or "(no lines removed)",
                "change_size": change_size,
                "edit_rationale": (proposal.rationale or "")[:1000],
            },
        )
    except Exception:
        # Rubric-not-registered / missing-placeholder / no-router / infra —
        # none of LLMJudgeScorer's built-in degrade paths. Record NULL.
        logger.warning(
            "skill-edit Critic scorer raised for %s — recording unavailable verdict",
            proposal.skill_name,
            exc_info=True,
        )
        return {
            "verdict": "unavailable",
            "change_size": change_size,
            "rubric_version": _RUBRIC_VERSION,
            "error": "scorer_exception",
        }

    # OUTAGE GUARD (mirrors surplus.quality_judge): score_async signals judge
    # call/parse failures by returning passed=False with an ``"error"`` key in
    # the detail JSON. Match on key PRESENCE (not sentinel strings) so new error
    # kinds stay covered — otherwise a provider outage would score every edit
    # "flagged", a false-positive flood.
    try:
        parsed = json.loads(detail) if detail else {}
    except (json.JSONDecodeError, ValueError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    if "error" in parsed:
        logger.info(
            "skill-edit Critic unavailable (%s) for %s — recording NULL verdict",
            parsed.get("error"),
            proposal.skill_name,
        )
        return {
            "verdict": "unavailable",
            "change_size": change_size,
            "rubric_version": parsed.get("rubric_version", _RUBRIC_VERSION),
            "error": parsed.get("error"),
        }

    return {
        "verdict": "flagged" if not passed else "clean",
        "score": score,
        "rationale": parsed.get("rationale", ""),
        "pathologies": _parse_pathologies(parsed.get("raw_response", "")),
        "change_size": change_size,
        "rubric_version": parsed.get("rubric_version", _RUBRIC_VERSION),
    }
