"""The `design-md` Tier-2 skill is discoverable and pins its CLI version.

Malformed frontmatter would silently drop the skill from the catalog (and
the injection hook), so this pins that it parses to the expected identity,
mirroring `test_taste_skill.py`. The discovery cases replay the hook's real
scorer: `tokens`/`wcag`/`dtcg`/`palette` are deliberate keywords, while
`design` is deliberately NOT one — as with `taste`, it would fire the skill
on "design the database schema" prompts. The bare phrase "write a
DESIGN.md" therefore scores only as a loose name token (1, below threshold);
the positives below are phrasings that carry a distinctive keyword.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import private_module

_REPO = Path(__file__).resolve().parents[2]
# Private copies that do NOT leak the shared names — see tests.conftest and
# test_taste_skill.py for why.
_gen = private_module(
    "generate_skill_catalog_design_md", _REPO / "scripts" / "generate_skill_catalog.py"
)
_hook = private_module(
    "skill_injection_hook_design_md", _REPO / "scripts" / "hooks" / "skill_injection_hook.py"
)

_DIR = _REPO / "src" / "genesis" / "skills" / "design-md"
_BODY = (_DIR / "SKILL.md").read_text(encoding="utf-8")


def _info() -> dict:
    info = _gen._extract_skill_info(_DIR)
    assert info is not None
    return info


def test_design_md_frontmatter_parses():
    info = _info()
    assert info["name"] == "design-md"
    # Folded block scalar: the full description (trigger phrases included)
    # must survive both the YAML and the legacy fallback parsers.
    assert "DESIGN.md" in info["description"]
    assert "write a DESIGN.md" in info["description"]
    assert info["keywords"] == ["tokens", "wcag", "dtcg", "palette"]
    # `design` alone is too broad (taste precedent): it would fire this rare
    # Tier-2 skill on every "design the schema/API" prompt.
    assert "design" not in info["keywords"]


def test_design_md_indexed_in_tier2():
    results = _gen._scan_tier(_REPO / "src" / "genesis" / "skills", 2, _REPO)
    by_name = {r["name"]: r for r in results}
    assert "design-md" in by_name
    assert by_name["design-md"]["path"] == "src/genesis/skills/design-md"


def test_every_cli_invocation_is_pinned():
    # The format is alpha and rule lists drift between releases and docs, so
    # every npx invocation naming the package must carry the exact pin.
    invocation_lines = [
        line for line in _BODY.splitlines() if "npx" in line and "@google/design.md" in line
    ]
    assert len(invocation_lines) >= 5  # lint/diff/export/spec/windows alias
    for line in invocation_lines:
        assert "@google/design.md@0.4.0" in line, line


def test_attribution_degraded_path_and_taste_relation_present():
    assert "Hermes Agent" in _BODY
    assert "NousResearch/hermes-agent" in _BODY
    assert "MIT" in _BODY
    assert "Without Bash" in _BODY
    assert "not run" in _BODY
    assert "`taste`" in _BODY
    assert "templates/starter.md" in _BODY
    assert (_DIR / "templates" / "starter.md").is_file()


_POSITIVE = [
    "Write a DESIGN.md for this project with our color palette and design tokens",
    "Check the WCAG contrast ratios in my DESIGN.md palette",
    "Export these design tokens as DTCG tokens.json",
    "Create a design-system spec file from our brand palette",
]

_NEGATIVE = [
    "Design the database schema for the new service",
    "Write a LinkedIn post about interface design trends",
    "Make the dashboard prettier with better spacing and typography",
    # Singular "token" (LLM budgets) must not fire: the keyword is plural.
    "Our context token budget is exceeded, fix the trimmer",
]


@pytest.mark.parametrize("phrase", _POSITIVE)
def test_discovery_fires_on_design_md_phrases(phrase):
    info = _info()
    score = _hook._score_skill(info, _hook._extract_keywords(phrase), phrase)
    assert score >= _hook._MIN_SCORE, phrase


@pytest.mark.parametrize("phrase", _NEGATIVE)
def test_discovery_silent_on_unrelated_phrases(phrase):
    info = _info()
    score = _hook._score_skill(info, _hook._extract_keywords(phrase), phrase)
    assert score < _hook._MIN_SCORE, phrase
