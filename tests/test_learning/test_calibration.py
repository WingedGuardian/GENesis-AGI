"""Tests for triage calibration cycle."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from genesis.learning.triage.calibration import TriageCalibrator
from genesis.learning.types import CalibrationRules


@dataclass
class FakeRoutingResult:
    success: bool = True
    content: str = ""
    provider_used: str | None = None


def _make_router(
    content: str, success: bool = True, provider_used: str | None = None
) -> MagicMock:
    router = MagicMock()

    async def _route(site: str, _messages: list, **_kwargs):
        # The calibrator replays inputs through TriageClassifier
        # (29_retrospective_triage) once an existing calibration is present;
        # answer those with a parseable classification, not the calibration
        # payload, or every replay measurement is a parse failure.
        if site == "29_retrospective_triage" and success:
            return FakeRoutingResult(
                success=True,
                content='{"depth": 1, "rationale": "r"}',
                provider_used=provider_used,
            )
        return FakeRoutingResult(
            success=success, content=content, provider_used=provider_used
        )

    router.route_call = AsyncMock(side_effect=_route)
    return router


def _make_db_with_observations(rows: list[dict] | None = None) -> AsyncMock:
    """DB mock that returns rows from async execute + fetchall."""
    resolved = rows or []
    # Convert dicts to tuples matching SELECT content, created_at
    tuples = [(r["content"], r["created_at"]) for r in resolved]
    cursor = AsyncMock()
    cursor.fetchall = AsyncMock(return_value=tuples)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=cursor)
    return db


VALID_LLM_OUTPUT_FENCED = """```json
{
  "examples": [
    {"scenario": "a", "depth": 0, "rationale": "trivial"},
    {"scenario": "b", "depth": 1, "rationale": "simple"},
    {"scenario": "c", "depth": 2, "rationale": "moderate"},
    {"scenario": "d", "depth": 3, "rationale": "complex"},
    {"scenario": "e", "depth": 4, "rationale": "obstacle"}
  ],
  "rules": ["rule1", "BIAS RULE: praise alone does not raise depth; corrections/frustration are depth 2+"],
  "source_model": "test-model"
}
```"""

VALID_LLM_OUTPUT = """{
  "examples": [
    {"scenario": "a", "depth": 0, "rationale": "trivial"},
    {"scenario": "b", "depth": 1, "rationale": "simple"},
    {"scenario": "c", "depth": 2, "rationale": "moderate"},
    {"scenario": "d", "depth": 3, "rationale": "complex"},
    {"scenario": "e", "depth": 4, "rationale": "obstacle"}
  ],
  "rules": ["rule1", "BIAS RULE: praise alone does not raise depth; corrections/frustration are depth 2+"],
  "source_model": "test-model"
}"""

TOO_FEW_EXAMPLES = """{
  "examples": [
    {"scenario": "a", "depth": 0, "rationale": "trivial"},
    {"scenario": "b", "depth": 1, "rationale": "simple"}
  ],
  "rules": ["rule1"],
  "source_model": "test-model"
}"""

# Full depth coverage but rules lack a "BIAS RULE:" entry -> canonical rule injected.
MISSING_BIAS_RULE = """{
  "examples": [
    {"scenario": "a", "depth": 0, "rationale": "trivial"},
    {"scenario": "b", "depth": 1, "rationale": "simple"},
    {"scenario": "c", "depth": 2, "rationale": "moderate"},
    {"scenario": "d", "depth": 3, "rationale": "complex"},
    {"scenario": "e", "depth": 4, "rationale": "obstacle"}
  ],
  "rules": ["rule1", "rule2"],
  "source_model": "test-model"
}"""

# JSON-valid but rules is null (non-list) -> must fail gracefully (None), not raise.
NULL_RULES = """{
  "examples": [
    {"scenario": "a", "depth": 0, "rationale": "trivial"},
    {"scenario": "b", "depth": 1, "rationale": "simple"},
    {"scenario": "c", "depth": 2, "rationale": "moderate"},
    {"scenario": "d", "depth": 3, "rationale": "complex"},
    {"scenario": "e", "depth": 4, "rationale": "obstacle"}
  ],
  "rules": null,
  "source_model": "test-model"
}"""


OLD_CALIBRATION = """---
version: "1.0"
---

## Few-Shot Examples

| # | Scenario | Depth | Rationale |
|---|----------|-------|-----------|
| 1 | old-a | 0 | trivial |
| 2 | old-b | 1 | simple |
| 3 | old-c | 2 | moderate |
| 4 | old-d | 3 | complex |
| 5 | old-e | 4 | obstacle |

## Calibration Rules

- old rule
"""

ALL_NEW_EXAMPLES = """{
  "examples": [
    {"scenario": "new-a", "depth": 0, "rationale": "n0"},
    {"scenario": "new-b", "depth": 1, "rationale": "n1"},
    {"scenario": "new-c", "depth": 2, "rationale": "n2"},
    {"scenario": "new-d", "depth": 3, "rationale": "n3"},
    {"scenario": "new-e", "depth": 4, "rationale": "n4"}
  ],
  "rules": ["new rule", "BIAS RULE: praise alone does not raise depth"],
  "source_model": "self-report"
}"""


class TestTriageCalibrator:
    def test_init_defaults(self, tmp_path: Path) -> None:
        cal = TriageCalibrator(
            router=MagicMock(), db=MagicMock(), calibration_path=tmp_path / "cal.md"
        )
        assert cal is not None

    @pytest.mark.asyncio
    async def test_successful_calibration(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        assert isinstance(result, CalibrationRules)
        assert len(result.examples) >= 5
        assert len(result.rules) >= 1
        assert cal_path.exists()

    @pytest.mark.asyncio
    async def test_validation_rejects_too_few_examples(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(TOO_FEW_EXAMPLES)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is None
        assert not cal_path.exists()

    @pytest.mark.asyncio
    async def test_injects_canonical_bias_rule_when_missing(self, tmp_path: Path) -> None:
        """Enforcement of A (inject, not reject): a regen with full depth coverage but
        no 'BIAS RULE:' entry still SUCCEEDS (adaptation lands) and has the canonical
        bias rule injected, so the principle is always present in the written file."""
        from genesis.learning.triage.calibration import _CANONICAL_BIAS_RULE

        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(MISSING_BIAS_RULE)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None  # injected, not rejected
        assert _CANONICAL_BIAS_RULE in result.rules
        assert cal_path.exists()
        assert "BIAS RULE" in cal_path.read_text()

    @pytest.mark.asyncio
    async def test_keeps_model_provided_bias_rule(self, tmp_path: Path) -> None:
        """If the model already supplied a BIAS RULE, keep exactly it (no duplicate
        canonical injection)."""
        from genesis.learning.triage.calibration import _CANONICAL_BIAS_RULE

        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)  # already contains a BIAS RULE
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        bias_rules = [
            r for r in result.rules if r.strip().lower().startswith("bias rule")
        ]
        assert len(bias_rules) == 1  # the model's, not duplicated
        # NOTE: VALID_LLM_OUTPUT's BIAS RULE text is intentionally distinct from
        # _CANONICAL_BIAS_RULE — keep them different so this guards "model rule kept".
        assert _CANONICAL_BIAS_RULE not in result.rules

    @pytest.mark.asyncio
    async def test_non_list_rules_returns_none(self, tmp_path: Path) -> None:
        """Defensive: a JSON-valid response with non-list rules (e.g. null) must fail
        gracefully (return None, keep the current file) rather than raise into the
        daily job."""
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(NULL_RULES)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is None
        assert not cal_path.exists()

    @pytest.mark.asyncio
    async def test_router_failure_returns_none(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router("", success=False)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is None

    @pytest.mark.asyncio
    async def test_no_observations_returns_none(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is None

    @pytest.mark.asyncio
    async def test_no_observations_emits_skipped_event(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus,
        )
        result = await cal.run_daily_calibration()

        assert result is None
        event_bus.emit.assert_called_once()
        call_kwargs = event_bus.emit.call_args
        assert call_kwargs.kwargs["event_type"] == "calibration.skipped"

    @pytest.mark.asyncio
    async def test_atomic_write(self, tmp_path: Path) -> None:
        """File should exist only after successful calibration, not during."""
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        assert cal_path.exists()
        content = cal_path.read_text()
        assert "trivial" in content

    @pytest.mark.asyncio
    async def test_malformed_json_returns_none(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router("not valid json {{{")
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is None

    @pytest.mark.asyncio
    async def test_event_bus_emits_on_success(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus
        )
        await cal.run_daily_calibration()
        event_bus.emit.assert_called_once()
        call_kwargs = event_bus.emit.call_args
        assert call_kwargs[1].get("event_type", call_kwargs[0][2] if len(call_kwargs[0]) > 2 else "") == "calibration.completed"

    @pytest.mark.asyncio
    async def test_event_bus_emits_on_failure(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router("", success=False)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus
        )
        await cal.run_daily_calibration()
        event_bus.emit.assert_called_once()
        call_kwargs = event_bus.emit.call_args
        assert call_kwargs[1].get("event_type", call_kwargs[0][2] if len(call_kwargs[0]) > 2 else "") == "calibration.failed"

    @pytest.mark.asyncio
    async def test_json_with_markdown_fences_parses(self, tmp_path: Path) -> None:
        """LLMs often wrap JSON in ```json fences — calibrator should handle this."""
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT_FENCED)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        assert isinstance(result, CalibrationRules)
        assert len(result.examples) == 5
        assert cal_path.exists()


def test_calibration_prompt_enforces_bias_correction() -> None:
    """A (bias-aware regen): the regeneration prompt must carry the bias-correction
    directive so the daily loop produces examples that REINFORCE the classifier's
    hardcoded bias rule (praise != depth) rather than drifting to positive-valence
    inflation. The classifier hardcodes the rule regardless; this keeps the few-shot
    examples consistent with it."""
    from genesis.learning.triage.calibration import _CALIBRATION_PROMPT

    prompt = _CALIBRATION_PROMPT.lower()
    assert "bias correction" in prompt
    assert "praise" in prompt
    assert "frustration" in prompt or "correction" in prompt
    assert "bias rule" in prompt


def test_example_seed_is_bias_aware() -> None:
    """B (seed refresh): the committed .example seed — used by bootstrap.sh on fresh
    installs and any re-seed — must carry the curated BIAS RULE, not a stale generic
    snapshot. Guards against regression to a bias-blind seed."""
    from genesis.learning.triage.calibration import _DEFAULT_CALIBRATION_PATH

    seed = _DEFAULT_CALIBRATION_PATH.with_name(
        _DEFAULT_CALIBRATION_PATH.name + ".example"
    )
    assert seed.exists(), f"calibration seed missing: {seed}"
    text = seed.read_text()
    assert "BIAS RULE" in text
    assert "praise" in text.lower()


class TestTriageCalibrationMeasurement:
    """The daily run must measure a candidate before applying it."""

    @pytest.mark.asyncio
    async def test_records_routed_provider_not_self_report(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT, provider_used="groq")
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        assert result.source_model == "groq"
        assert "by groq" in cal_path.read_text()

    @pytest.mark.asyncio
    async def test_falls_back_to_self_report_when_provider_unknown(
        self, tmp_path: Path
    ) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        assert result.source_model == "test-model"

    @pytest.mark.asyncio
    async def test_caps_changed_examples(self, tmp_path: Path) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal_path.write_text(OLD_CALIBRATION)
        router = _make_router(ALL_NEW_EXAMPLES)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        result = await cal.run_daily_calibration()

        assert result is not None
        scenarios = [ex["scenario"] for ex in result.examples]
        # At most a few examples changed; the rest of the old set survives.
        assert sum(1 for s in scenarios if s.startswith("new-")) == 3
        for old in ("old-a", "old-b", "old-c", "old-d", "old-e"):
            assert old in scenarios

    @pytest.mark.asyncio
    async def test_accepts_and_logs_flip_rate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """E2E: one daily run logged with the flip rate and an accept decision."""
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal_path.write_text(OLD_CALIBRATION)
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus
        )

        async def _flip(_old: str, _new: str) -> float:
            return 0.1

        monkeypatch.setattr(cal, "_replay_flip_rate", _flip)
        result = await cal.run_daily_calibration()

        assert result is not None
        event_bus.emit.assert_called_once()
        kwargs = event_bus.emit.call_args.kwargs
        assert kwargs["event_type"] == "calibration.completed"
        assert kwargs["flip_rate"] == 0.1
        assert kwargs["decision"] == "accept"

    @pytest.mark.asyncio
    async def test_rejects_high_flip_rate_without_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal_path.write_text(OLD_CALIBRATION)
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus
        )

        async def _flip(_old: str, _new: str) -> float:
            return 0.9

        monkeypatch.setattr(cal, "_replay_flip_rate", _flip)
        result = await cal.run_daily_calibration()

        assert result is None
        assert cal_path.read_text() == OLD_CALIBRATION
        kwargs = event_bus.emit.call_args.kwargs
        assert kwargs["event_type"] == "calibration.rejected"
        assert kwargs["decision"] == "reject"

    @pytest.mark.asyncio
    async def test_rejects_labelled_score_below_best_minus_band(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal_path.write_text(OLD_CALIBRATION)
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus
        )
        cal._save_state({"best_score": 1.0})

        async def _flip(_old: str, _new: str) -> float:
            return 0.0

        async def _cases() -> list[tuple[str, int]]:
            return [("some input", 2)]

        async def _score(_text: str, _cases_arg: list[tuple[str, int]]) -> float:
            return 0.2

        monkeypatch.setattr(cal, "_replay_flip_rate", _flip)
        monkeypatch.setattr(cal, "_query_labelled_cases", _cases)
        monkeypatch.setattr(cal, "_score_labelled_cases", _score)
        result = await cal.run_daily_calibration()

        assert result is None
        assert cal_path.read_text() == OLD_CALIBRATION
        kwargs = event_bus.emit.call_args.kwargs
        assert kwargs["event_type"] == "calibration.rejected"
        assert kwargs["labelled_score"] == 0.2
        assert kwargs["best_score"] == 1.0

    @pytest.mark.asyncio
    async def test_accept_updates_best_score(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal_path.write_text(OLD_CALIBRATION)
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=cal_path)
        cal._save_state({"best_score": 0.5})

        async def _flip(_old: str, _new: str) -> float:
            return 0.0

        async def _cases() -> list[tuple[str, int]]:
            return [("some input", 2)]

        async def _score(_text: str, _cases_arg: list[tuple[str, int]]) -> float:
            return 0.9

        monkeypatch.setattr(cal, "_replay_flip_rate", _flip)
        monkeypatch.setattr(cal, "_query_labelled_cases", _cases)
        monkeypatch.setattr(cal, "_score_labelled_cases", _score)
        result = await cal.run_daily_calibration()

        assert result is not None
        assert cal._best_score() == 0.9

    @pytest.mark.asyncio
    async def test_labelled_cases_require_input_and_expected_depth(self) -> None:
        import json

        cursor = AsyncMock()
        cursor.fetchall = AsyncMock(return_value=[
            (json.dumps({"triage_input": "x", "expected_depth": 3}),),
            ("not json",),
            (json.dumps({"triage_input": "y"}),),
            (json.dumps({"triage_input": "z", "corrected_depth": 1}),),
        ])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=cursor)
        cal = TriageCalibrator(router=MagicMock(), db=db, calibration_path=Path("/tmp/x.md"))

        cases = await cal._query_labelled_cases()

        assert cases == [("x", 3), ("z", 1)]

    def test_parses_examples_back_out_of_rendered_file(self) -> None:
        cal = TriageCalibrator(
            router=MagicMock(), db=MagicMock(), calibration_path=Path("/tmp/x.md")
        )
        examples = cal._parse_calibration_examples(OLD_CALIBRATION)

        assert [ex["scenario"] for ex in examples] == [
            "old-a", "old-b", "old-c", "old-d", "old-e",
        ]
        assert [ex["depth"] for ex in examples] == [0, 1, 2, 3, 4]


NEW_MARKED_OUTPUT = """{
  "examples": [
    {"scenario": "a", "depth": 0, "rationale": "trivial"},
    {"scenario": "b", "depth": 1, "rationale": "simple"},
    {"scenario": "c", "depth": 2, "rationale": "moderate"},
    {"scenario": "d", "depth": 3, "rationale": "complex"},
    {"scenario": "e", "depth": 4, "rationale": "obstacle"}
  ],
  "rules": ["NEW-MARK", "BIAS RULE: praise alone does not raise depth"],
  "source_model": "test-model"
}"""


class TestTriageCalibrationReplay:
    """Label-free replay compares the old and the new calibration on real inputs."""

    @pytest.mark.asyncio
    async def test_flip_rate_counts_depth_changes(self) -> None:
        async def _route_call(site: str, messages: list[dict]):
            if site == "30_triage_calibration":
                return FakeRoutingResult(content=NEW_MARKED_OUTPUT)
            prompt = messages[0]["content"]
            depth = 1 if "OLD-MARK" in prompt else 3
            return FakeRoutingResult(content=f'{{"depth": {depth}, "rationale": "r"}}')

        router = MagicMock()
        router.route_call = _route_call
        db = _make_db_with_observations([
            {"content": "first input", "created_at": "2026-03-09T00:00:00"},
            {"content": "second input", "created_at": "2026-03-08T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=Path("/tmp/x.md"))

        flip_rate = await cal._replay_flip_rate("OLD-MARK", "NEW-MARK")

        assert flip_rate == 1.0

    @pytest.mark.asyncio
    async def test_flip_rate_none_without_old_calibration(self) -> None:
        cal = TriageCalibrator(
            router=MagicMock(), db=MagicMock(), calibration_path=Path("/tmp/x.md")
        )

        assert await cal._replay_flip_rate("", "NEW-MARK") is None

    @pytest.mark.asyncio
    async def test_router_failures_are_not_counted_as_stable(self) -> None:
        async def _route_call(_site: str, _messages: list[dict]):
            return FakeRoutingResult(success=False, content="")

        router = MagicMock()
        router.route_call = _route_call
        db = _make_db_with_observations([
            {"content": "first input", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=Path("/tmp/x.md"))

        assert await cal._replay_flip_rate("OLD-MARK", "NEW-MARK") is None


class TestCalibrationStateLocation:
    """Default calibration state must live outside the deployable source tree."""

    def test_default_state_path_outside_source_tree(self) -> None:
        from genesis.learning.triage.calibration import _DEFAULT_CALIBRATION_PATH

        cal = TriageCalibrator(router=MagicMock(), db=MagicMock())

        assert cal._state_path().name == "triage_calibration_state.json"
        assert _DEFAULT_CALIBRATION_PATH.parent not in cal._state_path().parents

    def test_explicit_calibration_path_keeps_adjacent_sidecar(
        self, tmp_path: Path
    ) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal = TriageCalibrator(
            router=MagicMock(), db=MagicMock(), calibration_path=cal_path
        )

        assert cal._state_path() == tmp_path / "TRIAGE_CALIBRATION.md.state.json"


class TestCalibrationRoundTrip:
    """Rendered examples must survive a render -> parse round-trip unchanged."""

    def test_pipes_and_newlines_round_trip(self) -> None:
        from datetime import UTC, datetime

        from genesis.learning.triage.calibration import TriageCalibrator

        examples = [
            {"scenario": "choices 0 | 1 | 2\nsecond line", "depth": 4,
             "rationale": "pipes | and \\ backslash\nand newline"},
            {"scenario": "b", "depth": 1, "rationale": "simple"},
            {"scenario": "c", "depth": 2, "rationale": "moderate"},
            {"scenario": "d", "depth": 3, "rationale": "complex"},
            {"scenario": "e", "depth": 0, "rationale": "trivial"},
        ]
        rules = CalibrationRules(
            examples=examples,
            rules=["rule"],
            generated_at=datetime.now(UTC),
            source_model="test",
        )
        cal = TriageCalibrator(
            router=MagicMock(), db=MagicMock(), calibration_path=Path("/tmp/x.md")
        )

        parsed = cal._parse_calibration_examples(cal._render_calibration(rules))

        assert parsed == examples


class TestCalibrationBootstrapAndFailures:
    """Labelled-baseline bootstrap, parse-failure exclusion, replay pagination."""

    @pytest.mark.asyncio
    async def test_first_labelled_run_scores_current_before_replacing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cal_path = tmp_path / "TRIAGE_CALIBRATION.md"
        cal_path.write_text(OLD_CALIBRATION)
        router = _make_router(VALID_LLM_OUTPUT)
        db = _make_db_with_observations([
            {"content": "triage depth=2", "created_at": "2026-03-09T00:00:00"},
        ])
        event_bus = AsyncMock()
        cal = TriageCalibrator(
            router=router, db=db, calibration_path=cal_path, event_bus=event_bus,
        )
        scored_texts: list[str] = []

        async def _flip(_old: str, _new: str) -> float:
            return 0.0

        async def _cases() -> list[tuple[str, int]]:
            return [("some input", 2)]

        async def _score(text: str, _cases_arg: list[tuple[str, int]]) -> float:
            scored_texts.append(text)
            # The CURRENT calibration is perfect; the candidate scores 0.
            return 1.0 if text == OLD_CALIBRATION else 0.0

        monkeypatch.setattr(cal, "_replay_flip_rate", _flip)
        monkeypatch.setattr(cal, "_query_labelled_cases", _cases)
        monkeypatch.setattr(cal, "_score_labelled_cases", _score)

        result = await cal.run_daily_calibration()

        assert result is None
        assert cal_path.read_text() == OLD_CALIBRATION
        assert OLD_CALIBRATION in scored_texts
        kwargs = event_bus.emit.call_args.kwargs
        assert kwargs["event_type"] == "calibration.rejected"
        assert kwargs["best_score"] == 1.0
        assert cal._best_score() == 1.0

    @pytest.mark.asyncio
    async def test_parse_failures_excluded_from_replay(self) -> None:
        async def _route_call(site: str, _messages: list[dict]):
            if site == "29_retrospective_triage":
                return FakeRoutingResult(content="not json at all")
            return FakeRoutingResult(content=NEW_MARKED_OUTPUT)

        router = MagicMock()
        router.route_call = _route_call
        db = _make_db_with_observations([
            {"content": "first input", "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=Path("/tmp/x.md"))

        # Both calibrations "answer" QUICK_NOTE via the parse fallback: that
        # is no comparable measurement, not a stable 0.0 flip rate.
        assert await cal._replay_flip_rate("OLD-MARK", "NEW-MARK") is None

    @pytest.mark.asyncio
    async def test_parse_failures_excluded_from_labelled_scoring(self) -> None:
        responses = iter([
            '{"depth": 2, "rationale": "ok"}',
            "not json",
        ])

        async def _route_call(_site: str, _messages: list[dict]):
            return FakeRoutingResult(content=next(responses))

        router = MagicMock()
        router.route_call = _route_call
        cal = TriageCalibrator(router=router, db=MagicMock(), calibration_path=Path("/tmp/x.md"))

        # The parse failure must not be scored (it would wrongly count the
        # depth-1 fallback as correct); only the valid case is scored.
        assert await cal._score_labelled_cases("X", [("a", 2), ("b", 1)]) == 1.0

    @pytest.mark.asyncio
    async def test_all_parse_failures_score_none_not_perfect(self) -> None:
        async def _route_call(_site: str, _messages: list[dict]):
            return FakeRoutingResult(content="not json")

        router = MagicMock()
        router.route_call = _route_call
        cal = TriageCalibrator(router=router, db=MagicMock(), calibration_path=Path("/tmp/x.md"))

        assert await cal._score_labelled_cases("X", [("a", 1), ("b", 1)]) is None

    @pytest.mark.asyncio
    async def test_labelled_limit_applies_after_filtering(self) -> None:
        import json

        def _cursor(rows: list[tuple[str]]):
            cursor = AsyncMock()
            cursor.fetchall = AsyncMock(return_value=rows)
            return cursor

        unlabelled = [(json.dumps({"cycle_id": "c1"}),)] * 50
        valid = [(json.dumps({"triage_input": "corrected", "expected_depth": 2}),)]
        db = AsyncMock()
        db.execute = AsyncMock(side_effect=[_cursor(unlabelled), _cursor(valid)])
        cal = TriageCalibrator(router=MagicMock(), db=db, calibration_path=Path("/tmp/x.md"))

        # A full first page of unlabelled metadata rows must not crowd the
        # valid correction out of the labelled budget.
        assert await cal._query_labelled_cases() == [("corrected", 2)]

    @pytest.mark.asyncio
    async def test_replay_uses_original_interaction_not_rationale(self) -> None:
        import json

        prompts: list[str] = []

        async def _route_call(site: str, messages: list[dict]):
            if site == "30_triage_calibration":
                return FakeRoutingResult(content=NEW_MARKED_OUTPUT)
            prompt = messages[0]["content"]
            prompts.append(prompt)
            depth = 1 if "OLD-MARK" in prompt else 3
            return FakeRoutingResult(content=f'{{"depth": {depth}, "rationale": "r"}}')

        router = MagicMock()
        router.route_call = _route_call
        original = json.dumps({
            "session_id": "s1",
            "channel": "terminal",
            "user_text": "ORIGINAL-USER-TEXT",
            "response_text": "ORIGINAL-RESPONSE-TEXT",
            "tool_calls": ["Bash"],
        })
        db = _make_db_with_observations([
            {"content": original, "created_at": "2026-03-09T00:00:00"},
        ])
        cal = TriageCalibrator(router=router, db=db, calibration_path=Path("/tmp/x.md"))

        flip_rate = await cal._replay_flip_rate("OLD-MARK", "NEW-MARK")

        assert flip_rate == 1.0
        assert prompts
        assert all("ORIGINAL-USER-TEXT" in prompt for prompt in prompts)
        assert all("ORIGINAL-RESPONSE-TEXT" in prompt for prompt in prompts)
