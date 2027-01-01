"""Parse Recommendation YAML blocks from inbox evaluation output.

Inbox evaluations produce `.genesis.md` files with structured
``### Recommendation`` YAML blocks.  This module extracts those blocks
so downstream systems (follow-up creation, digest) can consume them
programmatically.

Two vocabularies:
- Genesis-relevant: ADOPT | ADAPT | WATCH | IGNORE
  (+ BUILD, emitted only for capability-build notepad items — consumed by the
  build lane; follow-up creation takes it only while that lane is not live)
- User-relevant:    adopt | explore | bookmark | potential_skip

Capability-build extension: items evaluated under a capability-build bracket
directive additionally carry ``verdict`` (build | dont_build | needs_discussion),
``verdict_reason``, and a structured ``build_spec`` mapping. These parse into
optional fields; evaluations without them are unchanged.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import yaml

logger = logging.getLogger(__name__)

# Actions that should NOT produce follow-ups.
# BUILD is skipped by design: capability-build verdicts are consumed by the
# build lane (greenlight card -> task executor). The one exception lives in the
# consumer, not here: when the build lane is unwired or disabled,
# InboxMonitor._create_follow_ups_from_eval surfaces BUILD as a follow-up so
# the verdict is never silently dropped.
_SKIP_ACTIONS: frozenset[str] = frozenset({
    "ignore",
    "potential_skip",
    "potential skip",
    "build",
})

# Valid values for the capability-build verdict field. An unrecognized value
# parses as None (shadow-safe: bad LLM output degrades to "no verdict", it
# never invents one).
VALID_VERDICTS: frozenset[str] = frozenset({
    "build",
    "dont_build",
    "needs_discussion",
})

# ---------------------------------------------------------------------------
# Action normalisation
# ---------------------------------------------------------------------------


def normalise_action(action: str) -> str:
    """Canonical routing key for a recommendation action.

    Shared by the parser's missing-``why_not_adopt`` warning,
    ``Recommendation.is_actionable`` and InboxMonitor's follow-up routing:
    every consumer must agree that ``adapt_``/`` ADAPT ``/``adapt`` are one
    action, or an action can be routed one way and warned about another way
    (#4335).
    """
    return action.casefold().replace("_", " ").strip()


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------


@dataclass
class Recommendation:
    """A single parsed Recommendation from an inbox evaluation."""

    action: str
    next_step: str
    effort: str = "Small"
    confidence: str = "medium"
    # Genesis-relevant fields
    scope: str | None = None
    architecture_impact: str | None = None
    # User-relevant fields
    timeline: str | None = None
    relevance: str | None = None
    # Tool/product traction rubric (for Genesis-relevant external tools/repos;
    # qualitative high|medium|low — the inbox eval has no live metrics)
    tool_momentum: str | None = None
    tool_activity: str | None = None
    tool_maturity: str | None = None
    # Capability-build verdict (only for capability-notepad drops). The live
    # build lane consumes these; when the lane is unwired or disabled,
    # InboxMonitor._create_follow_ups_from_eval records them as follow-ups
    # instead (is_actionable stays False either way — see _SKIP_ACTIONS).
    verdict: str | None = None
    verdict_reason: str | None = None
    build_spec: dict | None = None
    # Context
    item_title: str = ""
    classification: str = ""  # "genesis" or "user"
    # Evaluator explanation only; missing rationale never changes routing.
    why_not_adopt: str | None = None

    @property
    def is_actionable(self) -> bool:
        """True when this recommendation should produce a follow-up."""
        return normalise_action(self.action) not in _SKIP_ACTIONS


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

# Match ## N. Title  or  ## Title  headings (item sections in multi-item evals)
_SECTION_RE = re.compile(r"^## ", re.MULTILINE)

# Match ### Recommendation heading
_REC_HEADING_RE = re.compile(
    r"^### Recommendation\s*$", re.MULTILINE,
)

# Match ```yaml ... ``` fenced code block (tolerant of whitespace)
_YAML_BLOCK_RE = re.compile(
    r"```\s*yaml\s*\n(.*?)```", re.DOTALL,
)

def parse_recommendations(evaluation_text: str) -> list[Recommendation]:
    """Extract all Recommendation YAML blocks from an evaluation response.

    Handles multi-item evaluations where each ``## N. Title`` section has
    its own ``### Recommendation`` block with a fenced YAML code block.

    Returns an empty list if no valid recommendations are found.  Malformed
    blocks are logged and skipped — never raises.
    """
    if not evaluation_text:
        return []

    results: list[Recommendation] = []

    # Split evaluation text into per-item sections on ## headings.
    # The first chunk (before the first ##) is preamble — skip it.
    sections = _SECTION_RE.split(evaluation_text)

    for section in sections:
        # Look for ### Recommendation in this section
        rec_match = _REC_HEADING_RE.search(section)
        if not rec_match:
            continue

        # Find the YAML fenced block after the heading
        after_heading = section[rec_match.end():]
        yaml_match = _YAML_BLOCK_RE.search(after_heading)
        if not yaml_match:
            logger.debug(
                "### Recommendation heading found but no ```yaml block follows",
            )
            continue

        yaml_text = yaml_match.group(1)
        try:
            data = yaml.safe_load(yaml_text)
        except yaml.YAMLError as exc:
            logger.warning("Malformed YAML in Recommendation block: %s", exc)
            continue
        except Exception as exc:  # noqa: BLE001 - a value YAML parses but cannot build
            # (an unquoted date with month 13 raises ValueError, deep nesting
            # RecursionError): skip this block, as a malformed one is skipped.
            logger.warning("Unreadable value in Recommendation block (%s)", type(exc).__name__)
            continue

        if not isinstance(data, dict):
            logger.warning(
                "Recommendation YAML is not a mapping: %s", type(data).__name__,
            )
            continue

        # Extract action — required field
        action = data.get("action")
        if not action:
            logger.warning("Recommendation block missing 'action' field")
            continue

        action = str(action).strip()
        next_step = str(data.get("next_step", "")).strip()

        # Detect classification by field presence
        has_scope = "scope" in data
        has_timeline = "timeline" in data
        if has_scope:
            classification = "genesis"
        elif has_timeline:
            classification = "user"
        else:
            # Fallback: uppercase action = genesis, lowercase = user
            classification = "genesis" if action == action.upper() else "user"

        # Extract item title from the ## heading
        title = _extract_item_title(section)

        why_not_adopt = data.get("why_not_adopt")
        why_not_adopt = (
            why_not_adopt.strip() or None if isinstance(why_not_adopt, str) else None
        )
        if normalise_action(action) == "adapt" and why_not_adopt is None:
            logger.warning("ADAPT recommendation missing usable why_not_adopt rationale")

        rec = Recommendation(
            action=action,
            next_step=next_step,
            effort=str(data.get("effort", "Small")).strip(),
            confidence=str(data.get("confidence", "medium")).strip(),
            scope=str(data["scope"]).strip() if has_scope else None,
            architecture_impact=(
                str(data["architecture_impact"]).strip()
                if "architecture_impact" in data else None
            ),
            timeline=(
                str(data["timeline"]).strip()
                if has_timeline else None
            ),
            relevance=(
                str(data["relevance"]).strip()
                if "relevance" in data else None
            ),
            tool_momentum=(
                str(data["tool_momentum"]).strip()
                if "tool_momentum" in data else None
            ),
            tool_activity=(
                str(data["tool_activity"]).strip()
                if "tool_activity" in data else None
            ),
            tool_maturity=(
                str(data["tool_maturity"]).strip()
                if "tool_maturity" in data else None
            ),
            verdict=_parse_verdict(data),
            verdict_reason=(
                str(data["verdict_reason"]).strip()
                if data.get("verdict_reason") else None
            ),
            build_spec=(
                data["build_spec"]
                if isinstance(data.get("build_spec"), dict) else None
            ),
            item_title=title,
            classification=classification,
            why_not_adopt=why_not_adopt,
        )
        results.append(rec)

    return results


def _parse_verdict(data: dict) -> str | None:
    """Normalize and validate the optional ``verdict`` field.

    Unrecognized values degrade to None with a warning — a malformed verdict
    must never masquerade as a real one downstream.
    """
    raw = data.get("verdict")
    if not raw:
        return None
    verdict = str(raw).strip().lower().replace(" ", "_")
    if verdict not in VALID_VERDICTS:
        logger.warning("Unrecognized verdict value %r — treating as absent", raw)
        return None
    return verdict


def _extract_item_title(section_text: str) -> str:
    """Extract the item title from the first line of a ## section.

    The section_text is everything AFTER the ``## `` prefix (since we split
    on ``^## ``).  So the title is the first line.
    """
    first_line = section_text.split("\n", 1)[0].strip()
    # Strip leading number + dot (e.g., "1. Evo — Autoresearch...")
    numbered = re.match(r"^\d+\.\s*(.+)$", first_line)
    if numbered:
        return numbered.group(1).strip()
    return first_line
