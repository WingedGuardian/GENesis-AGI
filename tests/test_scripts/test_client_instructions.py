"""Check what a fresh client gets before it can consult the full workflow."""

import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SKILLS = ROOT / ".claude/skills"
CLIENT = ROOT / ".agents/skills"
TOOL_MAP = CLIENT / "genesis-external-client/references/antigravity-tools.md"


@pytest.mark.parametrize("name", ["AGENTS.md", "GEMINI.md"])
def test_entry_quotes_the_router_before_client_details(name):
    source = (SKILLS / "genesis-development/SKILL.md").read_bytes()
    entry = (ROOT / name).read_bytes()
    # Quote the assignment and finish rules. Detailed deployment procedures
    # stay in the linked router.
    end = entry.index(b"\n## ")
    cursor = 0
    for start, stop in (
        (b"**A foreground session with the owner present**", b"- A request for a change"),
        (b"**When a session is finished**", b"- For source, build on the dependency branch"),
        (b"- **Dependency exception.**", b"**A subagent**"),
    ):
        begin = source.index(start)
        quote = source[begin : source.index(stop, begin)].rstrip()
        assert entry.count(quote) == 1
        cursor = entry.index(quote, cursor, end) + len(quote)
    assert b".claude/skills/genesis-development/SKILL.md" in entry[:end]


def test_client_routes_and_tool_reference_are_reachable():
    agents = (ROOT / "AGENTS.md").read_text()
    assert "](GEMINI.md)" in agents.split("## Codex and Genesis")[0]
    gemini = (ROOT / "GEMINI.md").read_text()
    assert "](CLAUDE.md)" in gemini
    assert f"]({TOOL_MAP.relative_to(ROOT).as_posix()})" in gemini
    mapping = TOOL_MAP.read_text()
    for tool in (
        "run_command",
        "read_file",
        "edit_file",
        "write_file",
        "define_subagent",
        "invoke_subagent",
        "ask_question",
        "update_steps",
        "call_mcp_tool",
    ):
        assert f"`{tool}`" in mapping
    role = ".claude/agents/genesis-architect.md"
    assert role in mapping and (ROOT / role).is_file()


def test_only_linked_workflows_are_excluded_from_the_supplemental_import():
    links = {
        path.name
        for path in CLIENT.iterdir()
        if path.is_symlink() and path.resolve().parent == SKILLS
    }
    assert {
        "build-session",
        "closing-session",
        "genesis-development",
        "revive-pr",
        "spec-session",
        "validating-merges",
    } <= links
    for name in links:
        path = CLIENT / name / "SKILL.md"
        assert path.resolve(strict=True) == SKILLS / name / "SKILL.md"
    # No include_only list. New top-level skills must remain discoverable.
    config = json.loads((ROOT / ".agents/skills.json").read_text())
    top, nested = config["entries"]
    assert top["path"] == ".claude/skills"
    assert sorted(top["exclude"]) == sorted(links)
    assert "include_only" not in top
    assert nested == {"path": ".claude/skills/gitnexus"}
    assert set(config) == {"entries"}
    assert (SKILLS / "gitnexus/gitnexus-guide/SKILL.md").is_file()
    assert (SKILLS / "web-research/SKILL.md").is_file()
