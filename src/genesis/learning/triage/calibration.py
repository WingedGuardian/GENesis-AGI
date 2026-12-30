"""Daily triage calibration cycle — reviews recent triage decisions and updates rules.

Each daily regeneration is capped against the current calibration file so at most
a small number of examples can change per run, preventing a single bad generation
from rewriting the entire file.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from genesis.learning.cognitive_ledger import record_file_modification
from genesis.learning.events import LEARNING_EVENTS
from genesis.learning.types import CalibrationRules
from genesis.observability.types import Severity, Subsystem

logger = logging.getLogger(__name__)

_DEFAULT_CALIBRATION_PATH = Path(__file__).resolve().parents[2] / "identity" / "TRIAGE_CALIBRATION.md"

_CALIBRATION_PROMPT = """\
You are reviewing recent triage classification decisions to improve calibration.

Here are recent triage-related observations from the last 24 hours:

{observations}

Current calibration file:
{current_calibration}

## Bias Correction (mandatory — keep this principle in EVERY regeneration)
Corrections, frustration, and identified mistakes are MORE valuable for learning than
smooth interactions. A user correction or expressed frustration is WORTH_THINKING (2) or
higher. Smooth, happy interactions are QUICK_NOTE (1) unless they contain genuinely novel
technical information. Do NOT inflate depth because the user praised the response — praise
signals satisfaction, not learning value.

Your task:
1. Review the observations for under-classification (depth too low) and over-classification (depth too high).
2. Generate updated few-shot examples and calibration rules.
3. You MUST produce at least 5 examples covering depths 0 through 4.
4. You MUST include at least one example of user PRAISE/satisfaction scored as depth 1 (not
   inflated) AND at least one example of a user CORRECTION or FRUSTRATION scored as depth 2 or
   higher. Include one rule beginning "BIAS RULE:" stating that praise alone does not raise
   depth and that corrections/frustration are depth 2 or higher.

Respond with ONLY a JSON object (no markdown fencing) with this structure:
{{
  "examples": [
    {{"scenario": "...", "depth": 0, "rationale": "..."}},
    ...
  ],
  "rules": ["rule text", ...],
  "source_model": "your model name or identifier"
}}
"""

_MIN_EXAMPLES = 5
_REQUIRED_DEPTHS = {0, 1, 2, 3, 4}

# Fixed bias-correction invariant (mirrors the classifier's hardcoded bias block).
# Injected into a regenerated calibration's rules when the model omits it, so the
# principle is always present without rejecting valid adaptive output.
_CANONICAL_BIAS_RULE = (
    "BIAS RULE: User frustration or correction = WORTH_THINKING (2) minimum. "
    "User praise or satisfaction = QUICK_NOTE (1) unless genuinely novel "
    "information is present."
)

# A day may change a handful of examples, never the whole file.
_MAX_CHANGED_EXAMPLES = 3
# Hard ceiling on the merged example set so capped updates cannot grow the file
# without bound (each accepted run can add at most _MAX_CHANGED_EXAMPLES).
_MAX_EXAMPLES = 24


class TriageCalibrator:
    """Runs the daily triage calibration cycle."""

    def __init__(
        self,
        router,
        db,
        memory_store=None,
        calibration_path: Path | None = None,
        event_bus=None,
    ):
        self._router = router
        self._db = db
        self._memory_store = memory_store
        self._calibration_path = calibration_path or _DEFAULT_CALIBRATION_PATH
        self._event_bus = event_bus

    async def run_daily_calibration(self) -> CalibrationRules | None:
        """Run daily calibration cycle. Returns CalibrationRules or None on failure."""
        # 1. Sample recent triage observations
        observations = await self._query_recent_observations()
        if not observations:
            logger.info("No recent triage observations found, skipping calibration")
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.INFO,
                    event_type=LEARNING_EVENTS["CALIBRATION_SKIPPED"],
                    message="No recent triage observations — nothing to calibrate",
                )
            return None

        # 2. Read current calibration file
        current_calibration = ""
        if self._calibration_path.exists():
            current_calibration = self._calibration_path.read_text()

        # 3. Build prompt and call LLM
        obs_text = "\n".join(
            f"- [{row.get('created_at', '?')}] {row.get('content', '')}"
            for row in observations
        )
        prompt = _CALIBRATION_PROMPT.format(
            observations=obs_text, current_calibration=current_calibration
        )

        # 30_triage_calibration — DAILY calibration of the 29_retrospective_triage classifier.
        # Regenerates TRIAGE_CALIBRATION.md few-shot rules. Does NOT classify
        # interactions itself. See _call_site_meta.py for the triage-family map.
        result = await self._router.route_call(
            "30_triage_calibration",
            [{"role": "user", "content": prompt}],
        )

        if not result.success or not result.content:
            logger.warning("Calibration LLM call failed")
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_FAILED"],
                    message="LLM call failed",
                )
            return None

        # 4. Parse and validate. Record the provider the router actually used
        # rather than the model's self-reported name.
        routed_provider = (
            getattr(result, "provider_used", None)
            or getattr(result, "served_model", None)
            or getattr(result, "model_id", None)
        )
        rules = self._parse_and_validate(result.content, routed_provider=routed_provider)
        if rules is None:
            logger.warning("Calibration output failed validation")
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_FAILED"],
                    message="Validation failed",
                )
            return None

        # 5. Cap the diff against the current file instead of accepting a full
        # rewrite. If an existing file is present on disk but its table cannot
        # be parsed, fail closed instead of treating it as empty and bypassing
        # the cap. A candidate that would drop required depth coverage is also
        # rejected and the current file is kept.
        old_examples = self._parse_calibration_examples(current_calibration)
        if current_calibration.strip() and not old_examples:
            logger.warning(
                "Existing calibration file has no parseable examples — keeping current file"
            )
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_SKIPPED"],
                    message="Existing calibration table unreadable; keeping current file",
                )
            return None
        capped = self._cap_changed_examples(old_examples, rules.examples)
        if capped is None:
            logger.warning("Capped calibration lost required depth coverage — keeping current file")
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_SKIPPED"],
                    message="Capped calibration lost required depth coverage",
                )
            return None
        rules = replace(rules, examples=capped)

        # 6. Write calibration file atomically
        await self._write_calibration(rules)

        # 7. Emit completion event
        if self._event_bus:
            await self._event_bus.emit(
                subsystem=Subsystem.LEARNING,
                severity=Severity.INFO,
                event_type=LEARNING_EVENTS["CALIBRATION_COMPLETED"],
                message=(
                    f"Calibration updated with {len(rules.examples)} examples "
                    f"and {len(rules.rules)} rules (by {rules.source_model})"
                ),
            )

        return rules

    @staticmethod
    def _example_key(example: dict) -> str:
        return " ".join(str(example.get("scenario", "")).lower().split())

    @classmethod
    def _same_example(cls, left: dict, right: dict) -> bool:
        return (
            left.get("depth") == right.get("depth")
            and " ".join(str(left.get("rationale", "")).lower().split())
            == " ".join(str(right.get("rationale", "")).lower().split())
        )

    def _cap_changed_examples(
        self, old_examples: list[dict], new_examples: list[dict]
    ) -> list[dict] | None:
        """Merge at most _MAX_CHANGED_EXAMPLES edits from the candidate into the old set.

        Preserves distinct existing rows even when normalized scenario keys collide.
        Omitted examples stay unless the table is already at _MAX_EXAMPLES and the
        candidate proposes a replacement within budget that preserves depth coverage.
        Returns None when the merged set no longer covers every required depth.
        """
        if not old_examples:
            return new_examples

        old_buckets: dict[str, list[int]] = {}
        for idx, ex in enumerate(old_examples):
            old_buckets.setdefault(self._example_key(ex), []).append(idx)

        matched_old_indices: set[int] = set()
        merged: list[dict] = []
        seen_new_keys: set[str] = set()
        pending_new: list[dict] = []
        budget = _MAX_CHANGED_EXAMPLES
        room = max(0, _MAX_EXAMPLES - len(old_examples))

        for example in new_examples:
            key = self._example_key(example)
            bucket = old_buckets.get(key)
            if bucket:
                candidates = [i for i in bucket if i not in matched_old_indices]
                if not candidates:
                    continue
                exact = next(
                    (i for i in candidates if old_examples[i].get("scenario") == example.get("scenario")),
                    candidates[0],
                )
                matched_old_indices.add(exact)
                old = old_examples[exact]
                if self._same_example(old, example):
                    merged.append(old)
                elif budget > 0:
                    merged.append(example)
                    budget -= 1
                else:
                    merged.append(old)
            else:
                if key in seen_new_keys:
                    continue
                seen_new_keys.add(key)
                if budget > 0 and room > 0:
                    merged.append(example)
                    budget -= 1
                    room -= 1
                elif budget > 0:
                    pending_new.append(example)

        omitted = [ex for idx, ex in enumerate(old_examples) if idx not in matched_old_indices]
        if pending_new and budget > 0 and omitted:
            depth_counts: dict[int, int] = {}
            for ex in merged + omitted:
                d = ex.get("depth")
                if isinstance(d, int):
                    depth_counts[d] = depth_counts.get(d, 0) + 1
            for new_ex in pending_new:
                if budget <= 0 or not omitted:
                    break
                new_d = new_ex.get("depth")
                evict_idx = None
                for oi, old_ex in enumerate(omitted):
                    od = old_ex.get("depth")
                    if od not in _REQUIRED_DEPTHS or depth_counts.get(od, 0) > 1 or od == new_d:
                        evict_idx = oi
                        break
                if evict_idx is None:
                    continue
                evicted = omitted.pop(evict_idx)
                od = evicted.get("depth")
                if isinstance(od, int):
                    depth_counts[od] = depth_counts.get(od, 0) - 1
                if isinstance(new_d, int):
                    depth_counts[new_d] = depth_counts.get(new_d, 0) + 1
                merged.append(new_ex)
                budget -= 1

        merged.extend(omitted)

        depths = {ex.get("depth") for ex in merged}
        if len(merged) < _MIN_EXAMPLES or not _REQUIRED_DEPTHS.issubset(depths):
            return None
        return merged

    @staticmethod
    def _escape_cell(text) -> str:
        """Escape a table cell so pipes/newlines in content survive the round-trip."""
        return (
            str(text)
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\r", "\\r")
            .replace("\n", "\\n")
        )

    @staticmethod
    def _split_table_row(line: str) -> list[str]:
        """Split one rendered table row on unescaped pipes and unescape each cell."""
        stripped = line.strip()
        if stripped.startswith("|"):
            stripped = stripped[1:]
        if stripped.endswith("|"):
            stripped = stripped[:-1]
        cells: list[str] = []
        current: list[str] = []
        index = 0
        while index < len(stripped):
            char = stripped[index]
            if char == "\\" and index + 1 < len(stripped):
                nxt = stripped[index + 1]
                if nxt == "n":
                    current.append("\n")
                elif nxt == "r":
                    current.append("\r")
                elif nxt in ("|", "\\"):
                    current.append(nxt)
                else:
                    current.append(char)
                    current.append(nxt)
                index += 2
                continue
            if char == "|":
                cells.append("".join(current).strip())
                current = []
            else:
                current.append(char)
            index += 1
        cells.append("".join(current).strip())
        return cells

    @staticmethod
    def _parse_calibration_examples(text: str) -> list[dict]:
        """Read the few-shot table back out of a rendered calibration file."""
        examples: list[dict] = []
        in_table = False
        for line in text.splitlines():
            stripped = line.strip()
            if not in_table:
                if stripped.startswith("|"):
                    hdr = [c.lower() for c in TriageCalibrator._split_table_row(stripped)]
                    if len(hdr) >= 3 and hdr[0] == "#" and "scenario" in hdr[1]:
                        in_table = True
                continue
            if not stripped.startswith("|"):
                break
            cells = TriageCalibrator._split_table_row(stripped)
            if len(cells) < 3 or not cells[0].isdigit():
                continue
            if len(cells) == 4:
                if not cells[2].isdigit() or int(cells[2]) not in _REQUIRED_DEPTHS:
                    continue
                examples.append({
                    "scenario": cells[1],
                    "depth": int(cells[2]),
                    "rationale": cells[3],
                })
                continue
            depth_index = next(
                (
                    i
                    for i in range(len(cells) - 2, 0, -1)
                    if cells[i].isdigit() and int(cells[i]) in _REQUIRED_DEPTHS
                ),
                None,
            )
            if depth_index is None:
                continue
            examples.append({
                "scenario": " | ".join(cells[1:depth_index]),
                "depth": int(cells[depth_index]),
                "rationale": " | ".join(cells[depth_index + 1:]),
            })
        return examples

    async def _query_recent_observations(self) -> list[dict]:
        """Query triage-related observations from the last 24 hours."""
        cursor = await self._db.execute(
            "SELECT content, created_at FROM observations "
            "WHERE source = 'retrospective' AND type LIKE '%triage%' "
            "AND created_at >= datetime('now', '-24 hours') "
            "ORDER BY created_at DESC LIMIT 50"
        )
        rows = await cursor.fetchall()
        return [{"content": row[0], "created_at": row[1]} for row in rows]

    def _parse_and_validate(
        self, content: str, *, routed_provider: str | None = None
    ) -> CalibrationRules | None:
        """Parse LLM output and validate minimum requirements."""
        data = None

        # 1. Try direct json.loads first.
        with contextlib.suppress(json.JSONDecodeError, ValueError):
            data = json.loads(content.strip())

        # 2. Greedy regex fallback — handles markdown ```json fences.
        if data is None:
            json_match = re.search(r"\{.*\}", content, re.DOTALL)
            if json_match:
                with contextlib.suppress(json.JSONDecodeError, ValueError):
                    data = json.loads(json_match.group())

        if data is None:
            logger.warning("Calibration output is not valid JSON")
            return None

        examples = data.get("examples", [])
        rules = data.get("rules", [])
        # The provider the router reports is authoritative over the model's
        # self-report; the self-report is only a fallback when routing is unknown.
        source_model = routed_provider or data.get("source_model", "unknown")

        # Defensive: the model returns arbitrary JSON. Guard against non-list
        # examples/rules (e.g. null) so a malformed response fails gracefully
        # (skip + keep the current file) rather than raising into the daily job.
        if not isinstance(examples, list) or not isinstance(rules, list):
            logger.warning("Calibration JSON had non-list examples/rules — skipping")
            return None
        rules = [r for r in rules if isinstance(r, str)]

        if len(examples) < _MIN_EXAMPLES:
            logger.warning("Too few examples: %d < %d", len(examples), _MIN_EXAMPLES)
            return None

        depths_covered = {ex.get("depth") for ex in examples}
        if not _REQUIRED_DEPTHS.issubset(depths_covered):
            missing = _REQUIRED_DEPTHS - depths_covered
            logger.warning("Missing depth coverage: %s", missing)
            return None

        # The bias-correction rule is a fixed invariant we own (it mirrors the
        # classifier's hardcoded bias block). Don't reject otherwise-valid adaptive
        # output for omitting it — guarantee it by appending the canonical rule when
        # the model didn't supply one, so the daily example-tuning still lands.
        has_bias_rule = any(
            isinstance(r, str) and r.strip().lower().startswith("bias rule")
            for r in rules
        )
        if not has_bias_rule:
            rules = [*rules, _CANONICAL_BIAS_RULE]
            logger.info("Calibration lacked a BIAS RULE — injected the canonical rule")

        return CalibrationRules(
            examples=examples,
            rules=rules,
            generated_at=datetime.now(UTC),
            source_model=source_model,
        )

    @staticmethod
    def _render_calibration(rules: CalibrationRules) -> str:
        lines = [
            "---",
            # TODO(triage-calibration C): derive/bump the version instead of hardcoding
            # "1.0" so a regeneration doesn't silently reset a curated version bump.
            'version: "1.0"',
            "description: >",
            "  Few-shot calibration examples for the triage classifier.",
            f"  Generated at {rules.generated_at.isoformat()} by {rules.source_model}.",
            "---",
            "",
            "## Few-Shot Examples",
            "",
            "| # | Scenario | Depth | Rationale |",
            "|---|----------|-------|-----------|",
        ]
        for i, ex in enumerate(rules.examples, 1):
            lines.append(
                f"| {i} | {TriageCalibrator._escape_cell(ex.get('scenario', ''))} "
                f"| {ex.get('depth', '?')} "
                f"| {TriageCalibrator._escape_cell(ex.get('rationale', ''))} |"
            )

        lines.extend([
            "",
            "## Calibration Rules",
            "",
        ])
        for rule in rules.rules:
            lines.append(f"- {rule}")
        lines.append("")

        return "\n".join(lines)

    async def _write_calibration(self, rules: CalibrationRules) -> None:
        """Render the calibration file and write it atomically.

        The write is routed through the cognitive self-mod ledger
        (:mod:`genesis.learning.cognitive_ledger`) so the prior version is
        captured and a degrading regeneration can be rolled back.
        """
        await record_file_modification(
            self._db,
            actor="triage_calibration_daily",
            path=self._calibration_path,
            new_content=self._render_calibration(rules),
            summary=f"triage calibration regen by {rules.source_model}",
            metadata={
                "example_count": len(rules.examples),
                "rule_count": len(rules.rules),
                "source_model": rules.source_model,
            },
        )
