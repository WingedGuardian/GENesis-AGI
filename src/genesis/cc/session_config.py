"""Session config builder — per-type CC session configuration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from genesis.cc.types import SPAWN_TOOL_NAMES, CCModel, EffortLevel

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

# Tools to block in read-only sessions (reflection, surplus).
# Uses a blacklist so MCP tools (genesis-health, genesis-memory, etc.) and
# future CC built-in tools are available without explicit listing.
# Aligns with CLAUDE.md "don't handicap autonomous sessions" principle.
_READONLY_DISALLOWED = [
    "Write",
    "Edit",
    "Bash",
    "NotebookEdit",
]
# NOTE: not spawn-locked — the live surplus path (SurplusLLMExecutor) runs via the
# tool-less Router (surplus/executor.py), NOT a claude -p CC session, so it has no
# spawn tools to deny; build_surplus_config()'s disallowed_tools is consumed only for
# its system_prompt (direct_session.py). Surplus is intentionally outside the
# spawn-lockdown scope (test_cc/test_spawn_lockdown.py).

# NOTE: Destructive git operations (force push, hard reset, clean) are guarded
# by PreToolUse hooks in .claude/settings.json, NOT by disallowed_tools.
# disallowed_tools matches tool NAMES (e.g. "Bash"), not command substrings.
# Hooks fire for ALL sessions including claude -p, so protection is global.

# ── Reflection tool lockdown ──────────────────────────────────────────────
# Autonomous reflection sessions (DEEP/STRATEGIC) are READ-ONLY: they read
# freely to investigate, and their ONLY write is an observation (the
# observation_write tool for interaction_theme observations, plus the structured
# `observations` output field that the reflection output router parses and writes
# server-side). Every OTHER registered MCP tool is DENIED — the denylist is
# DERIVED as (live registry − read-allowlist − observation_write), so a write
# tool a future PR adds to either server is auto-denied here without a code
# change. This gives a denylist the safety of an allowlist, which matters because
# `--allowedTools` is NOT a strict allowlist under `--dangerously-skip-permissions`
# (verified empirically 2026-08-07 via the init-event tool list: --allowedTools
# left Bash available; only --disallowedTools removes a tool). The read-allowlist
# below is the maintained artifact; tests/test_cc/test_reflection_tool_scope.py
# enforces it stays complete against the live registry.
_REFLECTION_READ_MCP: frozenset[str] = frozenset({
    # genesis-health — status / list / get / query (no mutation)
    "bench_status", "bootstrap_manifest", "build_lane_status", "calibration_status",
    "campaign_list", "campaign_status", "codebase_navigate", "cognitive_modification_status",
    "db_schema", "direct_session_list", "direct_session_status", "ego_calibration_status",
    "ego_goal_list", "experiment_status", "health_alerts", "health_errors", "health_status",
    "immunity_status", "inbox_digest", "infrastructure_profile", "j9_eval_status", "job_health",
    "loop_closure_status", "module_list", "provider_activity", "reflex_status",
    "zero_drop_status", "open_question_list", "board_status", "board_item",
    "session_charter", "settings_get", "settings_list",
    "subsystem_heartbeats", "task_detail", "task_list", "update_history_recent",
    "follow_up_list", "web_fetch", "web_search",
    # genesis-memory — recall / query / lookup (no mutation)
    "conversation_history", "document_query", "knowledge_recall", "knowledge_status",
    "locate", "memory_expand", "memory_proactive", "memory_recall",
    "memory_stats", "observation_query", "procedure_recall", "reference_lookup",
    "reference_export",
})
# The single sanctioned reflection write. The rest of reflection's observations
# flow through the parsed `observations` output field (written server-side), not a tool.
_REFLECTION_WRITE_MCP: frozenset[str] = frozenset({"observation_write"})

_RESEARCH_RECON_READ_MCP: frozenset[str] = frozenset({
    "recon_github_read",
    "recon_github_search",
})

# The MCP servers a reflection session loads (mirrors _MCP_PROFILES["reflection"]).
_REFLECTION_MCP_SERVERS: tuple[tuple[str, str], ...] = (
    ("genesis-health", "genesis.mcp.health"),
    ("genesis-memory", "genesis.mcp.memory"),
)

# Built-in (non-MCP) write/action tools reflection must NOT have. Read built-ins
# (Read/Grep/Glob/WebFetch/WebSearch/ToolSearch/CronList/Task{Get,List,Output}/
# ListMcpResourcesTool/ReadMcpResource*Tool) are left available. CC internals
# aren't introspectable, so this is an explicit list; the scope test re-checks it.
# The spawn/escape-class builtins (Agent/Task/Workflow/Skill) are denied because a
# child they spawn would escape the lockdown with a fresh, unrestricted toolset — the
# whole set lives in SPAWN_TOOL_NAMES so every restricted session denies it identically.
_REFLECTION_DENY_BUILTINS: tuple[str, ...] = (
    "Bash", "Write", "Edit", "NotebookEdit",
    *SPAWN_TOOL_NAMES,
    "SendMessage", "ReportFindings",
    "CronCreate", "CronDelete", "ScheduleWakeup", "Monitor",
    "TaskCreate", "TaskUpdate", "TaskStop",
    "RemoteTrigger", "PushNotification", "DesignSync",
    "EnterWorktree", "ExitWorktree",
)

# User/project-scoped MCP servers that CC discovers from ~/.claude.json (+ the
# repo's .mcp.json at repo cwd): arbitrary-source-edit / graph-mutation tools that
# bypass the Edit/Write PreToolUse hooks. strict_mcp_config (CCInvocation default
# True) drops them categorically by making --mcp-config authoritative; these
# by-name wildcard denies are defense-in-depth for any path that opts out of strict
# or a future CC scoping change. Shared by build_reflection_disallowed and
# direct_session._UNIVERSAL_DISALLOW so the two can't drift.
_USER_SCOPED_MCP_WILDCARDS: tuple[str, ...] = (
    "mcp__serena__*",
    "mcp__gitnexus__*",
    "mcp__codebase-memory-mcp__*",
)


def _registered_mcp_tool_names(modpath: str) -> list[str]:
    """Tool names registered on a FastMCP server module's ``mcp`` object.

    Late import (avoids a circular import at module load); tool registration
    happens at import time via the ``@mcp.tool()`` decorators, and importing the
    module does NOT start the server (that is ``mcp.run()``).
    """
    mod = __import__(modpath, fromlist=["mcp"])
    server = mod.mcp
    # FastMCP's public listing API is async and can filter hidden tools. These
    # synchronous security callers need ALL local registrations, including
    # disabled tools. Keep this private dependency at one tested boundary.
    from fastmcp.tools.base import Tool
    from fastmcp.utilities.components import FastMCPComponent

    provider = getattr(server, "local_provider", None)
    components = getattr(provider, "_components", None)
    if not isinstance(components, dict) or not components:
        raise RuntimeError(f"cannot enumerate MCP tools for {modpath!r}")
    if any(not isinstance(component, FastMCPComponent) for component in components.values()):
        raise RuntimeError(f"invalid MCP component registry for {modpath!r}")
    names = [component.name for component in components.values() if isinstance(component, Tool)]
    if not names or any(not isinstance(name, str) or not name for name in names):
        raise RuntimeError(f"invalid MCP tool registry for {modpath!r}")
    return list(dict.fromkeys(names))


def render_mcp_servers(
    template_path: Path, genesis_root: str, servers: set[str] | None = None,
) -> dict:
    """Render ``config/mcp.json.template`` into an MCP-config dict.

    Pure function: no cache, no file writes — the runtime owner of the
    ``{{GENESIS_ROOT}}`` substitution contract (``scripts/setup_claude_config.py``
    keeps a stdlib copy for the install-time ``.mcp.json`` render). ``build_mcp_config`` layers
    its mtime cache on top; the eval bench calls this directly to inject
    per-run ``env`` blocks (a shared ``.generated/`` cache is wrong for
    per-run configs). ``servers=None`` keeps every server; otherwise filter
    to the named subset.
    """
    import json

    template_text = template_path.read_text(encoding="utf-8")
    resolved = template_text.replace("{{GENESIS_ROOT}}", genesis_root)
    full_config = json.loads(resolved)
    all_servers = full_config.get("mcpServers", {})
    if servers is not None:
        all_servers = {k: v for k, v in all_servers.items() if k in servers}
    return {"mcpServers": all_servers}


# MCP server profiles — which servers each session type needs.
# Module-level constant (immutable intent), consistent with _READONLY_DISALLOWED.
_MCP_PROFILES: dict[str, list[str]] = {
    "reflection": ["genesis-health", "genesis-memory"],
    # Research background sessions add genesis-recon for direct GitHub evidence.
    # build_research_recon_disallowed() denies every recon operation except the
    # read-only recon_github_read/search pair.
    "research": ["genesis-health", "genesis-memory", "genesis-recon"],
    "user_reflection": ["genesis-memory"],  # User ego: memory only, no health tools
    "ego_cycle_user": ["genesis-memory", "genesis-ego"],
    "ego_cycle_genesis": ["genesis-health", "genesis-memory", "genesis-ego"],
    "sentinel": ["genesis-health", "genesis-memory", "genesis-outreach"],
    "campaign": ["genesis-health", "genesis-memory", "genesis-outreach"],
    "community-responder": ["genesis-health", "genesis-outreach", "discord-bot"],
    "interop": ["genesis-health", "genesis-memory"],
    "mail": ["genesis-outreach"],  # Perimeter: outreach only, no memory/health
}

_MCP_PROFILE_ENV = {
    "ego_cycle_user": {"genesis-ego": {"GENESIS_EGO_SOURCE": "user_ego_cycle"}},
    "ego_cycle_genesis": {"genesis-ego": {"GENESIS_EGO_SOURCE": "genesis_ego_cycle"}},
}


def _generated_mcp_dir(config_dir: Path) -> Path:
    """Resolve generated output separately from the source template and root."""
    return config_dir / ".generated"


class SessionConfigBuilder:
    """Builds CC session configurations per type."""

    def build_research_recon_disallowed(self) -> list[str]:
        """Deny every recon tool except blocker research's read-only GitHub pair."""
        try:
            names = _registered_mcp_tool_names("genesis.mcp.recon_mcp")
        except Exception:
            logger.exception("Cannot enumerate recon tools; denying the server")
            return ["mcp__genesis-recon__*"]
        return [
            f"mcp__genesis-recon__{name}"
            for name in names
            if name not in _RESEARCH_RECON_READ_MCP
        ]

    def build_reflection_disallowed(self) -> list[str]:
        """Denylist that makes a reflection session read-only + observation-writing.

        MCP tools: DERIVED as (live registry − read-allowlist − observation_write),
        so a future write tool on either reflection server is auto-denied. Built-ins:
        the explicit write/action set (_REFLECTION_DENY_BUILTINS). If registry
        enumeration fails, fall back to denying both MCP servers wholesale
        (``mcp__<server>__*``) — fail-closed: observations still flow through the
        parsed ``observations`` output field, and no write tool can leak.
        """
        # Base = write/action built-ins + user-scoped MCP wildcards (defense-in-depth;
        # strict_mcp_config already drops the latter categorically).
        disallowed: list[str] = list(_REFLECTION_DENY_BUILTINS) + list(
            _USER_SCOPED_MCP_WILDCARDS
        )
        try:
            for server, modpath in _REFLECTION_MCP_SERVERS:
                for name in _registered_mcp_tool_names(modpath):
                    if name in _REFLECTION_READ_MCP or name in _REFLECTION_WRITE_MCP:
                        continue
                    disallowed.append(f"mcp__{server}__{name}")
        except Exception:
            logger.error(
                "Reflection MCP tool enumeration failed — denying both MCP servers "
                "wholesale (fail-closed). DEEP investigation tools are lost until "
                "this is fixed, but no write tool can leak.",
                exc_info=True,
            )
            disallowed = (
                list(_REFLECTION_DENY_BUILTINS)
                + list(_USER_SCOPED_MCP_WILDCARDS)
                + [f"mcp__{server}__*" for server, _ in _REFLECTION_MCP_SERVERS]
            )
        return disallowed

    def build_reflection_config(self, depth: str = "deep") -> dict:
        """Config for reflection sessions: read-only tools + observation_write."""
        if depth == "strategic":
            model = CCModel.OPUS
            effort = EffortLevel.MAX
        else:
            model = CCModel.OPUS
            effort = EffortLevel.HIGH
        system_prompt = self._load_identity_block()

        return {
            "model": str(model),
            "effort": str(effort),
            "system_prompt": system_prompt,
            "disallowed_tools": self.build_reflection_disallowed(),
            "skip_permissions": True,
        }

    def build_task_config(
        self,
        task_description: str,
        skill_names: list[str] | None = None,
    ) -> dict:
        """Config for task sessions: identity + skills, full tool access.

        Destructive git ops are guarded by PreToolUse hooks, not disallowed_tools.
        """
        system_prompt = self._load_identity_block()

        # Load skill content
        if skill_names:
            from genesis.learning.skills.wiring import load_skill

            for name in skill_names:
                content = load_skill(name)
                if content:
                    system_prompt += f"\n\n## Skill: {name}\n{content}"

        return {
            "model": str(CCModel.SONNET),
            "effort": str(EffortLevel.MEDIUM),
            "system_prompt": system_prompt,
            "skip_permissions": True,
        }

    def build_surplus_config(self) -> dict:
        """Config for surplus/brainstorm sessions: read + search only."""
        return {
            "model": str(CCModel.SONNET),
            "effort": str(EffortLevel.MEDIUM),
            "system_prompt": self._load_identity_block(),
            "disallowed_tools": _READONLY_DISALLOWED,
            "skip_permissions": True,
        }

    def _load_identity_block(self, *, learned: bool = True) -> str:
        """SOUL.md + VOICE.md, then the owner's STEERING.md and, when *learned*,
        the rules learned from the owner's corrections (empty unless the
        learned_rules lever is live).

        The owner's rules follow the identity text, or the minimal identity when
        SOUL.md and VOICE.md are both missing, so they bind either way. The eval
        bench passes ``learned=False``: the renderer rewrites the learned layer
        after each capture batch, which would make its runs incomparable.
        """
        from pathlib import Path

        from genesis.identity.learned_read import learned_text
        from genesis.identity.paths import read_identity

        identity_dir = Path(__file__).resolve().parent.parent / "identity"
        parts = [
            text
            for text in (read_identity(n, identity_dir) for n in ("SOUL.md", "VOICE.md"))
            if text is not None
        ]
        if not parts:
            logger.warning("SOUL.md not found, using minimal identity")
            parts = ["You are Genesis, an autonomous AI agent."]
        steering = (read_identity("STEERING.md", identity_dir) or "").strip()
        if steering:
            parts.append(steering)
        if learned:
            rules = learned_text("global").strip()
            if rules:
                parts.append(rules)
        return "\n\n---\n\n".join(parts)

    def build_mcp_config(self, profile: str = "full") -> str | None:
        """Generate MCP config file path for a session profile.

        Profiles:
          - ``"none"``: no MCP servers (LIGHT reflection).
          - ``"reflection"``: health + memory only (DEEP/STRATEGIC).
          - ``"full"``: returns *None* so CC resolves its own default config
            for the session's working directory. ``DirectSessionRunner``, the
            only caller that honours ``"full"``, runs in
            ``background_session_dir()``, outside the repo, so that is the
            user-scope (``~/.claude.json``) servers, plugins and claude.ai
            connectors, NOT the repo's
            ``.mcp.json`` and none of the Genesis servers. No shipped profile
            maps here; a profile that needs a Genesis server, ``discord-bot``
            included, must name an ``_MCP_PROFILES`` entry.

        Returns a file path string or *None*.
        """
        import json
        import os
        from pathlib import Path

        config_dir = Path(__file__).resolve().parent.parent.parent.parent / "config"

        if profile == "full":
            return None

        if profile == "none":
            return str(config_dir / "no_mcp.json")

        servers = _MCP_PROFILES.get(profile)
        if not servers:
            logger.warning("Unknown MCP profile %r, using full", profile)
            return None

        generated_dir = _generated_mcp_dir(config_dir)
        generated_path = generated_dir / f"{profile}_mcp.json"
        template_path = config_dir / "mcp.json.template"
        profile_env = _MCP_PROFILE_ENV.get(profile, {})

        # Cache: skip regeneration if generated file is fresh.
        if (
            generated_path.exists()
            and template_path.exists()
            and generated_path.stat().st_mtime >= template_path.stat().st_mtime
        ):
            if not profile_env:
                return str(generated_path)
            try:
                cached = json.loads(generated_path.read_text(encoding="utf-8"))["mcpServers"]
                if set(cached) == set(servers) and all(
                    cached[server].get("env") == env for server, env in profile_env.items()
                ):
                    return str(generated_path)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass  # Regenerate a missing or stale process profile.

        # Generate from template (shared substitution contract lives in
        # render_mcp_servers; this method only adds the mtime cache).
        try:
            filtered = render_mcp_servers(
                template_path, str(config_dir.parent), set(servers),
            )
            for name, env in profile_env.items():
                filtered["mcpServers"][name]["env"] = env

            if profile_env:
                from genesis.util.atomic import atomic_write_text

                atomic_write_text(
                    generated_path, json.dumps(filtered, indent=2) + "\n", encoding="utf-8",
                )
                return str(generated_path)
            os.makedirs(generated_dir, exist_ok=True)
            generated_path.write_text(
                json.dumps(filtered, indent=2) + "\n", encoding="utf-8",
            )
            return str(generated_path)
        except Exception:
            logger.warning(
                "MCP config generation failed for profile %r, using full",
                profile,
                exc_info=True,
            )
            return None

    # GROUNDWORK(hook-inheritance): Hook inheritance for CC sessions
    def build_hook_config(self) -> dict | None:
        """Placeholder for hook config inheritance. Needs CC features."""
        return None
