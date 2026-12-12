"""Skill evolution types — effectiveness analysis, proposals, application."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class ChangeSize(StrEnum):
    MINOR = "minor"
    MODERATE = "moderate"
    MAJOR = "major"


class SkillType(StrEnum):
    UPLIFT = "uplift"
    WORKFLOW = "workflow"
    HYBRID = "hybrid"


class SkillTrend(StrEnum):
    IMPROVING = "improving"
    STABLE = "stable"
    DECLINING = "declining"


@dataclass(frozen=True)
class SkillReport:
    skill_name: str
    usage_count: int
    success_count: int
    failure_count: int
    success_rate: float
    baseline_success_rate: float | None = None
    failure_patterns: list[str] = field(default_factory=list)
    trend: SkillTrend = SkillTrend.STABLE
    tools_used: list[str] = field(default_factory=list)
    tools_declared: list[str] = field(default_factory=list)
    sessions_since_last_refined: int = 0


@dataclass(frozen=True)
class SkillProposal:
    skill_name: str
    proposed_content: str
    rationale: str
    change_size: ChangeSize
    confidence: float = 0.7
    failure_patterns_addressed: list[str] = field(default_factory=list)
    # Why this refinement was triggered (SkillReport signals: trend, usage,
    # success rate, failure patterns). Recorded in the cognitive-mod ledger.
    provenance_trace: str | None = None
    # Model that produced this proposal (routing ``model_id``). The apply
    # recommendation must exclude it — a model must not approve its own edit.
    proposing_model: str | None = None
    # Structured find/replace edits the refiner returned instead of a whole
    # replacement file (#5356). Empty when the model returned full content.
    edits: list[dict] = field(default_factory=list)
    # Section headings the owner explicitly authorized removing. The
    # preservation check (#5356) still blocks every other dropped section.
    owner_authorized_removals: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ValidationResult:
    """Result of structural validation of a skill proposal."""

    passed: bool
    test_results: dict[str, str] = field(default_factory=dict)  # test_name → detail
    blocking_failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
