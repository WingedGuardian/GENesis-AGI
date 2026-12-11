"""Tests for SessionConfigBuilder."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from genesis.cc.session_config import (
    _MCP_PROFILES,
    _READONLY_DISALLOWED,
    SessionConfigBuilder,
)

# Full read/deny composition + coverage guardrail live in test_reflection_tool_scope.py.


@pytest.fixture
def builder():
    return SessionConfigBuilder()


class TestBuildReflectionConfig:
    def test_deep_defaults(self, builder):
        cfg = builder.build_reflection_config()
        assert cfg["model"] == "opus"
        assert cfg["effort"] == "high"
        assert cfg["skip_permissions"] is True
        assert "system_prompt" in cfg
        # Reflection is read-only + observation-writing only: the derived denylist
        # blocks write tools (incl. the built-in write set) while leaving reads and
        # observation_write available. (Full composition: test_reflection_tool_scope.)
        denied = set(cfg["disallowed_tools"])
        assert {"Bash", "Write", "Edit"}.issubset(denied)
        assert "mcp__genesis-health__follow_up_create" in denied
        assert "mcp__genesis-memory__observation_write" not in denied

    def test_strategic_uses_opus(self, builder):
        cfg = builder.build_reflection_config("strategic")
        assert cfg["model"] == "opus"

    def test_deep_uses_opus(self, builder):
        cfg = builder.build_reflection_config("deep")
        assert cfg["model"] == "opus"

    def test_strategic_uses_max_effort(self, builder):
        cfg = builder.build_reflection_config("strategic")
        assert cfg["effort"] == "max"


class TestBuildTaskConfig:
    def test_basic_config(self, builder):
        cfg = builder.build_task_config("do something")
        assert cfg["model"] == "sonnet"
        assert cfg["effort"] == "medium"
        # No disallowed_tools — destructive git ops guarded by PreToolUse hooks
        assert "disallowed_tools" not in cfg
        assert cfg["skip_permissions"] is True

    def test_with_skills_loaded(self, builder):
        with patch(
            "genesis.learning.skills.wiring.load_skill",
            side_effect=lambda name: f"content for {name}",
        ):
            cfg = builder.build_task_config("task", skill_names=["sk1", "sk2"])
        assert "## Skill: sk1" in cfg["system_prompt"]
        assert "## Skill: sk2" in cfg["system_prompt"]
        assert "content for sk1" in cfg["system_prompt"]

    def test_with_missing_skill(self, builder):
        with patch(
            "genesis.learning.skills.wiring.load_skill",
            return_value=None,
        ):
            cfg = builder.build_task_config("task", skill_names=["missing"])
        assert "## Skill:" not in cfg["system_prompt"]

    def test_no_skills(self, builder):
        cfg = builder.build_task_config("task", skill_names=None)
        assert "disallowed_tools" not in cfg


class TestBuildSurplusConfig:
    def test_surplus_config(self, builder):
        cfg = builder.build_surplus_config()
        assert cfg["model"] == "sonnet"
        assert cfg["effort"] == "medium"
        assert cfg["disallowed_tools"] == _READONLY_DISALLOWED
        assert cfg["skip_permissions"] is True


class TestLoadIdentityBlock:
    def test_loads_soul_md(self, builder):
        result = builder._load_identity_block()
        # SOUL.md exists in the repo, so should load real content
        assert len(result) > 0
        assert result != "You are Genesis, an autonomous AI agent."

    def test_includes_voice_md(self, builder):
        result = builder._load_identity_block()
        # VOICE.md exists in the repo and should be appended after SOUL.md
        assert "Genesis Voice" in result
        assert "---" in result  # separator between SOUL and VOICE

    def test_fallback_when_missing(self, builder):
        with patch("genesis.identity.paths.read_identity", return_value=None):
            result = builder._load_identity_block()
        assert result == "You are Genesis, an autonomous AI agent."

    @staticmethod
    def _files(**texts):
        names = {"SOUL.md": "soul", "VOICE.md": "voice", "STEERING.md": "steering"}
        return lambda name, _dir: texts.get(names[name])

    def test_owner_steering_follows_soul_and_voice(self, builder):
        with patch(
            "genesis.identity.paths.read_identity",
            side_effect=self._files(soul="S", voice="V", steering="owner rule"),
        ):
            result = builder._load_identity_block()
        assert result == "S\n\n---\n\nV\n\n---\n\nowner rule"

    def test_owner_steering_binds_under_the_minimal_identity(self, builder):
        with patch(
            "genesis.identity.paths.read_identity",
            side_effect=self._files(steering="owner rule"),
        ):
            result = builder._load_identity_block()
        assert result == "You are Genesis, an autonomous AI agent.\n\n---\n\nowner rule"

    @pytest.fixture()
    def learned_file(self, tmp_path, monkeypatch):
        from genesis.identity import learned

        monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
        path = learned.path_for("global")
        path.parent.mkdir(parents=True)
        # Shaped as the renderer writes it: its header first.
        path.write_text(learned.HEADER + "- Answer the ask first. [genesis_chat; 2026-12-01; r1]\n")
        return path

    @pytest.mark.parametrize("mode", ["live", "shadow"])
    def test_learned_rules_follow_steering_only_in_live(self, builder, learned_file, mode, monkeypatch):
        from genesis.learning import learned_rules_config

        monkeypatch.setattr(learned_rules_config, "mode", lambda: mode)
        with patch(
            "genesis.identity.paths.read_identity",
            side_effect=self._files(soul="S", steering="owner rule"),
        ):
            result = builder._load_identity_block()
            bench = builder._load_identity_block(learned=False)
        if mode == "live":
            assert result.index("owner rule") < result.index("Answer the ask first.")
        else:
            assert "Answer the ask first." not in result
        assert bench == "S\n\n---\n\nowner rule"  # the bench never carries learned rules


class TestBuildMcpConfig:
    @pytest.mark.parametrize("profile", _MCP_PROFILES)
    def test_named_profiles_use_owned_output_and_real_root(self, profile, tmp_path):
        """Cold generation remains real for every named profile."""
        result = SessionConfigBuilder().build_mcp_config(profile)
        assert result is not None
        generated = Path(result)
        assert generated == tmp_path / "generated-mcp" / f"{profile}_mcp.json"
        servers = json.loads(generated.read_text(encoding="utf-8"))["mcpServers"]
        assert set(servers) == set(_MCP_PROFILES[profile])
        repo = Path(__file__).resolve().parents[2]
        for server in servers.values():
            assert server["command"] == str(repo / ".claude/mcp/run-mcp-server")

    def test_two_builders_reuse_fresh_cache(self, monkeypatch, tmp_path):
        from genesis.cc import session_config

        first = SessionConfigBuilder().build_mcp_config("research")
        assert first is not None
        before = Path(first).read_bytes()

        def unexpected_render(*args, **kwargs):
            pytest.fail("fresh config should have been reused")

        monkeypatch.setattr(session_config, "render_mcp_servers", unexpected_render)
        second = SessionConfigBuilder().build_mcp_config("research")
        assert second == first
        assert Path(second).is_relative_to(tmp_path)
        assert Path(second).read_bytes() == before

    def test_stale_cache_regenerates_without_touching_template(self, tmp_path):
        generated = tmp_path / "generated-mcp" / "research_mcp.json"
        generated.parent.mkdir()
        generated.write_text("stale cache", encoding="utf-8")
        os.utime(generated, (1, 1))

        assert SessionConfigBuilder().build_mcp_config("research") == str(generated)
        assert set(json.loads(generated.read_text())["mcpServers"]) == set(_MCP_PROFILES["research"])

    def test_render_failure_preserves_none_result(self, monkeypatch, tmp_path):
        from genesis.cc import session_config

        def unavailable(*args, **kwargs):
            raise OSError("synthetic template failure")

        monkeypatch.setattr(session_config, "render_mcp_servers", unavailable)
        assert SessionConfigBuilder().build_mcp_config("research") is None
        assert not (tmp_path / "generated-mcp").exists()

    def test_full_returns_none(self, builder):
        assert builder.build_mcp_config("full") is None

    def test_default_is_full(self, builder):
        assert builder.build_mcp_config() is None

    def test_none_returns_no_mcp_path(self, builder):
        result = builder.build_mcp_config("none")
        assert result is not None
        assert result.endswith("no_mcp.json")

    def test_reflection_generates_config(self, builder, tmp_path):
        """Reflection profile should produce a config with only health + memory."""
        import json

        result = builder.build_mcp_config("reflection")
        assert result is not None
        with open(result) as f:
            config = json.loads(f.read())
        servers = set(config.get("mcpServers", {}).keys())
        assert servers == {"genesis-health", "genesis-memory"}

    def test_unknown_profile_returns_none(self, builder):
        assert builder.build_mcp_config("nonexistent") is None

    def test_research_profile_includes_recon(self, builder):
        """research MCP profile must load genesis-recon (the discovery engine).

        idx 37: recon tools were unreachable in every background session
        because no MCP profile loaded genesis-recon.
        """
        from genesis.cc.session_config import _MCP_PROFILES

        assert "genesis-recon" in _MCP_PROFILES["research"]

    def test_research_generates_config_with_recon(self, builder):
        """research profile should produce health + memory + recon."""
        import json

        result = builder.build_mcp_config("research")
        assert result is not None
        with open(result) as f:
            config = json.loads(f.read())
        servers = set(config.get("mcpServers", {}).keys())
        assert servers == {"genesis-health", "genesis-memory", "genesis-recon"}

    def test_research_recon_boundary_allows_only_github_read_pair(self, builder):
        from genesis.cc.session_config import (
            _RESEARCH_RECON_READ_MCP,
            _registered_mcp_tool_names,
        )

        registered = set(_registered_mcp_tool_names("genesis.mcp.recon_mcp"))
        denied = set(builder.build_research_recon_disallowed())

        assert registered - {
            name.removeprefix("mcp__genesis-recon__") for name in denied
        } == set(_RESEARCH_RECON_READ_MCP)

    def test_research_recon_boundary_fails_closed(self, builder, monkeypatch):
        def fail(_modpath):
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr("genesis.cc.session_config._registered_mcp_tool_names", fail)
        assert builder.build_research_recon_disallowed() == ["mcp__genesis-recon__*"]


class TestGroundworkStubs:
    def test_hook_config_returns_none(self, builder):
        assert builder.build_hook_config() is None
