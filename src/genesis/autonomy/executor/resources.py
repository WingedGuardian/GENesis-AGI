"""Pre-execution resource discovery for the task executor.

Searches Genesis's full knowledge base before task decomposition:
past executions, procedures, skills, observations. The decomposer LLM
sees this context and assigns relevant resources to each step. The step
dispatcher then loads full content for assigned resources.

Two entry points:
- gather_resource_inventory() — deep search, called before decomposition
- load_step_resources()       — full content, called before step execution
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from genesis.env import genesis_home

if TYPE_CHECKING:
    import aiosqlite

logger = logging.getLogger(__name__)

_DEFAULT_CATALOG_PATH = Path.home() / ".genesis" / "skill_catalog.json"
_CATALOG_PATH = _DEFAULT_CATALOG_PATH


def _catalog_path() -> Path:
    """Return the active skill catalog path under ``genesis_home()`` (or a monkeypatched override)."""
    if _CATALOG_PATH != _DEFAULT_CATALOG_PATH:
        return _CATALOG_PATH
    return genesis_home() / "skill_catalog.json"
# resources.py lives at <repo>/src/genesis/autonomy/executor/ — five levels deep.
# parents[4] is the repo root; parents[3] is src/. Catalog skill paths are
# repo-root-relative (e.g. ".claude/skills/<name>"), so this MUST be the repo
# root. The previous four-.parent form landed on src/, so _find_skill_path
# never resolved any skill and load_step_resources silently injected nothing.
_REPO_ROOT = Path(__file__).resolve().parents[4]

# Budget caps to prevent prompt bloat
_MAX_PAST_EXECUTIONS = 5
_MAX_PROCEDURES = 10
_MAX_OBSERVATIONS = 5
_MAX_CHARS_PER_RESULT = 300
_MAX_SKILL_CONTENT_CHARS = 2000
_MAX_DELEGATED_SKILL_CONTENT_CHARS = 6000
_LEGACY_STEP_SKILL_DELEGATES = {"research": "web-research"}
_REQUIRED_STEP_SKILL_FILES = {
    "research": _REPO_ROOT / "src" / "genesis" / "skills" / "research" / "SKILL.md",
    "web-research": _REPO_ROOT / ".claude" / "skills" / "web-research" / "SKILL.md",
}


class RequiredSkillUnavailableError(RuntimeError):
    """A declared skill delegation could not be loaded for dispatch."""


def _bounded_skill_content(content: str, limit: int, source_file: Path) -> str:
    """Bound injected skill text and identify the complete local source."""
    if len(content) <= limit:
        return content
    return (
        content[:limit]
        + f"\n\n[TRUNCATED — complete skill source: {source_file}]"
    )


def _load_required_step_skill(name: str) -> tuple[Path, str]:
    """Load a repo-tracked compatibility skill without the optional catalog."""
    skill_file = _REQUIRED_STEP_SKILL_FILES.get(name)
    try:
        if skill_file is None:
            raise FileNotFoundError(name)
        return skill_file, skill_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RequiredSkillUnavailableError(
            f"required delegated skill unavailable: {name}"
        ) from exc


def _extract_keywords(text: str, max_keywords: int = 15) -> list[str]:
    """Extract meaningful keywords from task description for search."""
    stop_words = frozenset({
        "the", "a", "an", "is", "are", "was", "were", "be", "been",
        "being", "have", "has", "had", "do", "does", "did", "will",
        "would", "could", "should", "may", "might", "shall", "can",
        "for", "and", "nor", "but", "or", "yet", "so", "at", "by",
        "in", "of", "on", "to", "up", "out", "off", "over", "under",
        "with", "from", "into", "about", "that", "this", "it", "its",
        "not", "no", "all", "each", "every", "both", "few", "more",
        "most", "other", "some", "such", "than", "too", "very",
    })
    words = re.findall(r"[a-zA-Z_]{3,}", text.lower())
    seen: set[str] = set()
    keywords: list[str] = []
    for w in words:
        if w not in stop_words and w not in seen:
            seen.add(w)
            keywords.append(w)
            if len(keywords) >= max_keywords:
                break
    return keywords


async def gather_resource_inventory(
    db: aiosqlite.Connection | None,
    memory_store: Any | None,
    retriever: Any | None,
    task_description: str,
) -> str:
    """Build rich resource context for the decomposer.

    Searches Genesis's memory system for everything relevant to the task:
    past executions, procedures, skills, observations. Returns formatted
    markdown for injection into the decomposition prompt.

    Never raises — each section degrades independently.
    """
    sections: list[str] = []
    keywords = _extract_keywords(task_description)

    # 1. Past task executions — what has Genesis done like this before?
    try:
        past = await _search_past_executions(retriever, task_description)
        if past:
            sections.append(past)
    except Exception:
        logger.debug("Resource discovery: past executions search failed", exc_info=True)

    # 2. Relevant procedures — distilled lessons from past experience
    try:
        procs = await _search_procedures(db, keywords)
        if procs:
            sections.append(procs)
    except Exception:
        logger.debug("Resource discovery: procedure search failed", exc_info=True)

    # 3. Available skills — specialized workflows
    try:
        skills = _load_skill_catalog()
        if skills:
            sections.append(skills)
    except Exception:
        logger.debug("Resource discovery: skill catalog load failed", exc_info=True)

    # 4. Relevant observations — one-off learnings not yet promoted
    try:
        obs = await _search_observations(retriever, task_description)
        if obs:
            sections.append(obs)
    except Exception:
        logger.debug("Resource discovery: observation search failed", exc_info=True)

    # 5. MCP tool categories — what the step sessions can access
    sections.append(
        "### MCP Tool Categories\n"
        "Step sessions have access to: memory (store/recall), "
        "health monitoring, outreach, recon, code analysis (Serena), "
        "browser automation, and standard CC tools "
        "(Read, Write, Edit, Bash, Grep, Glob, WebSearch, WebFetch)."
    )

    return "\n\n".join(sections) if sections else ""


async def _search_past_executions(
    retriever: Any | None,
    task_description: str,
) -> str | None:
    """Search episodic memory for past task executions."""
    if retriever is None:
        return None

    results = await retriever.recall(
        f"task execution: {task_description}",
        source="episodic",
        limit=_MAX_PAST_EXECUTIONS * 2,  # over-fetch, then filter
    )

    # Post-filter for task executor traces
    filtered = []
    for r in results:
        payload = getattr(r, "payload", {}) or {}
        if payload.get("source") == "task_executor":
            filtered.append(r)
            if len(filtered) >= _MAX_PAST_EXECUTIONS:
                break

    if not filtered:
        return None

    lines = ["### Past Task Executions"]
    for r in filtered:
        content = getattr(r, "content", "") or ""
        lines.append(f"- {content[:_MAX_CHARS_PER_RESULT]}")
    return "\n".join(lines)


async def _search_procedures(
    db: aiosqlite.Connection | None,
    keywords: list[str],
) -> str | None:
    """Search procedural memory for relevant procedures."""
    if db is None or not keywords:
        return None

    from genesis.learning.procedural.matcher import find_relevant

    matches = await find_relevant(
        db, keywords, min_confidence=0.2, limit=_MAX_PROCEDURES,
    )

    if not matches:
        return None

    lines = ["### Relevant Procedures"]
    for m in matches:
        steps_str = ""
        if m.steps:
            steps_str = f" Steps: {', '.join(m.steps[:3])}"
            if len(m.steps) > 3:
                steps_str += f" (+{len(m.steps) - 3} more)"
        failure_str = ""
        if m.failure_modes:
            failure_str = f" Known failures: {len(m.failure_modes)}"
        lines.append(
            f"- **{m.task_type}** ({m.confidence:.0%}): "
            f"{m.principle or 'no description'}{steps_str}{failure_str}"
        )
    return "\n".join(lines)


async def _search_observations(
    retriever: Any | None,
    task_description: str,
) -> str | None:
    """Search for relevant observations and learnings."""
    if retriever is None:
        return None

    results = await retriever.recall(
        task_description,
        source="episodic",
        limit=_MAX_OBSERVATIONS * 3,  # Over-fetch, then filter
    )

    # Filter for observation-type memories (not task traces)
    filtered = []
    for r in results:
        payload = getattr(r, "payload", {}) or {}
        source = payload.get("source", "")
        if source and source != "task_executor":
            filtered.append(r)
            if len(filtered) >= _MAX_OBSERVATIONS:
                break

    if not filtered:
        return None

    lines = ["### Relevant Observations & Learnings"]
    for r in filtered:
        content = getattr(r, "content", "") or ""
        lines.append(f"- {content[:_MAX_CHARS_PER_RESULT]}")
    return "\n".join(lines)


def _load_skill_catalog() -> str | None:
    """Load skill catalog and format as resource list."""
    if not _catalog_path().exists():
        return None

    try:
        data = json.loads(_catalog_path().read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None

    all_skills = [
        skill for skill in data.get("tier1", []) + data.get("tier2", [])
        if skill.get("disable-model-invocation") is not True
    ]
    if not all_skills:
        return None

    lines = ["### Available Skills"]
    for skill in all_skills:
        name = skill.get("name", "unknown")
        desc = skill.get("description", "")
        tier = skill.get("tier", "?")
        tier_label = f"T{tier}" if tier in (1, 2) else ""
        lines.append(f"- **{name}** [{tier_label}]: {desc[:120]}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Step-level resource loading (full content for assigned resources)
# ---------------------------------------------------------------------------

_skill_catalog_cache: dict | None = None
_skill_name_index: dict[str, dict] | None = None
_skill_catalog_cache_path: Path | None = None


def _get_skill_catalog() -> dict:
    """Load and cache skill catalog."""
    global _skill_catalog_cache, _skill_name_index, _skill_catalog_cache_path
    cat_path = _catalog_path()
    if _skill_catalog_cache is not None and (
        _skill_catalog_cache_path is None or _skill_catalog_cache_path == cat_path
    ):
        return _skill_catalog_cache
    try:
        data = json.loads(
            cat_path.read_text(encoding="utf-8"),
        )
        if not isinstance(data, dict):
            return {}
        # Build name index for O(1) lookup
        _skill_name_index = {}
        for tier in ("tier1", "tier2"):
            entries = data.get(tier, [])
            for skill in entries if isinstance(entries, list) else []:
                name = skill.get("name") if isinstance(skill, dict) else None
                if isinstance(name, str):
                    _skill_name_index[name.lower()] = skill
        _skill_catalog_cache = data
        _skill_catalog_cache_path = cat_path
        return _skill_catalog_cache
    except (ValueError, OSError, RecursionError):
        pass
    return {}


def _find_skill_path(name: str) -> Path | None:
    """Find the filesystem path for a skill by name."""
    _get_skill_catalog()  # Ensure index is populated
    if _skill_name_index is None:
        return None
    skill = _skill_name_index.get(name.lower())
    if skill is None:
        return None
    path_str = skill.get("path", "")
    if not path_str:
        return None
    # Paths in catalog are relative to repo root, or absolute to skill library
    full = (_REPO_ROOT / path_str).resolve()
    repo_root = _REPO_ROOT.resolve()
    # Guard against path traversal via poisoned catalog
    if full.is_relative_to(repo_root) and full.is_dir():
        return full
    # For absolute catalog paths, accept when under genesis_home / skill-library.
    # Resolve the library too: GENESIS_HOME (or ~/.genesis) can be a symlink, and
    # `full` is already resolved, so an unresolved library would refuse a path
    # that really is inside it.
    if Path(path_str).is_absolute():
        genesis_skill_lib = (genesis_home() / "skill-library").resolve()
        if full.is_relative_to(genesis_skill_lib) and full.is_dir():
            return full
    return None


async def load_step_resources(
    db: aiosqlite.Connection | None,
    step: dict,
) -> str | None:
    """Load full resource content for a step's assigned resources.

    Reads SKILL.md files and procedure details for resources the
    decomposer assigned to this step. Returns formatted markdown
    or None if no resources assigned.
    """
    parts: list[str] = []

    # Load assigned skills
    for skill_name in step.get("skills", []):
        if not isinstance(skill_name, str):
            continue
        _get_skill_catalog()
        delegated_name = _LEGACY_STEP_SKILL_DELEGATES.get(skill_name.lower())
        # Apply before either loading path, including required delegation.
        if any(
            (_skill_name_index or {}).get(name, {}).get("disable-model-invocation") is True
            for name in (skill_name.lower(), delegated_name) if name
        ):
            continue
        if delegated_name:
            skill_file, content = _load_required_step_skill(skill_name.lower())
            injected = _bounded_skill_content(
                content, _MAX_SKILL_CONTENT_CHARS, skill_file,
            )
            parts.append(
                f"### Skill: {skill_name} (full skill dir: {skill_file.parent})\n\n"
                f"{injected}"
            )
            delegated_file, delegated_content = _load_required_step_skill(delegated_name)
            delegated_injected = _bounded_skill_content(
                delegated_content,
                _MAX_DELEGATED_SKILL_CONTENT_CHARS,
                delegated_file,
            )
            parts.append(
                f"### Delegated method: {delegated_name}\n\n"
                f"{delegated_injected}"
            )
            continue
        skill_path = _find_skill_path(skill_name)
        if skill_path is None:
            logger.warning("Skill '%s' not found in catalog", skill_name)
            continue
        resolved_skill_dir = skill_path.resolve()
        for md_name in ("SKILL.md", "skill.md", "README.md"):
            md_file = skill_path / md_name
            if not md_file.exists():
                continue
            try:
                resolved_md = md_file.resolve()
            except OSError:
                logger.warning("Refusing unreadable skill file %s", md_file)
                break
            if not resolved_md.is_relative_to(resolved_skill_dir) or not resolved_md.is_file():
                logger.warning(
                    "Refusing skill file %s resolving outside %s",
                    md_file,
                    resolved_skill_dir,
                )
                break
            try:
                content = resolved_md.read_text(encoding="utf-8", errors="replace")
                injected = _bounded_skill_content(
                    content, _MAX_SKILL_CONTENT_CHARS, resolved_md,
                )
                parts.append(
                    f"### Skill: {skill_name} (full skill dir: {resolved_skill_dir})\n\n"
                    f"{injected}"
                )
            except OSError:
                logger.debug("Failed to read skill file %s", resolved_md)
            break

    # Load assigned procedures
    for proc_type in step.get("procedures", []):
        if not isinstance(proc_type, str) or db is None:
            continue
        try:
            from genesis.learning.procedural.matcher import find_relevant

            matches = await find_relevant(db, [proc_type], min_confidence=0.1, limit=1)
            if matches:
                m = matches[0]
                steps_text = "\n".join(f"  {i+1}. {s}" for i, s in enumerate(m.steps or []))
                parts.append(
                    f"### Procedure: {m.task_type}\n"
                    f"**Principle:** {m.principle}\n"
                    f"**Confidence:** {m.confidence:.0%}\n"
                    f"**Steps:**\n{steps_text}"
                )
        except Exception:
            logger.debug("Failed to load procedure '%s'", proc_type, exc_info=True)

    if not parts:
        return None
    return "\n\n".join(parts)
