"""Daily triage calibration cycle — reviews recent triage decisions and updates rules.

A candidate is capped before it can replace the current file, and measured
whenever replay rows exist for the measurement:

- Label-free check: the last week of original interactions (persisted by the
  pipeline as ``triage_replay`` observations for every classified depth) is
  replayed through the old and the new calibration and the depth-flip rate is
  logged. A flip rate above the bound rejects the candidate.
- Change cap: at most a few examples may change per run, so one bad generation
  can never rewrite the whole file.
- No measurements: before the first ``triage_replay`` rows exist — a new
  install, an install where the replay writer is off, or a day on which every
  replay classification fails — there is nothing to compare against. The
  capped change is then accepted and the decision is logged, rather than
  rejecting every candidate until replay rows happen to appear.

Daily LLM-call budget: one ``30_triage_calibration`` generation call, plus at
most two classifier calls per replayed input (old + new calibration) for at
most ``_REPLAY_LIMIT`` inputs — at most 41 calls per daily run. The first
write (no current calibration) spends only the generation call.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from genesis.learning.cognitive_ledger import record_file_modification
from genesis.learning.events import LEARNING_EVENTS
from genesis.learning.triage.classifier import PARSE_FAILURE_RATIONALE, TriageClassifier
from genesis.learning.types import CalibrationRules, InteractionSummary
from genesis.observability.types import Severity, Subsystem
from genesis.util.atomic import atomic_write_text

logger = logging.getLogger(__name__)

_DEFAULT_CALIBRATION_PATH = Path(__file__).resolve().parents[2] / "identity" / "TRIAGE_CALIBRATION.md"

# Calibration state (last decision) lives OUTSIDE the
# deployable source tree, like the circuit-breaker / sentinel state files:
# an untracked ``*.state.json`` under ``src/`` would trip the deploy/restart
# guard ("Nothing was deployed") and block every later code-only deploy.
_DEFAULT_STATE_PATH = Path.home() / ".genesis" / "triage_calibration_state.json"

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
# makes the flip-rate check meaningless because everything moved at once;
# capping keeps each accepted change attributable.
_MAX_CHANGED_EXAMPLES = 3
# Hard ceiling on the merged example set so capped updates cannot grow the file
# without bound (each accepted run can add at most _MAX_CHANGED_EXAMPLES).
_MAX_EXAMPLES = 24

# Replay window and call budget. Each replayed input costs two classifier calls
# (old + new calibration), so the list is capped rather than unbounded: with
# the one generation call, a daily run spends at most
# ``1 + 2 * _REPLAY_LIMIT`` LLM calls.
_REPLAY_DAYS = 7
_REPLAY_LIMIT = 20

# The flip rate is the only measurement available (no outcome row on main
# carries an expected depth to score against); a candidate that moves more
# than a quarter of last week's decisions is rejected. When there are no
# replay rows to measure at all, the capped change is accepted and logged
# instead — see ``_decide``.
_MAX_FLIP_RATE = 0.25

# The classifier's own failure rationales. A router failure — and likewise a
# successful router call whose content failed to parse into a valid depth —
# returns the fallback depth for both calibrations, which must not be counted
# as "no flip" when replaying.
_ROUTER_FAILURE_RATIONALE = "router call failed"
_CLASSIFIER_FAILURE_RATIONALES = frozenset(
    {_ROUTER_FAILURE_RATIONALE, PARSE_FAILURE_RATIONALE}
)

# Observation type the pipeline persists for every classified interaction so
# the label-free replay measures the original interactions, not the
# classifier's own explanations (written only for depth >= FULL_ANALYSIS).
_REPLAY_OBSERVATION_TYPE = "triage_replay"


class TriageCalibrator:
    """Runs the daily triage calibration cycle."""

    def __init__(
        self,
        router,
        db,
        memory_store=None,
        calibration_path: Path | None = None,
        event_bus=None,
        state_path: Path | None = None,
    ):
        self._router = router
        self._db = db
        self._memory_store = memory_store
        self._calibration_path = calibration_path or _DEFAULT_CALIBRATION_PATH
        self._event_bus = event_bus
        # State location: an explicit state_path wins; the default calibration
        # (inside the deployable tree) keeps its state outside that tree; an
        # explicitly supplied calibration path keeps the historical adjacent
        # sidecar, so callers/tests that own the location keep owning it.
        if state_path is not None:
            self._resolved_state_path = state_path
        elif calibration_path is None:
            self._resolved_state_path = _DEFAULT_STATE_PATH
        else:
            self._resolved_state_path = self._adjacent_sidecar_path()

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

        # 6. Measure the candidate by replay before applying it. When there
        # are no replay rows yet (new install, replay writer off, or every
        # replay classification failed) ``flip_rate`` is None: ``_decide``
        # then accepts the already-capped change instead of rejecting every
        # candidate, and the reason is logged and recorded below.
        new_text = self._render_calibration(rules)
        flip_rate = await self._replay_flip_rate(current_calibration, new_text)
        accept, reason = self._decide(
            flip_rate=flip_rate,
            first_write=not current_calibration.strip(),
        )
        if flip_rate is None and current_calibration.strip():
            logger.info(
                "Triage calibration: no replay measurements available "
                "(no triage_replay rows yet, replay writer off, or all "
                "replay classifications failed); decision=%s (%s)",
                "accept" if accept else "reject",
                reason,
            )

        logger.info(
            "Triage calibration: decision=%s flip_rate=%s (%s)",
            "accept" if accept else "reject",
            "n/a" if flip_rate is None else f"{flip_rate:.2f}",
            reason,
        )

        if not accept:
            self._record_decision(
                accept=False,
                reason=reason,
                flip_rate=flip_rate,
            )
            if self._event_bus:
                await self._event_bus.emit(
                    subsystem=Subsystem.LEARNING,
                    severity=Severity.WARNING,
                    event_type=LEARNING_EVENTS["CALIBRATION_REJECTED"],
                    message=f"Calibration rejected: {reason}",
                    decision="reject",
                    flip_rate=flip_rate,
                    reason=reason,
                )
            return None

        # 7. Write atomically (via the cognitive self-mod ledger). The decision
        # is persisted only after a successful write, so the recorded decision
        # always describes a file that is actually on disk.
        await self._write_calibration(rules)
        self._record_decision(
            accept=True,
            reason=reason,
            flip_rate=flip_rate,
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
                reason=reason,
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
        for summary in inputs:
            old_result = await classifier.classify(summary, calibration_text=old_text)
            new_result = await classifier.classify(summary, calibration_text=new_text)
            if self._is_classifier_failure(old_result) or self._is_classifier_failure(
                new_result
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

    def _decide(
        self,
        *,
        flip_rate: float | None,
        first_write: bool,
    ) -> tuple[bool, str]:
        """Decide on the replay flip rate alone.

        The first write has nothing to compare against. With replay rows the
        candidate is accepted only within the flip-rate bound. With no replay
        measurements at all — before the first ``triage_replay`` rows exist,
        on an install where the replay writer is off, or when every replay
        classification failed — the already-capped change is accepted (and
        logged by the caller) rather than rejecting every candidate until
        replay rows happen to appear; the change cap bounds how much one
        unmeasured run can move.
        """
        if first_write:
            return True, "first calibration write"
        if flip_rate is not None:
            if flip_rate > _MAX_FLIP_RATE:
                return (
                    False,
                    f"flip rate {flip_rate:.2f} above {_MAX_FLIP_RATE:.2f}",
                )
            return True, f"flip rate {flip_rate:.2f}"
        return True, "no replay measurements available; accepting capped change"

    @staticmethod
    def _is_classifier_failure(result) -> bool:
        """True when the classifier never produced a real classification.

        Covers both failure rationales: the router call failed outright, and
        the router answered with content that did not parse into a valid
        depth (the QUICK_NOTE parse-failure fallback). Either way the depth
        is the fallback, not a measurement.
        """
        return result.rationale in _CLASSIFIER_FAILURE_RATIONALES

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
    def _escape_cell(text) -> str:
        """Escape a table cell so pipes/newlines in content survive the round-trip.

        Backslash is escaped first, then the cell delimiter and line breaks;
        ``_split_table_row`` reverses exactly these sequences. A newline left
        raw would end the row (and the reader's table scan), and a raw pipe
        would shift the depth cell.
        """
        return (
            str(text)
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\r", "\\r")
            .replace("\n", "\\n")
        )

    @staticmethod
    def _split_table_row(line: str) -> list[str]:
        """Split one rendered table row on UNESCAPED pipes and unescape each cell.

        Only the writer's own escape sequences (``\\\\``, ``\\|``, ``\\n``,
        ``\\r``) are decoded; any other backslash sequence is kept verbatim so
        legacy rows whose content contains literal backslashes (file paths)
        still read back unchanged under the legacy fallback in
        ``_parse_calibration_examples``.
        """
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
        """Read the few-shot table back out of a rendered calibration file.

        The writer emits ``| # | Scenario | Depth | Rationale |`` rows with
        cell content escaped (``_escape_cell``), so rows written by the current
        writer always have exactly four cells and the depth cell is selected
        by POSITION. Rows from files rendered before escaping (more than four
        cells, pipes left raw) fall back to locating the depth cell by value.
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

    def _adjacent_sidecar_path(self) -> Path:
        return self._calibration_path.with_name(self._calibration_path.name + ".state.json")

    def _state_path(self) -> Path:
        return self._resolved_state_path

    def _load_state(self) -> dict:
        # The resolved path wins; the adjacent sidecar is only a migration
        # fallback for state written by versions that stored it next to the
        # calibration file inside the deployable tree.
        candidates = [self._resolved_state_path]
        legacy = self._adjacent_sidecar_path()
        if legacy != self._resolved_state_path:
            candidates.append(legacy)
        for candidate in candidates:
            try:
                state = json.loads(candidate.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(state, dict):
                return state
        return {}

    def _save_state(self, state: dict) -> None:
        path = self._state_path()
        try:
            atomic_write_text(
                path,
                json.dumps(state, indent=2, sort_keys=True) + "\n",
            )
        except OSError:
            logger.warning("Could not persist triage calibration state", exc_info=True)

    def _record_decision(
        self,
        *,
        accept: bool,
        reason: str,
        flip_rate: float | None,
    ) -> None:
        state = self._load_state()
        state.update({
            "last_run_at": datetime.now(UTC).isoformat(),
            "last_decision": "accept" if accept else "reject",
            "last_reason": reason,
            "last_flip_rate": flip_rate,
        })
        self._save_state(state)

    # ── queries ──────────────────────────────────────────────────────────────

    async def _query_recent_observations(self) -> list[dict]:
        """Query observations table for recent triage-related entries."""
        cursor = await self._db.execute(
            "SELECT content, created_at FROM observations "
            "WHERE source = 'retrospective' AND type LIKE '%triage%' "
            "AND type != ? "
            "AND created_at >= datetime('now', '-24 hours') "
            "ORDER BY created_at DESC LIMIT 50",
            (_REPLAY_OBSERVATION_TYPE,),
        )
        rows = await cursor.fetchall()
        return [{"content": row[0], "created_at": row[1]} for row in rows]

    async def _query_replay_inputs(self) -> list[InteractionSummary]:
        """Last week's ORIGINAL interactions, newest first, as summaries.

        The pipeline persists one ``triage_replay`` observation per classified
        interaction (every depth, not only depth >= FULL_ANALYSIS) carrying
        the original user text / assistant response / tool calls. Replaying
        those measures the candidate on real inputs at every depth; replaying
        the depth>=3 ``Outcome:/rationale`` observations instead would present
        the classifier's own explanation as a user request and never exercise
        low-depth decisions.
        """
        cutoff = (datetime.now(UTC) - timedelta(days=_REPLAY_DAYS)).isoformat()
        cursor = await self._db.execute(
            "SELECT content FROM observations "
            "WHERE source = 'retrospective' AND type = ? "
            "AND created_at >= ? "
            "ORDER BY created_at DESC LIMIT ?",
            (_REPLAY_OBSERVATION_TYPE, cutoff, _REPLAY_LIMIT),
        )
        rows = await cursor.fetchall()
        return [
            self._replay_summary_from_content(index, row[0])
            for index, row in enumerate(rows)
            if row[0]
        ]

    @classmethod
    def _replay_summary_from_content(cls, index: int, content: str) -> InteractionSummary:
        """Rebuild the interaction summary persisted by the pipeline.

        Content is JSON (``user_text`` / ``response_text`` / ``session_id`` /
        ``channel`` / ``tool_calls``). Anything that is not that shape is
        treated as a bare user text rather than dropped, so a hand-written
        or legacy row still replays as an input.
        """
        user_text = content
        response_text = ""
        session_id = f"calibration-replay-{index}"
        channel = "calibration_replay"
        tool_calls: list[str] = []
        try:
            data = json.loads(content)
        except (TypeError, ValueError):
            data = None
        if isinstance(data, dict) and isinstance(data.get("user_text"), str):
            user_text = data["user_text"]
            if isinstance(data.get("response_text"), str):
                response_text = data["response_text"]
            if isinstance(data.get("session_id"), str) and data["session_id"]:
                session_id = data["session_id"]
            if isinstance(data.get("channel"), str) and data["channel"]:
                channel = data["channel"]
            if isinstance(data.get("tool_calls"), list):
                tool_calls = [str(tool) for tool in data["tool_calls"]]
        return InteractionSummary(
            session_id=session_id,
            user_text=user_text,
            response_text=response_text,
            tool_calls=tool_calls,
            token_count=0,
            channel=channel,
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
