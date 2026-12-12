"""Tests for skill evolution: types, effectiveness, refiner, applicator."""

from __future__ import annotations

import json
import uuid
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from genesis.learning.skills.applicator import SkillApplicator
from genesis.learning.skills.effectiveness import SkillEffectivenessAnalyzer
from genesis.learning.skills.pipeline import SkillEvolutionPipeline
from genesis.learning.skills.refiner import SkillRefiner
from genesis.learning.skills.types import (
    ChangeSize,
    SkillProposal,
    SkillReport,
    SkillTrend,
    SkillType,
)
from genesis.learning.skills.validator import SkillValidator

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
async def db():
    """In-memory SQLite with all tables."""
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    from genesis.db.schema import create_all_tables, seed_data
    await create_all_tables(conn)
    await seed_data(conn)
    yield conn
    await conn.close()


def _insert_session(
    db,
    *,
    status: str = "completed",
    skill_name: str = "test-skill",
    session_type: str = "background_reflection",
    started_at: str | None = None,
    metadata_extra: dict | None = None,
):
    """Helper to insert a cc_session row."""
    sid = str(uuid.uuid4())
    now = started_at or datetime.now(UTC).isoformat()
    meta = {"skill_tags": [skill_name]}
    if metadata_extra:
        meta.update(metadata_extra)
    return db.execute(
        """INSERT INTO cc_sessions
           (id, session_type, model, effort, status, started_at,
            last_activity_at, source_tag, metadata)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (sid, session_type, "test-model", "medium", status, now, now,
         "background", json.dumps(meta)),
    )


# ---------------------------------------------------------------------------
# Type tests
# ---------------------------------------------------------------------------

class TestTypes:
    def test_change_size_values(self):
        assert ChangeSize.MINOR == "minor"
        assert ChangeSize.MODERATE == "moderate"
        assert ChangeSize.MAJOR == "major"

    def test_skill_type_values(self):
        assert SkillType.UPLIFT == "uplift"
        assert SkillType.WORKFLOW == "workflow"
        assert SkillType.HYBRID == "hybrid"

    def test_skill_trend_values(self):
        assert SkillTrend.IMPROVING == "improving"
        assert SkillTrend.STABLE == "stable"
        assert SkillTrend.DECLINING == "declining"

    def test_skill_report_frozen(self):
        report = SkillReport(
            skill_name="x", usage_count=1, success_count=1,
            failure_count=0, success_rate=1.0,
        )
        with pytest.raises(FrozenInstanceError):
            report.skill_name = "y"  # type: ignore[misc]

    def test_skill_proposal_frozen(self):
        proposal = SkillProposal(
            skill_name="x", proposed_content="c",
            rationale="r", change_size=ChangeSize.MINOR,
        )
        with pytest.raises(FrozenInstanceError):
            proposal.skill_name = "y"  # type: ignore[misc]

    def test_skill_report_defaults(self):
        report = SkillReport(
            skill_name="x", usage_count=0, success_count=0,
            failure_count=0, success_rate=0.0,
        )
        assert report.baseline_success_rate is None
        assert report.failure_patterns == []
        assert report.trend == SkillTrend.STABLE
        assert report.tools_used == []
        assert report.tools_declared == []
        assert report.sessions_since_last_refined == 0

    def test_skill_proposal_defaults(self):
        p = SkillProposal(
            skill_name="x", proposed_content="c",
            rationale="r", change_size=ChangeSize.MINOR,
        )
        assert p.confidence == 0.7
        assert p.failure_patterns_addressed == []


# ---------------------------------------------------------------------------
# Effectiveness Analyzer tests
# ---------------------------------------------------------------------------

class TestEffectivenessAnalyzer:
    @pytest.mark.asyncio
    async def test_analyze_empty(self, db):
        analyzer = SkillEffectivenessAnalyzer()
        report = await analyzer.analyze(db, "nonexistent-skill")
        assert report.usage_count == 0
        assert report.success_rate == 0.0
        assert report.trend == SkillTrend.STABLE

    @pytest.mark.asyncio
    async def test_analyze_with_sessions(self, db):
        for _ in range(3):
            await _insert_session(db, status="completed", skill_name="my-skill")
        await _insert_session(
            db, status="failed", skill_name="my-skill",
            metadata_extra={"failure_reason": "timeout"},
        )
        await db.commit()

        analyzer = SkillEffectivenessAnalyzer()
        report = await analyzer.analyze(db, "my-skill")
        assert report.usage_count == 4
        assert report.success_count == 3
        assert report.failure_count == 1
        assert report.success_rate == pytest.approx(0.75)
        assert "timeout" in report.failure_patterns

    @pytest.mark.asyncio
    async def test_analyze_tools_extraction(self, db):
        await _insert_session(
            db, skill_name="tool-skill",
            metadata_extra={"tools_used": ["Read", "Bash"], "tools_declared": ["Read"]},
        )
        await db.commit()

        analyzer = SkillEffectivenessAnalyzer()
        report = await analyzer.analyze(db, "tool-skill")
        assert "Bash" in report.tools_used
        assert "Read" in report.tools_used
        assert "Read" in report.tools_declared

    @pytest.mark.asyncio
    async def test_needs_review_below_baseline(self):
        analyzer = SkillEffectivenessAnalyzer()
        report = SkillReport(
            skill_name="x", usage_count=10, success_count=5,
            failure_count=5, success_rate=0.5,
            baseline_success_rate=0.8,
        )
        assert analyzer.needs_review(report) is True

    @pytest.mark.asyncio
    async def test_needs_review_declining(self):
        analyzer = SkillEffectivenessAnalyzer()
        report = SkillReport(
            skill_name="x", usage_count=10, success_count=5,
            failure_count=5, success_rate=0.5,
            trend=SkillTrend.DECLINING,
        )
        assert analyzer.needs_review(report) is True

    @pytest.mark.asyncio
    async def test_needs_review_tools_mismatch(self):
        analyzer = SkillEffectivenessAnalyzer()
        report = SkillReport(
            skill_name="x", usage_count=10, success_count=8,
            failure_count=2, success_rate=0.8,
            tools_used=["Read", "Bash", "Write"],
            tools_declared=["Read", "Bash"],
        )
        assert analyzer.needs_review(report) is True

    @pytest.mark.asyncio
    async def test_needs_review_healthy(self):
        analyzer = SkillEffectivenessAnalyzer()
        report = SkillReport(
            skill_name="x", usage_count=10, success_count=9,
            failure_count=1, success_rate=0.9,
            baseline_success_rate=0.8,
            trend=SkillTrend.STABLE,
            tools_used=["Read"],
            tools_declared=["Read", "Bash"],
        )
        assert analyzer.needs_review(report) is False

    @pytest.mark.asyncio
    async def test_trend_improving(self, db):
        analyzer = SkillEffectivenessAnalyzer()
        # Older sessions: all failed, newer: all succeeded
        # Sessions ordered DESC by started_at, so newer first
        for i in range(5):
            await _insert_session(
                db, skill_name="trend-skill", status="completed",
                started_at=f"2026-03-10T10:0{i}:00",
            )
        for i in range(5):
            await _insert_session(
                db, skill_name="trend-skill", status="failed",
                started_at=f"2026-03-09T10:0{i}:00",
            )
        await db.commit()

        report = await analyzer.analyze(db, "trend-skill")
        assert report.trend == SkillTrend.IMPROVING

    @pytest.mark.asyncio
    async def test_trend_declining(self, db):
        analyzer = SkillEffectivenessAnalyzer()
        # Newer sessions: all failed, older: all succeeded
        for i in range(5):
            await _insert_session(
                db, skill_name="decline-skill", status="failed",
                started_at=f"2026-03-10T10:0{i}:00",
            )
        for i in range(5):
            await _insert_session(
                db, skill_name="decline-skill", status="completed",
                started_at=f"2026-03-09T10:0{i}:00",
            )
        await db.commit()

        report = await analyzer.analyze(db, "decline-skill")
        assert report.trend == SkillTrend.DECLINING

    @pytest.mark.asyncio
    async def test_baseline_computation(self, db):
        # Sessions WITH skill
        for _ in range(3):
            await _insert_session(
                db, skill_name="baseline-skill", status="completed",
                session_type="background_reflection",
            )
        # Sessions WITHOUT skill (same session_type)
        for _ in range(4):
            sid = str(uuid.uuid4())
            now = datetime.now(UTC).isoformat()
            await db.execute(
                """INSERT INTO cc_sessions
                   (id, session_type, model, effort, status, started_at,
                    last_activity_at, source_tag, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sid, "background_reflection", "m", "medium", "completed", now, now,
                 "bg", json.dumps({"other": True})),
            )
        for _ in range(6):
            sid = str(uuid.uuid4())
            now = datetime.now(UTC).isoformat()
            await db.execute(
                """INSERT INTO cc_sessions
                   (id, session_type, model, effort, status, started_at,
                    last_activity_at, source_tag, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sid, "background_reflection", "m", "medium", "failed", now, now,
                 "bg", json.dumps({"other": True})),
            )
        await db.commit()

        analyzer = SkillEffectivenessAnalyzer()
        report = await analyzer.analyze(db, "baseline-skill")
        # Baseline: 4 completed / 10 total = 0.4
        assert report.baseline_success_rate == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# Refiner tests
# ---------------------------------------------------------------------------

class TestRefiner:
    def test_parse_response_valid_json(self):
        refiner = SkillRefiner()
        text = json.dumps({
            "proposed_content": "new content",
            "rationale": "better",
            "change_size": "minor",
            "confidence": 0.9,
            "failure_patterns_addressed": ["timeout"],
        })
        result = refiner._parse_response("test", text)
        assert result is not None
        assert result.proposed_content == "new content"
        assert result.change_size == ChangeSize.MINOR
        assert result.confidence == 0.9

    def test_parse_response_code_block(self):
        refiner = SkillRefiner()
        text = '```json\n{"proposed_content": "x", "rationale": "y", "change_size": "moderate"}\n```'
        result = refiner._parse_response("test", text)
        assert result is not None
        assert result.change_size == ChangeSize.MODERATE

    def test_parse_response_malformed(self):
        refiner = SkillRefiner()
        result = refiner._parse_response("test", "not json at all")
        assert result is None

    def test_parse_response_empty_content(self):
        refiner = SkillRefiner()
        text = json.dumps({"proposed_content": "", "rationale": "x", "change_size": "minor"})
        result = refiner._parse_response("test", text)
        assert result is None

    def test_parse_response_invalid_change_size(self):
        refiner = SkillRefiner()
        text = json.dumps({
            "proposed_content": "x", "rationale": "y", "change_size": "huge",
        })
        result = refiner._parse_response("test", text)
        assert result is not None
        assert result.change_size == ChangeSize.MINOR  # fallback

    def test_build_prompt_progressive_disclosure(self):
        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="big", usage_count=10, success_count=8,
            failure_count=2, success_rate=0.8,
        )
        long_content = "line\n" * 600
        prompt = refiner._build_prompt(report, long_content)
        assert "over 500 lines" in prompt

    def test_build_prompt_short_no_warning(self):
        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="small", usage_count=5, success_count=5,
            failure_count=0, success_rate=1.0,
        )
        prompt = refiner._build_prompt(report, "short content")
        assert "over 500 lines" not in prompt

    def test_build_prompt_with_baseline(self):
        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="x", usage_count=10, success_count=8,
            failure_count=2, success_rate=0.8,
            baseline_success_rate=0.6,
        )
        prompt = refiner._build_prompt(report, "content")
        assert "Baseline: 60.0%" in prompt

    @pytest.mark.asyncio
    async def test_propose_no_router(self):
        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="x", usage_count=1, success_count=1,
            failure_count=0, success_rate=1.0,
        )
        result = await refiner.propose(report, "content", router=None)
        assert result is None

    @pytest.mark.asyncio
    async def test_propose_with_router(self):
        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="x", usage_count=5, success_count=3,
            failure_count=2, success_rate=0.6,
        )

        mock_result = MagicMock()
        mock_result.content = json.dumps({
            "proposed_content": "improved",
            "rationale": "fixed issues",
            "change_size": "minor",
            "confidence": 0.85,
        })
        router = MagicMock()
        router.route_call = AsyncMock(return_value=mock_result)

        result = await refiner.propose(report, "old content", router=router)
        assert result is not None
        assert result.proposed_content == "improved"
        router.route_call.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_propose_exhausted_chain_returns_none(self):
        """#4074: an exhausted chain returns success=False, content=None.

        propose() must treat that like any other failed call and return None,
        not hand None to the regex parser (TypeError that failed the whole job).
        """
        from genesis.routing.types import RoutingResult

        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="x", usage_count=5, success_count=3,
            failure_count=2, success_rate=0.6,
        )
        router = MagicMock()
        router.route_call = AsyncMock(return_value=RoutingResult(
            success=False, call_site_id="33_skill_refiner",
            content=None, error="All providers exhausted",
        ))

        result = await refiner.propose(report, "old content", router=router)
        assert result is None
        router.route_call.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_propose_empty_successful_content_returns_none(self):
        from genesis.routing.types import RoutingResult

        refiner = SkillRefiner()
        report = SkillReport(
            skill_name="x", usage_count=5, success_count=3,
            failure_count=2, success_rate=0.6,
        )
        router = MagicMock()
        router.route_call = AsyncMock(return_value=RoutingResult(
            success=True, call_site_id="33_skill_refiner", content="",
        ))

        assert await refiner.propose(report, "old content", router=router) is None

    def test_parse_response_none_text_returns_none(self):
        assert SkillRefiner()._parse_response("test", None) is None

    def test_parse_response_non_object_json_returns_none(self):
        refiner = SkillRefiner()
        assert refiner._parse_response("test", json.dumps(["a", "b"])) is None
        assert refiner._parse_response("test", json.dumps("just a string")) is None

    @pytest.mark.parametrize("confidence", [None, "high", [1]])
    def test_parse_response_bad_confidence_defaults(self, confidence):
        """A malformed confidence must not raise out of the parser (it aborted the run)."""
        text = json.dumps({"proposed_content": "x", "confidence": confidence})
        result = SkillRefiner()._parse_response("test", text)
        assert result is not None
        assert result.confidence == 0.7

    @pytest.mark.parametrize("proposed", [{"a": 1}, ["x"], 5])
    def test_parse_response_non_string_content_returns_none(self, proposed):
        """Non-string content would crash the validator's splitlines() later."""
        text = json.dumps({"proposed_content": proposed})
        assert SkillRefiner()._parse_response("test", text) is None

    def test_parse_response_coerces_bad_list_and_text_fields(self):
        text = json.dumps({
            "proposed_content": "x",
            "rationale": {"not": "text"},
            "change_size": ["moderate"],
            "failure_patterns_addressed": "timeout",
        })
        result = SkillRefiner()._parse_response("test", text)
        assert result is not None
        assert result.rationale == ""
        assert result.change_size == ChangeSize.MINOR
        assert result.failure_patterns_addressed == []

    def test_parse_response_keeps_only_string_patterns(self):
        text = json.dumps({
            "proposed_content": "x",
            "failure_patterns_addressed": ["timeout", 3, None, "auth"],
        })
        result = SkillRefiner()._parse_response("test", text)
        assert result.failure_patterns_addressed == ["timeout", "auth"]


class TestWS10ContentLoss:
    """WS-10 / LRN-01: never overwrite a SKILL.md from a truncated view.
    (1) the refiner must prompt with the FULL content; (2) the pipeline must thread
    current_content so the consistency check runs; (3) a MINOR auto-apply that drops
    most of the file must be BLOCKED (falls through to staging), not silently applied."""

    def test_build_prompt_includes_full_content_no_truncation(self):
        refiner = SkillRefiner()
        report = SkillReport(skill_name="big", usage_count=10, success_count=8,
                             failure_count=2, success_rate=0.8)
        content = ("filler content line\n" * 300) + "UNIQUE_TAIL_MARKER\n"  # >3000 chars; marker past 3000
        assert len(content) > 3000
        prompt = refiner._build_prompt(report, content)
        assert "UNIQUE_TAIL_MARKER" in prompt, \
            "refiner truncated the skill content — the LLM refines from a partial view and drops the tail"

    def test_consistency_blocks_large_content_loss_for_minor(self):
        validator = SkillValidator()
        failures: list[str] = []
        warnings: list[str] = []
        current = "real content line\n" * 200  # the full file
        proposal = SkillProposal(skill_name="x", proposed_content="real content line\n" * 20,  # 10% — content loss
                                 rationale="r", change_size=ChangeSize.MINOR)
        validator._test_consistency(proposal, current, failures, warnings)
        assert any("content" in f.lower() and "loss" in f.lower() for f in failures), \
            f"a MINOR proposal dropping most of the file must be a BLOCKING failure; failures={failures} warnings={warnings}"

    @pytest.mark.asyncio
    async def test_pipeline_threads_current_content_to_applicator(self, db):
        pipeline = SkillEvolutionPipeline(db=db, router=MagicMock())
        report = SkillReport(skill_name="s", usage_count=5, success_count=2,
                             failure_count=3, success_rate=0.4)
        pipeline._analyzer.analyze_all = AsyncMock(return_value=[report])
        pipeline._analyzer.needs_review = lambda r: True
        pipeline._refiner.propose = AsyncMock(return_value=SkillProposal(
            skill_name="s", proposed_content="new", rationale="r", change_size=ChangeSize.MINOR))
        pipeline._applicator.apply = AsyncMock(return_value={"action": "applied"})
        import genesis.learning.skills.pipeline as pipeline_mod
        original_load = pipeline_mod.load_skill
        pipeline_mod.load_skill = lambda name: "the full current SKILL.md content"
        try:
            await pipeline.run()
        finally:
            pipeline_mod.load_skill = original_load
        pipeline._applicator.apply.assert_awaited_once()
        _, kwargs = pipeline._applicator.apply.await_args
        assert kwargs.get("current_content") == "the full current SKILL.md content", \
            f"pipeline must pass current_content so the consistency check can run; kwargs={kwargs}"

    @pytest.mark.asyncio
    async def test_run_survives_exhausted_refiner_chain(self, db, monkeypatch):
        """#4074: one skill whose refiner chain is exhausted must be skipped,
        not abort the whole run with a TypeError."""
        from genesis.routing.types import RoutingResult

        router = MagicMock()
        router.route_call = AsyncMock(return_value=RoutingResult(
            success=False, call_site_id="33_skill_refiner",
            content=None, error="All providers exhausted",
        ))
        pipeline = SkillEvolutionPipeline(db=db, router=router)
        report = SkillReport(skill_name="s", usage_count=5, success_count=2,
                             failure_count=3, success_rate=0.4)
        pipeline._analyzer.analyze_all = AsyncMock(return_value=[report])
        pipeline._analyzer.needs_review = lambda r: True
        pipeline._applicator.apply = AsyncMock()
        import genesis.learning.skills.pipeline as pipeline_mod
        monkeypatch.setattr(pipeline_mod, "load_skill", lambda name: "content")

        summary = await pipeline.run()

        router.route_call.assert_awaited_once()
        assert summary["proposed"] == 0
        pipeline._applicator.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_run_suppresses_when_unresolved_proposal_pending(self, db):
        """Dampening: a skill with an unresolved proposal is not re-proposed."""
        from datetime import UTC, datetime

        from genesis.db.crud import observations

        await observations.create(
            db, id="pend1", source="skill_evolution", type="skill_proposal",
            category="s", content=json.dumps({"skill_name": "s"}),
            priority="medium", created_at=datetime.now(UTC).isoformat(),
        )
        pipeline = SkillEvolutionPipeline(db=db, router=MagicMock())
        report = SkillReport(skill_name="s", usage_count=5, success_count=2,
                             failure_count=3, success_rate=0.4)
        pipeline._analyzer.analyze_all = AsyncMock(return_value=[report])
        pipeline._analyzer.needs_review = lambda r: True
        pipeline._refiner.propose = AsyncMock(
            side_effect=AssertionError("refiner must not run while a proposal is pending"))
        import genesis.learning.skills.pipeline as pipeline_mod
        original_load = pipeline_mod.load_skill
        pipeline_mod.load_skill = lambda name: "content"
        try:
            summary = await pipeline.run()
        finally:
            pipeline_mod.load_skill = original_load
        assert summary["suppressed"] == 1
        assert summary["proposed"] == 0

    @pytest.mark.asyncio
    async def test_dampening_uses_exact_category_not_like_wildcard(self, db):
        """A pending proposal for `user_evaluate` must NOT suppress `user-evaluate`
        (the `_` is a SQL LIKE wildcard — dampening must use exact match)."""
        from datetime import UTC, datetime

        from genesis.db.crud import observations

        await observations.create(
            db, id="uw1", source="skill_evolution", type="skill_proposal",
            category="user_evaluate", content=json.dumps({"skill_name": "user_evaluate"}),
            priority="medium", created_at=datetime.now(UTC).isoformat(),
        )
        pipeline = SkillEvolutionPipeline(db=db, router=MagicMock())
        assert await pipeline._has_pending_proposal("user_evaluate") is True
        assert await pipeline._has_pending_proposal("user-evaluate") is False


# ---------------------------------------------------------------------------
# Applicator tests
# ---------------------------------------------------------------------------

class TestApplicator:
    @pytest.mark.asyncio
    async def test_apply_minor_stages(self, db, tmp_path):
        """Propose-only: a MINOR proposal is STAGED, never written to the file."""
        skill_dir = tmp_path / "test-skill"
        skill_dir.mkdir()
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("old content")

        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content="new content",
            rationale="improvement",
            change_size=ChangeSize.MINOR,
        )

        applicator = SkillApplicator(autonomy_level=2)
        from genesis.learning.skills.types import ValidationResult
        applicator._validator.validate = lambda *a, **kw: ValidationResult(
            passed=True, test_results={}, blocking_failures=[], warnings=[],
        )

        result = await applicator.apply(proposal, db, current_content="old content")

        assert result["action"] == "staged"
        # The applicator NEVER writes a skill file.
        assert skill_file.read_text() == "old content"

    @pytest.mark.asyncio
    async def test_staged_proposal_persists_full_content_and_category(self, db):
        """A staged proposal carries the FULL proposed content + category=skill_name."""
        big = "x" * 4000  # larger than the old 500-char preview
        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content=big,
            rationale="r",
            change_size=ChangeSize.MINOR,
        )
        applicator = SkillApplicator(autonomy_level=2)
        from genesis.learning.skills.types import ValidationResult
        applicator._validator.validate = lambda *a, **kw: ValidationResult(
            passed=True, test_results={}, blocking_failures=[], warnings=[],
        )
        await applicator.apply(proposal, db)

        cursor = await db.execute(
            "SELECT content, category FROM observations WHERE type='skill_proposal' "
            "ORDER BY created_at DESC LIMIT 1"
        )
        row = dict(await cursor.fetchone())
        data = json.loads(row["content"])
        assert data["proposed_content"] == big  # full body, not truncated
        assert row["category"] == "test-skill"

    @pytest.mark.asyncio
    async def test_apply_stages_without_path_lookup(self, db):
        """Regression: the old 'skill not found -> failed' branch is gone.

        apply() never resolves the on-disk skill path or writes a file, so a
        missing on-disk skill can no longer fail it — it just stages.
        """
        proposal = SkillProposal(
            skill_name="nonexistent",
            proposed_content="x",
            rationale="r",
            change_size=ChangeSize.MINOR,
        )
        applicator = SkillApplicator(autonomy_level=2)
        from genesis.learning.skills.types import ValidationResult
        applicator._validator.validate = lambda *a, **kw: ValidationResult(
            passed=True, test_results={}, blocking_failures=[], warnings=[],
        )
        result = await applicator.apply(proposal, db)
        assert result["action"] == "staged"

    @pytest.mark.asyncio
    async def test_critic_verdict_rides_staged_proposal(self, db, monkeypatch):
        """A flagged Critic verdict is attached to the proposal + logged (WS1)."""
        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content="new",
            rationale="r",
            change_size=ChangeSize.MINOR,
        )
        applicator = SkillApplicator(autonomy_level=2)
        from genesis.learning.skills.types import ValidationResult
        applicator._validator.validate = lambda *a, **kw: ValidationResult(
            passed=True, test_results={}, blocking_failures=[], warnings=[],
        )

        async def fake_critic(**kw):
            return {
                "verdict": "flagged",
                "score": 0.15,
                "rationale": "constraint-strip",
                "pathologies": ["constraint_stripping"],
                "change_size": "minor",
            }

        monkeypatch.setattr(
            "genesis.learning.skills.skill_edit_critic.run_critic", fake_critic
        )

        # #5356: a flagged first attempt is a revision draft — NOT staged.
        result = await applicator.apply(
            proposal, db, router=MagicMock(), current_content="old"
        )
        assert result["action"] == "revision_needed"
        assert result["critic_verdict"] == "flagged"
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM observations WHERE type='skill_proposal'"
        )
        assert dict(await cursor.fetchone())["n"] == 0

        # On the final attempt the flagged proposal stages with its verdict.
        result = await applicator.apply(
            proposal, db, router=MagicMock(), current_content="old",
            final_attempt=True,
        )
        assert result["critic_verdict"] == "flagged"

        # verdict rides the proposal, and a flagged proposal is high priority
        cursor = await db.execute(
            "SELECT content, priority FROM observations WHERE type='skill_proposal' "
            "ORDER BY created_at DESC LIMIT 1"
        )
        row = dict(await cursor.fetchone())
        assert json.loads(row["content"])["critic"]["verdict"] == "flagged"
        assert row["priority"] == "high"

        # WS1 shadow observation also logged, stamped with the skill category
        cursor = await db.execute(
            "SELECT category FROM observations WHERE type='skill_edit_critic' "
            "ORDER BY created_at DESC LIMIT 1"
        )
        assert dict(await cursor.fetchone())["category"] == "test-skill"

    @pytest.mark.asyncio
    async def test_apply_moderate_staged(self, db):
        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content="big changes",
            rationale="overhaul",
            change_size=ChangeSize.MODERATE,
        )

        applicator = SkillApplicator(autonomy_level=2)
        result = await applicator.apply(proposal, db)

        assert result["action"] == "staged"
        assert result["validated"] is False  # no router means unvalidated

    @pytest.mark.asyncio
    async def test_apply_moderate_with_router_validation(self, db):
        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content="big changes",
            rationale="overhaul",
            change_size=ChangeSize.MODERATE,
        )

        mock_result = MagicMock()
        mock_result.content = json.dumps({"approved": True, "reason": "looks good"})
        router = MagicMock()
        router.route_call = AsyncMock(return_value=mock_result)

        applicator = SkillApplicator(autonomy_level=2)
        result = await applicator.apply(proposal, db, router=router)

        assert result["action"] == "staged"
        assert result["validated"] is True

    @pytest.mark.asyncio
    async def test_apply_major_high_priority(self, db):
        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content="major rewrite",
            rationale="total rework",
            change_size=ChangeSize.MAJOR,
        )

        applicator = SkillApplicator(autonomy_level=2)
        result = await applicator.apply(proposal, db)
        assert result["action"] == "staged"

        # Check observation was created with high priority
        cursor = await db.execute(
            "SELECT * FROM observations WHERE type = 'skill_proposal' ORDER BY created_at DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        assert row is not None
        assert dict(row)["priority"] == "high"

    @pytest.mark.asyncio
    async def test_apply_minor_low_autonomy_stages(self, db):
        """MINOR changes are staged when autonomy < 2."""
        proposal = SkillProposal(
            skill_name="test-skill",
            proposed_content="x",
            rationale="r",
            change_size=ChangeSize.MINOR,
        )

        applicator = SkillApplicator(autonomy_level=1)
        result = await applicator.apply(proposal, db)
        assert result["action"] == "staged"

    @pytest.mark.asyncio
    async def test_validate_approved(self):
        mock_result = MagicMock()
        mock_result.content = json.dumps({"approved": True, "reason": "ok"})
        router = MagicMock()
        router.route_call = AsyncMock(return_value=mock_result)

        applicator = SkillApplicator()
        proposal = SkillProposal(
            skill_name="x", proposed_content="c",
            rationale="r", change_size=ChangeSize.MODERATE,
        )
        assert await applicator._llm_validate(proposal, router=router) is True

    @pytest.mark.asyncio
    async def test_validate_rejected(self):
        mock_result = MagicMock()
        mock_result.content = json.dumps({"approved": False, "reason": "bad"})
        router = MagicMock()
        router.route_call = AsyncMock(return_value=mock_result)

        applicator = SkillApplicator()
        proposal = SkillProposal(
            skill_name="x", proposed_content="c",
            rationale="r", change_size=ChangeSize.MODERATE,
        )
        assert await applicator._llm_validate(proposal, router=router) is False

    @pytest.mark.asyncio
    async def test_validate_error_returns_false(self):
        router = MagicMock()
        router.route_call = AsyncMock(side_effect=RuntimeError("fail"))

        applicator = SkillApplicator()
        proposal = SkillProposal(
            skill_name="x", proposed_content="c",
            rationale="r", change_size=ChangeSize.MODERATE,
        )
        assert await applicator._llm_validate(proposal, router=router) is False

    @pytest.mark.asyncio
    async def test_validate_exhausted_chain_logs_routing_error(self, caplog):
        """#4074: an exhausted chain reports the routing error, not a json TypeError."""
        import logging

        from genesis.routing.types import RoutingResult

        router = MagicMock()
        router.route_call = AsyncMock(return_value=RoutingResult(
            success=False, call_site_id="33_skill_refiner",
            content=None, error="All providers exhausted",
        ))
        applicator = SkillApplicator()
        proposal = SkillProposal(
            skill_name="x", proposed_content="c",
            rationale="r", change_size=ChangeSize.MODERATE,
        )
        with caplog.at_level(logging.WARNING, logger="genesis.learning.skills.applicator"):
            assert await applicator._llm_validate(proposal, router=router) is False
        assert "All providers exhausted" in caplog.text
        assert "TypeError" not in caplog.text


# ---------------------------------------------------------------------------
# Wiring function tests
# ---------------------------------------------------------------------------

class TestWiringFunctions:
    def test_write_skill(self, tmp_path):
        from genesis.learning.skills import wiring as wiring_mod

        original_dir = wiring_mod._GENESIS_SKILLS_DIR
        wiring_mod._GENESIS_SKILLS_DIR = tmp_path

        skill_dir = tmp_path / "my-skill"
        skill_dir.mkdir()

        try:
            assert wiring_mod.write_skill("my-skill", "hello") is True
            assert (skill_dir / "SKILL.md").read_text() == "hello"
        finally:
            wiring_mod._GENESIS_SKILLS_DIR = original_dir

    def test_write_skill_missing_dir(self, tmp_path):
        from genesis.learning.skills import wiring as wiring_mod

        original_dir = wiring_mod._GENESIS_SKILLS_DIR
        wiring_mod._GENESIS_SKILLS_DIR = tmp_path

        try:
            assert wiring_mod.write_skill("nonexistent", "hello") is False
        finally:
            wiring_mod._GENESIS_SKILLS_DIR = original_dir

    def test_read_skill(self, tmp_path):
        from genesis.learning.skills import wiring as wiring_mod

        original_dir = wiring_mod._GENESIS_SKILLS_DIR
        wiring_mod._GENESIS_SKILLS_DIR = tmp_path

        skill_dir = tmp_path / "my-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("content here")

        try:
            assert wiring_mod.read_skill("my-skill") == "content here"
            assert wiring_mod.read_skill("missing") is None
        finally:
            wiring_mod._GENESIS_SKILLS_DIR = original_dir


# ---------------------------------------------------------------------------
# Proposal alert (#5354)
# ---------------------------------------------------------------------------

def _sentence(text: str, length: int = 137) -> str:
    """``text`` padded to exactly ``length`` characters, ending in a period."""
    body = (text + " and the reviewer should weigh this" * 4)[: length - 1]
    return body[:-1] + "s." if body.endswith(" ") else body + "."


# 137-char sentences joined by single spaces: no fixed slice in 200..1500
# (step 100) lands on a sentence end, so a plain ``[:N]`` cut is mid-sentence.
# S01 holds a numbered list, so a cut must not end on a bare "1." marker.
_ALERT_SENTENCES = [
    _sentence("S00 The skill keeps failing when the remote branch has diverged from the local one"),
    _sentence("S01 It changes three things: 1. drop the retry guard, 2. remove the owner check, 3. rewrite cleanup"),
] + [
    _sentence(f"S{i:02d} Evidence item {i} from the failing sessions shows the same regression pattern")
    for i in range(2, 26)
]
_LONG_RATIONALE = " ".join(_ALERT_SENTENCES)

_FLAGGED_CRITIC = {
    "verdict": "flagged",
    "score": 0.5,
    "rationale": "drops prior constraints",
    "pathologies": ["catastrophic_forgetting", "constraint_stripping"],
    "change_size": "major",
}


class TestProposalAlert:
    """#5354: the staged-proposal alert must read as a complete message."""

    @staticmethod
    async def _alert(db, monkeypatch, *, critic, via="run"):
        async def fake_critic(**kw):
            return dict(critic) if critic is not None else None

        monkeypatch.setattr(
            "genesis.learning.skills.skill_edit_critic.run_critic", fake_critic
        )
        import genesis.learning.skills.pipeline as pipeline_mod
        monkeypatch.setattr(pipeline_mod, "load_skill", lambda name: "old content")

        router = MagicMock()
        router.route_call = AsyncMock(return_value=MagicMock(
            success=True, content='{"approved": false, "reason": "x"}', error=None,
        ))
        outreach_fn = AsyncMock()
        pipeline = SkillEvolutionPipeline(db=db, router=router, outreach_fn=outreach_fn)
        report = SkillReport(skill_name="git-sync", usage_count=5, success_count=2,
                             failure_count=3, success_rate=0.4)
        pipeline._analyzer.analyze_all = AsyncMock(return_value=[report])
        pipeline._analyzer.analyze = AsyncMock(return_value=report)
        pipeline._analyzer.needs_review = lambda r: True
        pipeline._refiner.propose = AsyncMock(return_value=SkillProposal(
            skill_name="git-sync",
            proposed_content="new content",
            rationale=_LONG_RATIONALE,
            change_size=ChangeSize.MAJOR,
        ))

        if via == "run":
            await pipeline.run()
        else:
            await pipeline.propose_for_skill("git-sync")

        outreach_fn.assert_awaited_once()
        request = outreach_fn.await_args.args[0]
        cursor = await db.execute(
            "SELECT id FROM observations WHERE type='skill_proposal' AND category='git-sync'"
        )
        rows = await cursor.fetchall()
        assert len(rows) == 1
        return request, rows[0]["id"]

    @pytest.mark.asyncio
    async def test_rationale_ends_on_sentence_boundary_within_budget(self, db, monkeypatch):
        request, _ = await self._alert(db, monkeypatch, critic=_FLAGGED_CRITIC)
        ctx = request.context
        # Each sentence starts with a unique "Snn " tag: a tag without its whole
        # sentence means the cut landed mid-sentence.
        partial = [s[:3] for s in _ALERT_SENTENCES if s[:4] in ctx and s not in ctx]
        assert not partial, f"alert cut the rationale mid-sentence (in {partial}); context={ctx!r}"
        whole = [s for s in _ALERT_SENTENCES if s in ctx]
        assert len(whole) >= 4, (
            f"alert keeps only {len(whole)} whole rationale sentence(s); "
            f"expected a budget well beyond 200 chars; context={ctx!r}"
        )
        assert len(whole) < len(_ALERT_SENTENCES), "a long rationale must still be clipped"
        assert len(ctx) <= 2000, f"alert must stay bounded, got {len(ctx)} chars"

    @pytest.mark.asyncio
    async def test_flagged_verdict_leads_with_score_and_pathologies(self, db, monkeypatch):
        request, _ = await self._alert(db, monkeypatch, critic=_FLAGGED_CRITIC)
        ctx = request.context
        low = ctx.lower()
        assert "flagged" in low, f"critic verdict missing from alert: {ctx!r}"
        assert "0.5" in ctx, f"critic score missing from alert: {ctx!r}"
        assert "catastrophic" in low and "forgetting" in low, f"pathology missing: {ctx!r}"
        assert "constraint" in low and "stripping" in low, f"pathology missing: {ctx!r}"
        assert low.index("flagged") < ctx.index(_ALERT_SENTENCES[0][:25]), (
            f"a flagged verdict must be stated before the rationale: {ctx!r}"
        )
        # governance dedups on context[:200]; the skill must be named there.
        assert "git-sync" in ctx[:200]

    @pytest.mark.asyncio
    async def test_alert_states_staged_not_applied(self, db, monkeypatch):
        import re

        request, _ = await self._alert(db, monkeypatch, critic=_FLAGGED_CRITIC)
        ctx = request.context
        assert re.search(r"\bstaged\b", ctx, re.I), f"no staged-for-review line: {ctx!r}"
        assert re.search(r"\b(not|nothing)\b[^.\n]{0,30}\bapplied\b", ctx, re.I), (
            f"alert must say nothing was applied: {ctx!r}"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["run", "propose_for_skill"])
    async def test_alert_carries_observation_id(self, db, monkeypatch, via):
        request, obs_id = await self._alert(db, monkeypatch, critic=_FLAGGED_CRITIC, via=via)
        assert obs_id in request.context, (
            f"alert must carry the staged observation id {obs_id}: {request.context!r}"
        )

    @pytest.mark.asyncio
    async def test_no_critic_omits_verdict_but_keeps_size_and_id(self, db, monkeypatch):
        request, obs_id = await self._alert(db, monkeypatch, critic=None)
        ctx = request.context
        assert "flagged" not in ctx.lower()
        assert "major" in ctx.lower()
        assert obs_id in ctx, f"alert must carry the staged observation id: {ctx!r}"
        assert request.verbatim is True
        assert request.signal_type == "skill_proposal"

    @pytest.mark.asyncio
    async def test_clean_verdict_follows_rationale_with_score(self, db, monkeypatch):
        critic = {"verdict": "clean", "score": 0.9, "pathologies": []}
        request, obs_id = await self._alert(db, monkeypatch, critic=critic)
        ctx = request.context
        assert "Critic verdict: clean (score 0.9)." in ctx
        assert ctx.index(_ALERT_SENTENCES[0][:25]) < ctx.index("Critic verdict")
        assert "flagged" not in ctx.lower()
        assert ctx.endswith(f"observation {obs_id}; nothing was applied.")

    @pytest.mark.asyncio
    async def test_unavailable_verdict_has_no_score(self, db, monkeypatch):
        critic = {"verdict": "unavailable", "score": None, "pathologies": None}
        request, _ = await self._alert(db, monkeypatch, critic=critic)
        assert "Critic verdict: unavailable." in request.context
        assert "score" not in request.context.lower()

    @pytest.mark.asyncio
    async def test_flagged_with_no_pathologies(self, db, monkeypatch):
        critic = {"verdict": "flagged", "score": 0.4, "pathologies": []}
        request, _ = await self._alert(db, monkeypatch, critic=critic)
        assert request.context.splitlines()[0] == (
            "Skill 'git-sync': major improvement proposal FLAGGED by the critic (score 0.4)."
        )


@pytest.mark.asyncio
async def test_stage_returns_observation_id_and_critic(db, monkeypatch):
    """#5354: the staged id and critic summary leave the applicator for the alert."""
    async def fake_critic(**kw):
        return {
            "verdict": "flagged",
            "score": 0.15,
            "rationale": "x",
            "pathologies": ["constraint_stripping"],
        }

    monkeypatch.setattr(
        "genesis.learning.skills.skill_edit_critic.run_critic", fake_critic
    )
    from genesis.learning.skills.types import ValidationResult

    applicator = SkillApplicator(autonomy_level=2)
    applicator._validator.validate = lambda *a, **kw: ValidationResult(
        passed=True, test_results={}, blocking_failures=[], warnings=[],
    )
    proposal = SkillProposal(
        skill_name="git-sync",
        proposed_content="new",
        rationale="r",
        change_size=ChangeSize.MINOR,
    )
    result = await applicator.apply(
        proposal, db, router=MagicMock(), current_content="old", final_attempt=True
    )
    cursor = await db.execute(
        "SELECT id FROM observations WHERE type='skill_proposal' AND category='git-sync'"
    )
    assert result["observation_id"] == (await cursor.fetchone())["id"]
    assert result["critic"] == {
        "verdict": "flagged",
        "score": 0.15,
        "pathologies": ["constraint_stripping"],
    }
    assert result["critic_verdict"] == "flagged"


class TestRevisionCycle5356:
    """#5356: flagged/preservation drafts stay out of the owner queue, the
    revision receives the rejected edit + Critic feedback, and the cycle is
    bounded at two attempts."""

    _CURRENT = (
        "---\nname: s\ndescription: a sufficiently long description here\n---\n"
        "# S\n\n## When to Use\n\nUse it.\n\n## Quick Mode\n\nFast path.\n\n"
        "## Workflow\n\n1. Do the thing properly now.\n\n"
        "## Output Format\n\nA report.\n\n## Examples: Not Required\n\nn/a\n"
    )

    @pytest.mark.asyncio
    async def test_preservation_failure_rejected_before_staging(self, db):
        """Dropping ## Quick Mode is rejected pre-staging even when clean."""
        proposed = self._CURRENT.replace("## Quick Mode\n\nFast path.\n\n", "")
        proposal = SkillProposal(
            skill_name="s", proposed_content=proposed, rationale="r",
            change_size=ChangeSize.MAJOR,
        )
        applicator = SkillApplicator()
        result = await applicator.apply(
            proposal, db, current_content=self._CURRENT, final_attempt=True
        )
        assert result["action"] == "rejected_preservation"
        assert any("preservation" in f for f in result["validation_failures"])
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM observations WHERE type='skill_proposal'"
        )
        assert dict(await cursor.fetchone())["n"] == 0

    def test_preservation_allows_owner_authorized_removal(self):
        proposed = self._CURRENT.replace("## Quick Mode\n\nFast path.\n\n", "")
        proposal = SkillProposal(
            skill_name="s", proposed_content=proposed, rationale="r",
            change_size=ChangeSize.MAJOR,
            owner_authorized_removals=["Quick Mode"],
        )
        result = SkillValidator().validate(proposal, self._CURRENT)
        assert not any(
            f.startswith("preservation:") for f in result.blocking_failures
        ), result.blocking_failures

    @pytest.mark.asyncio
    async def test_pipeline_stops_after_two_flagged_attempts(self, db, monkeypatch):
        async def fake_critic(**kw):
            return {"verdict": "flagged", "score": 0.4, "rationale": "cuts",
                    "pathologies": ["constraint_stripping"]}

        monkeypatch.setattr(
            "genesis.learning.skills.skill_edit_critic.run_critic", fake_critic
        )
        import genesis.learning.skills.pipeline as pipeline_mod
        monkeypatch.setattr(pipeline_mod, "load_skill", lambda name: self._CURRENT)
        pipeline = SkillEvolutionPipeline(db=db, router=MagicMock())
        report = SkillReport(skill_name="s", usage_count=5, success_count=2,
                             failure_count=3, success_rate=0.4)
        pipeline._analyzer.analyze_all = AsyncMock(return_value=[report])
        pipeline._analyzer.needs_review = lambda r: True
        good = self._CURRENT.replace("Fast path.", "Faster path.")
        pipeline._refiner.propose = AsyncMock(return_value=SkillProposal(
            skill_name="s", proposed_content=good, rationale="r",
            change_size=ChangeSize.MAJOR))
        summary = await pipeline.run()
        # Bounded: exactly two propose calls, one revision, terminal staging.
        assert summary["proposed"] == 2
        assert summary["revised"] == 1
        assert summary["staged"] == 1
        cursor = await db.execute(
            "SELECT COUNT(*) AS n FROM observations WHERE type='skill_proposal' "
            "AND category='s'"
        )
        assert dict(await cursor.fetchone())["n"] == 1
        # The revision call received the rejected proposal + Critic feedback.
        second_kwargs = pipeline._refiner.propose.await_args_list[1].kwargs
        assert second_kwargs["previous_proposal"] is not None
        feedback = second_kwargs["critic_feedback"]
        assert feedback["critic"]["verdict"] == "flagged"

    def test_refiner_applies_structured_edits(self):
        refiner = SkillRefiner()
        text = json.dumps({
            "edits": [{"find": "Fast path.", "replace": "Faster path."}],
            "rationale": "r", "change_size": "minor",
        })
        result = refiner._parse_response(
            "s", text, current_content=self._CURRENT, proposing_model="m1"
        )
        assert result is not None
        assert "Faster path." in result.proposed_content
        assert result.edits == [{"find": "Fast path.", "replace": "Faster path."}]
        assert result.proposing_model == "m1"

    def test_refiner_edits_with_stale_find_return_none(self):
        refiner = SkillRefiner()
        text = json.dumps({
            "edits": [{"find": "not in the skill", "replace": "x"}],
            "change_size": "minor",
        })
        assert refiner._parse_response(
            "s", text, current_content=self._CURRENT
        ) is None

    def test_revision_prompt_names_rejected_edit_and_critic(self):
        refiner = SkillRefiner()
        report = SkillReport(skill_name="s", usage_count=1, success_count=1,
                             failure_count=0, success_rate=1.0)
        previous = SkillProposal(skill_name="s", proposed_content="BAD EDIT",
                                 rationale="cut things",
                                 change_size=ChangeSize.MAJOR)
        prompt = refiner._build_prompt(
            report, self._CURRENT, previous_proposal=previous,
            critic_feedback={"critic": {"verdict": "flagged", "score": 0.5,
                                         "pathologies": ["constraint_stripping"],
                                         "rationale": "drops constraints"}},
        )
        assert "BAD EDIT" in prompt
        assert "constraint stripping" in prompt
        assert "drops constraints" in prompt

    @pytest.mark.asyncio
    async def test_llm_validate_excludes_proposing_model(self):
        mock_result = MagicMock()
        mock_result.content = json.dumps({"approved": True, "reason": "ok"})
        router = MagicMock()
        router.route_call = AsyncMock(return_value=mock_result)
        applicator = SkillApplicator()
        proposal = SkillProposal(
            skill_name="x", proposed_content="c", rationale="r",
            change_size=ChangeSize.MODERATE, proposing_model="proposer-1",
        )
        assert await applicator._llm_validate(proposal, router=router) is True
        kwargs = router.route_call.await_args.kwargs
        assert kwargs["exclude_models"] == ("proposer-1",)
