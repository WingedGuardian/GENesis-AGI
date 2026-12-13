"""Daily triage calibration cycle — reviews recent triage decisions and updates rules.

A regeneration is never applied blind: each candidate is measured before it can
replace the current file.

- Label-free check: the last week of triage inputs is replayed through the old
  and the new calibration and the depth-flip rate is logged.
- Labelled check: user corrections / outcome rows that carry an expected depth
  score the candidate; it is accepted only within a noise band of best-so-far.
- Change cap: at most a few examples may change per run, so one bad generation
  can never rewrite the whole file.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.learning.cognitive_ledger import record_file_modification
from genesis.learning.events import LEARNING_EVENTS
from genesis.learning.triage.classifier import TriageClassifier
from genesis.learning.types import CalibrationRules, InteractionSummary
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

# ── Measurement / acceptance bounds ──────────────────────────────────────────

# A day may change a handful of examples, never the whole file. A full rewrite
# makes the flip-rate and labelled-score checks meaningless because everything
# moved at once; capping keeps each accepted change attributable.
_MAX_CHANGED_EXAMPLES = 3
# Hard ceiling on the merged example set so capped updates cannot grow the file
# without bound (each accepted run can add at most _MAX_CHANGED_EXAMPLES).
_MAX_EXAMPLES = 24

# Replay window and call budget. Each replayed input costs two classifier calls
# (old + new calibration), so the list is capped rather than unbounded.
_REPLAY_DAYS = 7
_REPLAY_LIMIT = 20

# Labelled cases come from the outcome bus. A row is usable only when its
# metadata carries both the triage input and the expected depth.
_LABELLED_SIGNAL_TYPES = ("triage_correction", "execution_outcome")
_LABELLED_LOOKBACK_DAYS = 90
_LABELLED_LIMIT = 50

# Sampling noise on a small labelled set, floored: even a perfect score on a
# handful of cases is not a precise estimate, so a 10-point drop is never
# treated as a regression on its own.
_MIN_NOISE_BAND = 0.10
# Without labelled cases the flip rate is the only evidence; a candidate that
# moves more than a quarter of last week's decisions is rejected.
_MAX_FLIP_RATE_WITHOUT_LABELS = 0.25

# The classifier's own failure rationale. A router failure returns the fallback
# depth for both calibrations, which must not be counted as "no flip".
_ROUTER_FAILURE_RATIONALE = "router call failed"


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
        """Run daily calibration cycle. Returns CalibrationRules or None on failure.

        None also means "no change applied": a candidate that loses the
        measurement gate leaves the current file untouched.
        """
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
        # rewrite. A candidate that would drop required depth coverage is
        # rejected outright and the current file is kept.
        old_examples = self._parse_calibration_examples(current_calibration)
        capped = self._cap_changed_examples(old_examples, rules.examples)
        if capped is None:
            logger.warning("Capped calibration lost required depth coverage — keeping current file")
            self._record_decision(
                accept=False,
                reason="capped candidate lost depth coverage",
                flip_rate=None,
                new_score=None,
                n_labelled=0,
            )
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_REJECTED"],
                    message="Capped candidate lost depth coverage",
                    decision="reject",
                )
            return None
        rules = replace(rules, examples=capped)

        # 6. Measure the candidate before applying it.
        new_text = self._render_calibration(rules)
        flip_rate = await self._replay_flip_rate(current_calibration, new_text)
        labelled_cases = await self._query_labelled_cases()
        new_score = (
            await self._score_labelled_cases(new_text, labelled_cases)
            if labelled_cases
            else None
        )
        best_score = self._best_score()
        accept, reason = self._decide(
            flip_rate=flip_rate,
            new_score=new_score,
            n_labelled=len(labelled_cases),
            best_score=best_score,
            first_write=not current_calibration.strip(),
        )

        logger.info(
            "Triage calibration: decision=%s flip_rate=%s labelled_score=%s best=%s (%s)",
            "accept" if accept else "reject",
            "n/a" if flip_rate is None else f"{flip_rate:.2f}",
            "n/a" if new_score is None else f"{new_score:.2f}",
            "n/a" if best_score is None else f"{best_score:.2f}",
            reason,
        )

        if not accept:
            self._record_decision(
                accept=False,
                reason=reason,
                flip_rate=flip_rate,
                new_score=new_score,
                n_labelled=len(labelled_cases),
            )
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_REJECTED"],
                    message=f"Calibration rejected: {reason}",
                    decision="reject",
                    flip_rate=flip_rate,
                    labelled_score=new_score,
                    best_score=best_score,
                )
            return None

        # 7. Write atomically (via the cognitive self-mod ledger). The decision
        # is persisted only after a successful write, so the stored best score
        # always describes a file that is actually on disk.
        await self._write_calibration(rules)
        self._record_decision(
            accept=True,
            reason=reason,
            flip_rate=flip_rate,
            new_score=new_score,
            n_labelled=len(labelled_cases),
        )

        if self._event_bus:
            await self._event_bus.emit(
                subsystem=Subsystem.LEARNING,
                severity=Severity.INFO,
                event_type=LEARNING_EVENTS["CALIBRATION_COMPLETED"],
                message=f"Calibration updated with {len(rules.examples)} examples",
                example_count=len(rules.examples),
                rule_count=len(rules.rules),
                decision="accept",
                flip_rate=flip_rate,
                labelled_score=new_score,
            )

        return rules

    # ── measurement ──────────────────────────────────────────────────────────

    async def _replay_flip_rate(self, old_text: str, new_text: str) -> float | None:
        """Fraction of last week's triage inputs whose depth changes under the candidate.

        Label-free: the inputs are recent triage observations and the depths are
        the classifier's own assignments under the old and the new calibration.
        Returns None when there is nothing comparable.
        """
        if not old_text.strip():
            return None
        inputs = await self._query_replay_inputs()
        if not inputs:
            return None

        classifier = TriageClassifier(self._router)
        flips = 0
        compared = 0
        for index, text in enumerate(inputs):
            summary = self._replay_summary(index, text)
            old_result = await classifier.classify(summary, calibration_text=old_text)
            new_result = await classifier.classify(summary, calibration_text=new_text)
            if (
                old_result.rationale == _ROUTER_FAILURE_RATIONALE
                or new_result.rationale == _ROUTER_FAILURE_RATIONALE
            ):
                continue
            compared += 1
            if old_result.depth != new_result.depth:
                flips += 1

        if compared == 0:
            logger.info("Triage calibration replay: no comparable inputs")
            return None
        logger.info(
            "Triage calibration replay: %d/%d decisions flipped over %d inputs",
            flips, compared, len(inputs),
        )
        return flips / compared

    async def _score_labelled_cases(
        self, calibration_text: str, cases: list[tuple[str, int]]
    ) -> float | None:
        """Exact-depth accuracy of a calibration on labelled cases."""
        if not cases:
            return None
        classifier = TriageClassifier(self._router)
        correct = 0
        scored = 0
        for index, (text, expected) in enumerate(cases):
            summary = self._replay_summary(index, text)
            result = await classifier.classify(summary, calibration_text=calibration_text)
            if result.rationale == _ROUTER_FAILURE_RATIONALE:
                continue
            scored += 1
            correct += int(result.depth == expected)
        if scored == 0:
            return None
        return correct / scored

    def _decide(
        self,
        *,
        flip_rate: float | None,
        new_score: float | None,
        n_labelled: int,
        best_score: float | None,
        first_write: bool,
    ) -> tuple[bool, str]:
        """Accept only a measured candidate; the first write has nothing to compare against."""
        if first_write:
            return True, "first calibration write"
        if new_score is not None:
            band = self._noise_band(new_score, n_labelled)
            if best_score is not None and new_score < best_score - band:
                return (
                    False,
                    f"labelled score {new_score:.2f} below best {best_score:.2f} "
                    f"minus noise band {band:.2f}",
                )
            return True, f"labelled score {new_score:.2f} (band {band:.2f})"
        if flip_rate is not None:
            if flip_rate > _MAX_FLIP_RATE_WITHOUT_LABELS:
                return (
                    False,
                    f"flip rate {flip_rate:.2f} above {_MAX_FLIP_RATE_WITHOUT_LABELS:.2f} "
                    "with no labelled cases",
                )
            return True, f"flip rate {flip_rate:.2f} with no labelled cases"
        return False, "no measurements available"

    @staticmethod
    def _noise_band(score: float, n_cases: int) -> float:
        """Binomial standard error of an accuracy, floored.

        The band is measured from the observed score and case count, so a
        perfect score on one case still admits a 10-point wobble instead of
        pretending the estimate is exact.
        """
        variance = max(score * (1.0 - score), 1e-9)
        standard_error = math.sqrt(variance / max(n_cases, 1))
        return max(_MIN_NOISE_BAND, standard_error)

    # ── change cap ───────────────────────────────────────────────────────────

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

        Removals are not applied: an example the candidate dropped stays, because
        a deletion is as large a change as a rewrite. Returns None when the merged
        set no longer covers every required depth (the caller keeps the old file).
        """
        if not old_examples:
            return new_examples

        old_by_key = {self._example_key(ex): ex for ex in old_examples}
        merged: list[dict] = []
        merged_keys: set[str] = set()
        seen_old: set[str] = set()
        budget = _MAX_CHANGED_EXAMPLES
        # Room for genuinely new scenarios; replacements do not grow the file.
        room = max(0, _MAX_EXAMPLES - len(old_examples))

        def append(example: dict, key: str) -> None:
            if key not in merged_keys:
                merged.append(example)
                merged_keys.add(key)

        for example in new_examples:
            key = self._example_key(example)
            if key in merged_keys:
                continue
            old = old_by_key.get(key)
            if old is not None:
                seen_old.add(key)
            if old is not None and self._same_example(old, example):
                append(old, key)
            elif budget > 0 and (old is not None or room > 0):
                append(example, key)
                budget -= 1
                if old is None:
                    room -= 1
            elif old is not None:
                append(old, key)
            # A brand-new example over budget is dropped.

        # Keep examples the candidate omitted entirely: a removal is a change too.
        for example in old_examples:
            key = self._example_key(example)
            if key not in seen_old:
                append(example, key)

        depths = {ex.get("depth") for ex in merged}
        if len(merged) < _MIN_EXAMPLES or not _REQUIRED_DEPTHS.issubset(depths):
            return None
        return merged

    @staticmethod
    def _parse_calibration_examples(text: str) -> list[dict]:
        """Read the few-shot table back out of a rendered calibration file.

        The writer emits ``| # | Scenario | Depth | Rationale |`` rows. The depth
        cell is located by value rather than position so a scenario or rationale
        containing a pipe does not shift the parse.
        """
        examples: list[dict] = []
        in_table = False
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("| # | Scenario"):
                in_table = True
                continue
            if not in_table:
                continue
            if not stripped.startswith("|"):
                break
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) < 3 or not cells[0].isdigit():
                continue
            depth_index = next(
                (i for i in range(1, len(cells)) if cells[i].isdigit() and int(cells[i]) in _REQUIRED_DEPTHS),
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

    # ── persistence ──────────────────────────────────────────────────────────

    def _state_path(self) -> Path:
        return self._calibration_path.with_name(self._calibration_path.name + ".state.json")

    def _load_state(self) -> dict:
        try:
            state = json.loads(self._state_path().read_text())
        except (OSError, ValueError):
            return {}
        return state if isinstance(state, dict) else {}

    def _save_state(self, state: dict) -> None:
        path = self._state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w", dir=path.parent, delete=False, suffix=".tmp"
            ) as handle:
                json.dump(state, handle, indent=2, sort_keys=True)
                handle.write("\n")
                temp_path = Path(handle.name)
            os.replace(temp_path, path)
        except OSError:
            logger.warning("Could not persist triage calibration state", exc_info=True)

    def _best_score(self) -> float | None:
        best = self._load_state().get("best_score")
        if isinstance(best, (int, float)) and not isinstance(best, bool):
            return float(best)
        return None

    def _record_decision(
        self,
        *,
        accept: bool,
        reason: str,
        flip_rate: float | None,
        new_score: float | None,
        n_labelled: int,
    ) -> None:
        state = self._load_state()
        state.update({
            "last_run_at": datetime.now(UTC).isoformat(),
            "last_decision": "accept" if accept else "reject",
            "last_reason": reason,
            "last_flip_rate": flip_rate,
            "last_labelled_score": new_score,
            "last_labelled_cases": n_labelled,
        })
        best = state.get("best_score")
        if accept and new_score is not None and (
            not isinstance(best, (int, float))
            or isinstance(best, bool)
            or new_score > best
        ):
            state["best_score"] = new_score
        self._save_state(state)

    # ── queries ──────────────────────────────────────────────────────────────

    async def _query_recent_observations(self) -> list[dict]:
        """Query observations table for recent triage-related entries."""
        cursor = await self._db.execute(
            "SELECT content, created_at FROM observations "
            "WHERE source = 'retrospective' AND type LIKE '%triage%' "
            "AND created_at >= datetime('now', '-24 hours') "
            "ORDER BY created_at DESC LIMIT 50"
        )
        rows = await cursor.fetchall()
        return [{"content": row[0], "created_at": row[1]} for row in rows]

    async def _query_replay_inputs(self) -> list[str]:
        """Last week's triage observation texts, newest first.

        These are the stored triage inputs: the pipeline keeps the observation
        (outcome + rationale) rather than the raw interaction, so the replay is
        bounded by what the database actually retains.
        """
        cutoff = (datetime.now(UTC) - timedelta(days=_REPLAY_DAYS)).isoformat()
        cursor = await self._db.execute(
            "SELECT content FROM observations "
            "WHERE source = 'retrospective' AND type LIKE '%triage%' "
            "AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT ?",
            (cutoff, _REPLAY_LIMIT),
        )
        rows = await cursor.fetchall()
        return [row[0] for row in rows if row[0]]

    async def _query_labelled_cases(self) -> list[tuple[str, int]]:
        """Labelled triage cases from the outcome bus as (input, expected depth).

        A row qualifies only when its metadata carries the triage input and the
        depth the outcome implies; unlabelled outcome rows are skipped rather
        than guessed at.
        """
        cutoff = (datetime.now(UTC) - timedelta(days=_LABELLED_LOOKBACK_DAYS)).isoformat()
        cursor = await self._db.execute(
            "SELECT metadata FROM outcome_events "
            "WHERE signal_type IN (?, ?) AND metadata IS NOT NULL "
            "AND occurred_at >= ? "
            "ORDER BY occurred_at DESC LIMIT ?",
            (*_LABELLED_SIGNAL_TYPES, cutoff, _LABELLED_LIMIT),
        )
        rows = await cursor.fetchall()

        cases: list[tuple[str, int]] = []
        for row in rows:
            try:
                metadata = json.loads(row[0])
            except (TypeError, ValueError):
                continue
            if not isinstance(metadata, dict):
                continue
            # Explicit keys only: generic "depth"/"text" metadata on an outcome
            # row would label the wrong thing.
            text = metadata.get("triage_input") or metadata.get("input")
            expected = next(
                (
                    metadata[key]
                    for key in ("expected_depth", "corrected_depth")
                    if metadata.get(key) is not None
                ),
                None,
            )
            if not isinstance(text, str) or not text.strip():
                continue
            try:
                depth = int(expected)
            except (TypeError, ValueError):
                continue
            if depth in _REQUIRED_DEPTHS:
                cases.append((text, depth))
        return cases

    @staticmethod
    def _replay_summary(index: int, text: str) -> InteractionSummary:
        return InteractionSummary(
            session_id=f"calibration-replay-{index}",
            user_text=text,
            response_text="",
            tool_calls=[],
            token_count=0,
            channel="calibration_replay",
            timestamp=datetime.now(UTC),
        )

    # ── validation / rendering ───────────────────────────────────────────────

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
                f"| {i} | {ex.get('scenario', '')} | {ex.get('depth', '?')} | {ex.get('rationale', '')} |"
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
