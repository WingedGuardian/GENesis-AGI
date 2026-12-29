"""Tests for genesis.autonomy.executor.resources."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from genesis.autonomy.executor.resources import (
    RequiredSkillUnavailableError,
    _extract_keywords,
    _load_skill_catalog,
    gather_resource_inventory,
    load_step_resources,
)

# ---------------------------------------------------------------------------
# Keyword extraction
# ---------------------------------------------------------------------------


class TestExtractKeywords:
    def test_extracts_words(self) -> None:
        kw = _extract_keywords("Build a REST API endpoint for user auth")
        assert "build" in kw
        assert "rest" in kw
        assert "endpoint" in kw
        # Stop words excluded
        assert "a" not in kw
        assert "for" not in kw

    def test_respects_max(self) -> None:
        kw = _extract_keywords("a b c d e f g h i j k l m n o " * 3, max_keywords=5)
        assert len(kw) <= 5

    def test_empty_input(self) -> None:
        kw = _extract_keywords("")
        assert kw == []

    def test_deduplicates(self) -> None:
        kw = _extract_keywords("build build build endpoint endpoint")
        assert kw.count("build") == 1
        assert kw.count("endpoint") == 1


# ---------------------------------------------------------------------------
# Skill catalog loading
# ---------------------------------------------------------------------------


class TestLoadSkillCatalog:
    def test_missing_catalog_returns_none(self) -> None:
        with patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            Path("/nonexistent/path.json"),
        ):
            assert _load_skill_catalog() is None

    def test_valid_catalog(self, tmp_path: Path) -> None:
        catalog = {
            "tier1": [{"name": "dev", "description": "Development", "tier": 1}],
            "tier2": [{"name": "research", "description": "Deep research", "tier": 2}],
        }
        catalog_file = tmp_path / "skill_catalog.json"
        catalog_file.write_text(json.dumps(catalog))

        with patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            catalog_file,
        ):
            result = _load_skill_catalog()
            assert result is not None
            assert "dev" in result
            assert "research" in result
            assert "[T1]" in result
            assert "[T2]" in result

    def test_empty_catalog(self, tmp_path: Path) -> None:
        catalog_file = tmp_path / "skill_catalog.json"
        catalog_file.write_text(json.dumps({"tier1": [], "tier2": []}))

        with patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            catalog_file,
        ):
            assert _load_skill_catalog() is None


# ---------------------------------------------------------------------------
# Full inventory gathering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestGatherResourceInventory:
    async def test_all_sources_missing(self) -> None:
        """With no DB, no retriever, no catalog — still returns MCP section."""
        with patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            Path("/nonexistent"),
        ):
            result = await gather_resource_inventory(None, None, None, "test task")
        # Should at least have MCP tool categories
        assert "MCP Tool Categories" in result

    async def test_with_procedures(self) -> None:
        """Procedures are included when DB is available."""
        @dataclass
        class FakeMatch:
            procedure_id: str = "p-1"
            task_type: str = "api-endpoint"
            confidence: float = 0.8
            success_count: int = 5
            failure_count: int = 1
            failure_modes: list = field(default_factory=list)
            workarounds: list = field(default_factory=list)
            steps: list = field(default_factory=lambda: ["step 1", "step 2"])
            principle: str = "Build REST endpoints"
            activation_tier: str = "LIBRARY"
            tool_trigger: list | None = None

        with patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            Path("/nonexistent"),
        ), patch(
            "genesis.learning.procedural.matcher.find_relevant",
            AsyncMock(return_value=[FakeMatch()]),
        ):
            result = await gather_resource_inventory(
                AsyncMock(), None, None, "build an API endpoint",
            )
        assert "api-endpoint" in result
        assert "80%" in result
        assert "Relevant Procedures" in result

    async def test_with_past_executions(self) -> None:
        """Past executions are included when retriever is available."""
        @dataclass
        class FakeResult:
            content: str = "Task execution: built API, succeeded"
            payload: dict = field(default_factory=lambda: {"source": "task_executor"})

        retriever = AsyncMock()
        retriever.recall = AsyncMock(return_value=[FakeResult()])

        with patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            Path("/nonexistent"),
        ):
            result = await gather_resource_inventory(
                None, None, retriever, "build an API",
            )
        assert "Past Task Executions" in result
        assert "built API" in result


# ---------------------------------------------------------------------------
# Step resource loading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestLoadStepResources:
    async def test_no_resources_assigned(self) -> None:
        step = {"idx": 0, "type": "code", "description": "write code"}
        result = await load_step_resources(None, step)
        assert result is None

    async def test_empty_lists(self) -> None:
        step = {"idx": 0, "skills": [], "procedures": []}
        result = await load_step_resources(None, step)
        assert result is None

    async def test_skill_loaded(self, tmp_path: Path) -> None:
        """Skills are loaded from SKILL.md when assigned."""
        skill_dir = tmp_path / "dev"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("# Research Skill\nDo research.")

        catalog = {
            "tier1": [],
            "tier2": [{"name": "dev", "description": "Development", "tier": 2, "path": ""}],
        }

        with patch(
            "genesis.autonomy.executor.resources._find_skill_path",
            return_value=skill_dir,
        ), patch(
            "genesis.autonomy.executor.resources._skill_catalog_cache",
            catalog,
        ):
            step = {"idx": 0, "skills": ["dev"]}
            result = await load_step_resources(None, step)
            assert result is not None
            assert "Research Skill" in result
            assert "Do research" in result

    async def test_truncated_fallback_reports_selected_source_file(
        self, tmp_path: Path,
    ) -> None:
        skill_dir = tmp_path / "fallback"
        skill_dir.mkdir()
        readme = skill_dir / "README.md"
        readme.write_text("x" * 2001, encoding="utf-8")

        with patch(
            "genesis.autonomy.executor.resources._find_skill_path",
            return_value=skill_dir,
        ):
            result = await load_step_resources(None, {"skills": ["fallback"]})

        assert result is not None
        assert f"complete skill source: {readme}" in result

    async def test_delegated_skill_method_is_injected_for_toolless_dispatch(
        self, tmp_path: Path,
    ) -> None:
        research_dir = tmp_path / "research"
        research_dir.mkdir()
        (research_dir / "SKILL.md").write_text(
            "---\nname: research\n---\n# Research\nPreserve the structured output.",
            encoding="utf-8",
        )
        web_dir = tmp_path / "web-research"
        web_dir.mkdir()
        (web_dir / "SKILL.md").write_text(
            "# Web Research\nEvidence standard\nDeliver with citations.",
            encoding="utf-8",
        )

        with (
            patch(
                "genesis.autonomy.executor.resources._REQUIRED_STEP_SKILL_FILES",
                {
                    "research": research_dir / "SKILL.md",
                    "web-research": web_dir / "SKILL.md",
                },
            ),
        ):
            result = await load_step_resources(None, {"skills": ["research"]})

        assert result is not None
        assert "Preserve the structured output" in result
        assert "### Delegated method: web-research" in result
        assert "Evidence standard" in result
        assert "Deliver with citations" in result

    async def test_missing_delegated_skill_is_explicit(self, tmp_path: Path) -> None:
        research_dir = tmp_path / "research"
        research_dir.mkdir()
        (research_dir / "SKILL.md").write_text(
            "---\nname: research\n---\n# Research",
            encoding="utf-8",
        )

        with (
            patch(
                "genesis.autonomy.executor.resources._REQUIRED_STEP_SKILL_FILES",
                {
                    "research": research_dir / "SKILL.md",
                    "web-research": tmp_path / "missing.md",
                },
            ),
            pytest.raises(
                RequiredSkillUnavailableError, match="unavailable: web-research",
            ),
        ):
            await load_step_resources(None, {"skills": ["research"]})

    async def test_delegated_skill_ignores_missing_catalog(self) -> None:
        with patch(
            "genesis.autonomy.executor.resources._find_skill_path",
            side_effect=AssertionError("required skills must not consult the catalog"),
        ), patch(
            "genesis.autonomy.executor.resources._CATALOG_PATH",
            Path("/nonexistent/catalog.json"),
        ):
            result = await load_step_resources(None, {"skills": ["research"]})

        assert result is not None
        assert "structured output below" in result
        assert "### Delegated method: web-research" in result
        assert "Evidence standard" in result

    async def test_missing_skill_skipped(self) -> None:
        """Missing skills are skipped gracefully."""
        with patch(
            "genesis.autonomy.executor.resources._find_skill_path",
            return_value=None,
        ):
            step = {"idx": 0, "skills": ["nonexistent-skill"]}
            result = await load_step_resources(None, step)
            assert result is None

    async def test_injection_includes_absolute_skill_dir(self, tmp_path: Path) -> None:
        """The injected resource identifies its source for tool-capable CLI dispatch."""
        skill_dir = tmp_path / "deliverable-builder"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("# Deliverable Builder\nbody", encoding="utf-8")
        with patch(
            "genesis.autonomy.executor.resources._find_skill_path",
            return_value=skill_dir,
        ):
            result = await load_step_resources(None, {"skills": ["deliverable-builder"]})
        assert result is not None
        assert f"full skill dir: {skill_dir}" in result


@pytest.fixture
def skill_library_catalog(tmp_path: Path, monkeypatch):
    """Point GENESIS_HOME at tmp_path and seed the catalog index."""
    from genesis.autonomy.executor import resources as R

    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    entries: list[dict] = []

    def seed(name: str, path: Path) -> None:
        entries.append({"name": name, "description": name, "tier": 2, "path": str(path)})
        monkeypatch.setattr(
            R, "_skill_catalog_cache", {"tier1": [], "tier2": list(entries)},
        )
        monkeypatch.setattr(
            R, "_skill_name_index", {e["name"].lower(): e for e in entries},
        )

    return seed


class TestFindSkillPathFromLibrary:
    """The skill library holds ABSOLUTE catalog paths (scripts/generate_skill_catalog.py)."""

    def test_absolute_library_path_is_accepted(
        self, tmp_path: Path, skill_library_catalog,
    ) -> None:
        from genesis.autonomy.executor import resources as R

        skill_dir = tmp_path / "skill-library" / "lib-skill"
        skill_dir.mkdir(parents=True)
        skill_library_catalog("lib-skill", skill_dir)

        assert R._find_skill_path("lib-skill") == skill_dir.resolve()

    def test_library_path_through_symlinked_home_is_accepted(
        self, tmp_path: Path, skill_library_catalog, monkeypatch,
    ) -> None:
        from genesis.autonomy.executor import resources as R

        real = tmp_path / "real"
        skill_dir = real / "skill-library" / "linked-skill"
        skill_dir.mkdir(parents=True)
        link = tmp_path / "link"
        link.symlink_to(real)
        monkeypatch.setenv("GENESIS_HOME", str(link))
        skill_library_catalog("linked-skill", skill_dir)

        assert R._find_skill_path("linked-skill") == skill_dir.resolve()

    def test_absolute_path_outside_library_is_refused(
        self, tmp_path: Path, skill_library_catalog,
    ) -> None:
        from genesis.autonomy.executor import resources as R

        outside = tmp_path / "skill-library-evil" / "evil"
        outside.mkdir(parents=True)
        skill_library_catalog("evil", outside)
        (tmp_path / "skill-library").mkdir()

        assert R._find_skill_path("evil") is None

    async def test_skill_library_skill_is_injected(
        self, tmp_path: Path, skill_library_catalog,
    ) -> None:
        skill_dir = tmp_path / "skill-library" / "lib-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# Library Skill\nFrom the library.")
        skill_library_catalog("lib-skill", skill_dir)

        result = await load_step_resources(None, {"skills": ["lib-skill"]})

        assert result is not None
        assert "Library Skill" in result
        assert "From the library." in result

    async def test_missing_skill_warns(
        self, tmp_path: Path, skill_library_catalog, caplog,
    ) -> None:
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        skill_library_catalog("not-there", outside)
        (tmp_path / "skill-library").mkdir()

        with caplog.at_level("WARNING", logger="genesis.autonomy.executor.resources"):
            assert await load_step_resources(None, {"skills": ["not-there"]}) is None

        assert any(
            r.levelname == "WARNING" and "not-there" in r.getMessage() for r in caplog.records
        )

    def test_relative_path_escaping_repo_into_library_is_refused(
        self, tmp_path: Path, skill_library_catalog, monkeypatch,
    ) -> None:
        from genesis.autonomy.executor import resources as R

        fake_repo = tmp_path / "repo"
        fake_repo.mkdir()
        monkeypatch.setattr(R, "_REPO_ROOT", fake_repo)
        skill_dir = tmp_path / "skill-library" / "rel-skill"
        skill_dir.mkdir(parents=True)
        skill_library_catalog("rel-skill", Path("../skill-library/rel-skill"))

        assert R._find_skill_path("rel-skill") is None

    @pytest.mark.parametrize("marker", ["SKILL.md", "skill.md", "README.md"])
    async def test_symlinked_instruction_file_escaping_skill_dir_is_refused(
        self, tmp_path: Path, skill_library_catalog, caplog, marker: str,
    ) -> None:
        outside_file = tmp_path / "outside.txt"
        outside_file.write_text("OUTSIDE_SKILL_CONTENT\n")
        skill_dir = tmp_path / "skill-library" / "leaky-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / marker).symlink_to(outside_file)
        skill_library_catalog("leaky-skill", skill_dir)

        with caplog.at_level("WARNING", logger="genesis.autonomy.executor.resources"):
            result = await load_step_resources(None, {"skills": ["leaky-skill"]})

        assert result is None
        assert any(
            r.levelname == "WARNING" and "resolving outside" in r.getMessage()
            for r in caplog.records
        )

    async def test_symlinked_instruction_file_inside_skill_dir_is_accepted(
        self, tmp_path: Path, skill_library_catalog,
    ) -> None:
        skill_dir = tmp_path / "skill-library" / "nested-skill"
        docs_dir = skill_dir / "docs"
        docs_dir.mkdir(parents=True)
        (docs_dir / "guide.md").write_text("# Nested Guide\nSafe content.")
        (skill_dir / "SKILL.md").symlink_to(docs_dir / "guide.md")
        skill_library_catalog("nested-skill", skill_dir)

        result = await load_step_resources(None, {"skills": ["nested-skill"]})

        assert result is not None
        assert "Safe content." in result


class TestRepoRoot:
    """Regression: _REPO_ROOT must be the repo root, not src/.

    The four-.parent form landed on src/, so _find_skill_path resolved
    src/.claude/skills/... (nonexistent) and load_step_resources silently
    injected nothing for every skill.
    """

    def test_repo_root_is_repo_not_src(self) -> None:
        from genesis.autonomy.executor import resources as R

        assert (R._REPO_ROOT / "src" / "genesis" / "__init__.py").is_file()
        assert (R._REPO_ROOT / "pyproject.toml").is_file()
        assert R._REPO_ROOT.name != "src"


class TestCatalogGeneratorExecutorContract:
    """Generator and executor agree on the configured ``genesis_home()`` library root."""

    async def test_generator_to_executor_custom_home_and_repo_relative(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        from tests.conftest import private_module

        default_home = tmp_path / "default-home"
        custom_home = tmp_path / "custom-genesis-home"
        (default_home / ".genesis" / "skill-library" / "default-only").mkdir(parents=True)
        (default_home / ".genesis" / "skill-library" / "default-only" / "SKILL.md").write_text(
            "---\nname: default-only\ndescription: default home skill\n---\nDEFAULT_ONLY_BODY\n"
        )
        custom_skill = custom_home / "skill-library" / "custom-lib-skill"
        custom_skill.mkdir(parents=True)
        (custom_skill / "SKILL.md").write_text(
            "---\nname: custom-lib-skill\ndescription: custom home skill\n---\nCUSTOM_HOME_BODY\n"
        )

        monkeypatch.setenv("HOME", str(default_home))
        from genesis.autonomy.executor import resources as R

        monkeypatch.setenv("GENESIS_HOME", str(custom_home))
        monkeypatch.setattr(R, "_skill_catalog_cache", None)
        monkeypatch.setattr(R, "_skill_name_index", None)
        monkeypatch.setattr(R, "_skill_catalog_cache_path", None)

        script_path = Path(__file__).resolve().parents[3] / "scripts" / "generate_skill_catalog.py"
        gen = private_module("generate_skill_catalog_e2e", script_path)
        gen.main()

        catalog_file = custom_home / "skill_catalog.json"
        assert catalog_file.is_file()
        catalog = json.loads(catalog_file.read_text(encoding="utf-8"))
        tier2_by_name = {s["name"]: s["path"] for s in catalog["tier2"]}
        assert "custom-lib-skill" in tier2_by_name
        assert "default-only" not in tier2_by_name
        # Repo-relative entries stay relative
        repo_entries = [s for s in catalog["tier1"] if not Path(s["path"]).is_absolute()]
        assert repo_entries

        loaded = await load_step_resources(None, {"skills": ["custom-lib-skill"]})
        assert loaded is not None
        assert "CUSTOM_HOME_BODY" in loaded
        assert await load_step_resources(None, {"skills": ["default-only"]}) is None

    async def test_generator_to_executor_symlinked_custom_home_and_escape_refusal(
        self, tmp_path: Path, monkeypatch, caplog,
    ) -> None:
        from tests.conftest import private_module

        real_home = tmp_path / "real-genesis-home"
        linked_home = tmp_path / "linked-genesis-home"
        ok_skill = real_home / "skill-library" / "linked-ok"
        ok_skill.mkdir(parents=True)
        (ok_skill / "SKILL.md").write_text(
            "---\nname: linked-ok\ndescription: ok\n---\nLINKED_OK_BODY\n"
        )
        outside = tmp_path / "secret.txt"
        outside.write_text("TOP_SECRET_OUTSIDE\n")
        bad_skill = real_home / "skill-library" / "linked-escape"
        bad_skill.mkdir(parents=True)
        (bad_skill / "SKILL.md").symlink_to(outside)
        linked_home.symlink_to(real_home)

        from genesis.autonomy.executor import resources as R

        monkeypatch.setenv("GENESIS_HOME", str(linked_home))
        monkeypatch.setattr(R, "_skill_catalog_cache", None)
        monkeypatch.setattr(R, "_skill_name_index", None)
        monkeypatch.setattr(R, "_skill_catalog_cache_path", None)

        script_path = Path(__file__).resolve().parents[3] / "scripts" / "generate_skill_catalog.py"
        gen = private_module("generate_skill_catalog_symlink", script_path)
        gen.main()

        loaded_ok = await load_step_resources(None, {"skills": ["linked-ok"]})
        assert loaded_ok is not None
        assert "LINKED_OK_BODY" in loaded_ok

        with caplog.at_level("WARNING", logger="genesis.autonomy.executor.resources"):
            loaded_bad = await load_step_resources(None, {"skills": ["linked-escape"]})
        assert loaded_bad is None
