#!/usr/bin/env python3
"""Generate a compact skill catalog from skill directories.

Scans Tier 1 (.claude/skills/) and Tier 2 directories for SKILL.md or skill
definition files.  Extracts name + one-line description.  Writes to
~/.genesis/skill_catalog.json.

Tier 2 sources (skill library):
  - src/genesis/skills/  — repo-versioned domain skills
  - ~/.genesis/skill-library/ — user-added ad-hoc skills
"""
from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - pyyaml is a declared dependency
    yaml = None  # type: ignore[assignment]

if yaml is not None:

    class _FrontmatterLoader(yaml.SafeLoader):
        """SafeLoader that loads every plain scalar as a STRING and FORBIDS YAML
        aliases (a lone anchor with no alias is harmless). Skill frontmatter is
        flat text (name/description/keywords) and never legitimately uses
        anchors — refusing aliases at the composer closes the alias-multiplication
        DoS class at the source (billion-laughs expansion, and ``*a``-multiplied
        large scalars — a crafted skill-library/plugin ``SKILL.md`` could
        otherwise exhaust memory during the hourly catalog refresh). Clearing the
        implicit resolvers keeps authored spellings verbatim (off/007/0x10/12:30
        stay strings); explicit ``!!python/*`` tags are still refused
        (SafeLoader). Any alias raises → the caller falls back to the bounded
        legacy parse."""

        def compose_node(self, parent, index):
            if self.check_event(yaml.events.AliasEvent):
                event = self.peek_event()
                raise yaml.composer.ComposerError(
                    None,
                    None,
                    "aliases are not allowed in skill frontmatter",
                    event.start_mark,
                )
            return super().compose_node(parent, index)

    # Own (empty) resolver map — never mutate SafeLoader's shared class attr.
    _FrontmatterLoader.yaml_implicit_resolvers = {}
else:  # pragma: no cover - pyyaml is a declared dependency
    _FrontmatterLoader = None

REPO_ROOT = Path(__file__).resolve().parent.parent
TIER1_DIR = REPO_ROOT / ".claude" / "skills"


def _configured_genesis_home() -> Path:
    """Resolve the configured Genesis home directory, matching ``genesis.env.genesis_home()``."""
    try:
        from genesis.env import genesis_home

        return genesis_home()
    except ImportError:
        raw = os.environ.get("GENESIS_HOME", "").strip()
        if raw:
            return Path(raw).expanduser()
        return Path.home() / ".genesis"


def _default_tier2_dirs() -> list[Path]:
    return [
        REPO_ROOT / "src" / "genesis" / "skills",
        _configured_genesis_home() / "skill-library",
    ]


def _default_catalog_path() -> Path:
    return _configured_genesis_home() / "skill_catalog.json"


TIER2_DIRS = _default_tier2_dirs()
CATALOG_PATH = _default_catalog_path()
_INITIAL_TIER2_DIRS = list(TIER2_DIRS)
_INITIAL_CATALOG_PATH = CATALOG_PATH


def _active_tier2_dirs() -> list[Path]:
    if TIER2_DIRS != _INITIAL_TIER2_DIRS:
        return list(TIER2_DIRS)
    return _default_tier2_dirs()


def _active_catalog_path() -> Path:
    if CATALOG_PATH != _INITIAL_CATALOG_PATH:
        return CATALOG_PATH
    return _default_catalog_path()

# Real skill frontmatters are <5 KB. Above this, skip the YAML parse and use the
# linear legacy regex: a crafted mapping-heavy frontmatter (e.g. 100k `x: y`
# entries) makes yaml.load materialize a huge object graph (~275x RSS
# amplification measured), which could OOM the detached hourly catalog refresh.
# The bound is on `len(block)` — CHARACTERS, a sufficient proxy for graph size
# (exact byte count is irrelevant to the amplification risk).
_MAX_FRONTMATTER_CHARS = 65_536


# The instruction-file names a skill directory may use, in precedence order.
# Module-level so consumers can IMPORT it instead of restating it: a second
# hand-written copy is how a future fourth spelling gets handled in one place
# and silently missed in the other (export_agents_md.py publishes these names
# in the portable inventory, where a wrong path fails for an external client).
SKILL_MARKERS = ("SKILL.md", "skill.md", "README.md")


def _extract_skill_info(skill_dir: Path) -> dict | None:
    """Extract name and description from a skill directory.

    Looks for SKILL.md with YAML frontmatter, or any .md file with a
    name/description pattern.
    """
    for md_name in SKILL_MARKERS:
        md_file = skill_dir / md_name
        if md_file.exists():
            try:
                content = md_file.read_text(encoding="utf-8", errors="replace")
                return _parse_frontmatter(content, fallback_name=skill_dir.name)
            except Exception:
                continue

    # Fallback: use directory name
    return {"name": skill_dir.name, "description": "", "keywords": []}


def _normalize_desc(value: object) -> str:
    """Collapse a scalar (folded/literal/plain/quoted) to one scannable line."""
    if value is None:
        return ""
    return " ".join(str(value).split())


# The fallback reads ``disable-model-invocation`` exactly as the YAML path does
# (``_parse_frontmatter``: bool True, or the string "true" in any case), for every
# spelling YAML gives that answer: a quoted or spaced top-level key, a quoted or
# padded value, ``!!bool true|yes|on``, ``!!str true``, a trailing comment, and a
# block scalar or next-line value. ``yes``/``on``/``1`` untagged stay strings or
# ints under the loader, so they are not manual on either path.
_MANUAL_KEY_RE = re.compile(
    r"""^["']?disable-model-invocation["']?[ \t]*:(.*)$""",
    re.MULTILINE | re.IGNORECASE,
)
_BLOCK_INDICATORS = frozenset({"", "|", "|-", "|+", ">", ">-", ">+"})


def _normalize_frontmatter_text(content: str) -> str:
    """Drop a UTF-8 byte-order mark and normalise line endings to ``\n``.

    A BOM before ``---`` hides the whole frontmatter (and with it the
    manual-only flag) from both parsers, and a ``\r`` before the newline
    defeats the fallback's line-anchored patterns. ``Path.read_text`` already
    normalises newlines but keeps a BOM; other callers may pass either.
    """
    return content.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _legacy_manual_only(frontmatter: str) -> bool:
    """The fallback parser's read of ``disable-model-invocation``.

    Matches the YAML path's answer for the spellings listed above
    ``_MANUAL_KEY_RE``; anything else (another tag, an unquoted ``yes``) is
    not manual, as it is not on the YAML path.
    """
    match = _MANUAL_KEY_RE.search(frontmatter)
    if match is None:
        return False
    value = match.group(1).split("#", 1)[0].strip()
    if value in _BLOCK_INDICATORS:
        # Block scalar or a value on the next line: its first indented line.
        for line in frontmatter[match.end():].split("\n")[1:]:
            if not line.strip():
                continue
            if not line[:1].isspace():
                return False
            value = line.split("#", 1)[0].strip()
            break
        else:
            return False
    lowered = value.lower()
    if lowered.startswith("!!bool"):
        return lowered[len("!!bool"):].strip().strip("'\"").strip() in {"true", "yes", "on"}
    if lowered.startswith("!!str"):
        lowered = lowered[len("!!str"):].strip()
    elif lowered.startswith("!!"):
        return False
    return lowered.strip("'\"").strip() == "true"


def _parse_frontmatter(content: str, fallback_name: str = "") -> dict:
    """Parse name/description/keywords and optional manual-only metadata.

    Uses a real YAML parser (the bounded, alias-forbidding ``_FrontmatterLoader``)
    so descriptions with apostrophes, escaped quotes, inline comments, or
    multi-line/folded scalars are extracted EXACTLY as YAML defines them. The
    previous regex truncated at the first ``'``/``"``/newline; a hand-rolled
    string parser cannot match YAML's scalar semantics (blank-line folding,
    comment stripping, the full escape set), so we defer to yaml itself — the
    same choice ``export_agents_md.py`` already makes for the portable inventory.

    A real parser builds an object graph, so the DoS surface is closed two ways
    instead of "no graph": aliases are refused at the composer
    (``_FrontmatterLoader``), and an oversized block skips YAML for the linear
    legacy regex. Falls back to ``_parse_frontmatter_legacy`` when PyYAML is
    unavailable, the block exceeds the size cap, or it is not a valid YAML
    mapping.
    """
    content = _normalize_frontmatter_text(content)
    if content.startswith("---") and yaml is not None:
        end = content.find("\n---", 3)
        if end < 0:
            end = content.find("---", 3)
        if end > 0:
            block = content[3:end]
            if len(block) > _MAX_FRONTMATTER_CHARS:
                # Pathologically large frontmatter — the linear legacy regex
                # extracts the fields without building a YAML object graph.
                return _parse_frontmatter_legacy(content, fallback_name)
            try:
                loaded = yaml.load(block, Loader=_FrontmatterLoader)  # noqa: S506
            except Exception:
                # Any parse failure (YAMLError, RecursionError, …) routes to the
                # legacy fallback rather than silently dropping the description.
                loaded = None
            if isinstance(loaded, dict):
                # Metadata fields are TEXT. Accept only scalar (str) values and
                # scalar keyword elements; REJECT non-scalar structures BEFORE any
                # str() — recursively stringifying an alias tree can exhaust memory.
                raw_name = loaded.get("name")
                name = (
                    raw_name.strip()
                    if isinstance(raw_name, str) and raw_name.strip()
                    else fallback_name
                )
                raw_desc = loaded.get("description")
                description = (
                    _normalize_desc(raw_desc) if isinstance(raw_desc, str) else ""
                )
                kw = loaded.get("keywords")
                if isinstance(kw, (list, tuple)):
                    keywords = [
                        s for k in kw if isinstance(k, str) and (s := k.strip())
                    ]
                elif isinstance(kw, str):
                    keywords = [k.strip() for k in kw.split(",") if k.strip()]
                else:
                    keywords = []
                info = {
                    "name": name,
                    "description": description,
                    "keywords": keywords,
                }
                manual = loaded.get("disable-model-invocation")
                if manual is True or (isinstance(manual, str) and manual.strip().lower() == "true"):
                    info["disable-model-invocation"] = True
                return info
    # PyYAML unavailable, no frontmatter, oversized, or block not a mapping.
    return _parse_frontmatter_legacy(content, fallback_name)


def _parse_frontmatter_legacy(content: str, fallback_name: str = "") -> dict:
    """Degraded regex parse — the no-PyYAML / oversized-block / malformed-YAML
    fallback ONLY. Truncates descriptions at apostrophes/escaped quotes/newlines;
    ``_parse_frontmatter`` (YAML) is the real parser. Builds no object graph, so
    a pathologically large frontmatter cannot amplify memory here.
    """
    name = fallback_name
    description = ""
    keywords: list[str] = []
    manual_only = False
    content = _normalize_frontmatter_text(content)
    if content.startswith("---"):
        end = content.find("\n---", 3)
        if end < 0:
            end = content.find("---", 3)
        if end > 0:
            frontmatter = content[3:end]
            manual_only = _legacy_manual_only(frontmatter)
            name_match = re.search(r'name:\s*["\']?([^"\'\n]+)', frontmatter)
            if name_match:
                name = name_match.group(1).strip()
            desc_match = re.search(r'description:\s*["\']?([^"\'\n]+)', frontmatter)
            if desc_match:
                val = desc_match.group(1).strip()
                if val in (">", "|", ">-", "|-"):
                    # Folded/literal scalar: collect indented continuation lines.
                    lines = frontmatter[desc_match.end() :].split("\n")
                    parts: list[str] = []
                    for line in lines:
                        stripped = line.strip()
                        if not stripped:
                            if parts:
                                break
                            continue
                        if line.startswith("  ") or line.startswith("\t"):
                            parts.append(stripped)
                        elif parts:
                            break
                    description = " ".join(parts)
                else:
                    description = val
            kw_match = re.search(r"keywords:\s*\[([^\]]*)\]", frontmatter)
            if kw_match:
                keywords = [
                    k.strip().strip("'\"")
                    for k in kw_match.group(1).split(",")
                    if k.strip()
                ]
    info = {"name": name, "description": description, "keywords": keywords}
    if manual_only:
        info["disable-model-invocation"] = True
    return info


# SELF markers: the files that make a directory a skill IN ITS OWN RIGHT.
# Deliberately NARROWER than SKILL_MARKERS, which is the broader set of files
# that may DESCRIBE a skill. README.md is in the second set and not this one:
# a container of skills legitimately carries a README about the collection,
# and a plugin repo's docs/ or hooks/ directory may carry one too, so treating
# it as a self-marker would turn support directories into phantom skills.
_SELF_MARKERS = ("SKILL.md", "skill.md")

# A directory without a self-marker may be a container of real skills
# (e.g. gitnexus/<skill>/SKILL.md, or a plugin repo laid out as
# <plugin>/skills/<skill>/SKILL.md). These fixed-depth shapes detect that.
#
# DERIVED from _SELF_MARKERS rather than spelled out, because this glob and
# _has_own_skill_md answer the SAME question from opposite sides — "is the
# child a skill?" — and they disagreed: the glob matched only uppercase
# SKILL.md while _has_own_skill_md also accepted skill.md. A skill defined by
# skill.md below a container was therefore discovered as the CONTAINER,
# emitted with an empty marker, and aborted the whole AGENTS export at the
# render guard. One source, so the next spelling added cannot desynchronise
# them again.
_NESTED_SKILL_SHAPES = ("*/{m}", "skills/*/{m}", "*/skills/*/{m}")
_NESTED_SKILL_GLOBS = tuple(
    shape.format(m=marker) for shape in _NESTED_SKILL_SHAPES for marker in _SELF_MARKERS
)
# Recursion cap: tier dir = depth 0; deepest known layout is
# skill-library/<vendor>/<plugin>/skills/<skill>/SKILL.md (depth 3).
_MAX_SCAN_DEPTH = 3


def _has_own_skill_md(entry: Path) -> bool:
    """True if the directory is ITSELF a skill (has a SKILL.md/skill.md marker).

    Deliberately NARROWER than SKILL_MARKERS: README.md is excluded, because a
    CONTAINER of skills legitimately carries a README describing the
    collection, and counting it here would make that container look like a
    skill and shadow everything nested below it
    (test_scan_tier_container_readme_does_not_shadow_nested_skills pins this).

    README.md still reaches _extract_skill_info as a last-resort source for a
    LEAF directory, and still appears in the nested globs above, so a skill
    defined only by a README is discovered under its own name rather than
    collapsing into its parent. The asymmetry is the point: "does this
    directory define a skill?" and "can this file describe one?" are different
    questions, and only the second admits README.md.
    """
    return any((entry / marker).is_file() for marker in _SELF_MARKERS)


def _has_nested_skills(entry: Path) -> bool:
    """True if the directory contains skills nested below it."""
    return any(
        next(entry.glob(pattern), None) is not None
        for pattern in _NESTED_SKILL_GLOBS
    )


def _scan_tier(
    tier_dir: Path,
    tier_num: int,
    repo_root: Path | None,
    _depth: int = 0,
) -> list[dict]:
    """Scan a single tier directory for skills, recursing into containers.

    A child directory with its own SKILL.md is indexed as a skill. A child
    without one that holds nested SKILL.md files is a container — recurse
    and index the real skills instead of emitting a phantom entry for the
    container itself. Inside containers, directories with neither marker
    (plugin repos carry hooks/, scripts/, docs/) are skipped; at the top
    level they keep the name-only fallback entry.
    """
    results: list[dict] = []
    if not tier_dir.is_dir():
        return results

    for entry in sorted(tier_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if not _has_own_skill_md(entry):
            if _depth < _MAX_SCAN_DEPTH and _has_nested_skills(entry):
                results.extend(_scan_tier(entry, tier_num, repo_root, _depth + 1))
                continue
            if _depth > 0:
                # Support dir inside a container (hooks/, scripts/, …).
                continue
        info = _extract_skill_info(entry)
        if info:
            info["tier"] = tier_num
            if repo_root and entry.is_relative_to(repo_root):
                info["path"] = str(entry.relative_to(repo_root))
            else:
                info["path"] = str(entry)
            results.append(info)
    return results


def generate_catalog() -> dict:
    """Scan skill directories and build the catalog."""
    tier1 = _scan_tier(TIER1_DIR, 1, REPO_ROOT)
    seen_names = {s["name"].lower() for s in tier1}

    tier2: list[dict] = []
    for t2_dir in _active_tier2_dirs():
        for skill in _scan_tier(t2_dir, 2, REPO_ROOT):
            # Deduplicate (case-insensitive): skip if name exists in Tier 1
            # or was already added from another Tier 2 directory
            if skill["name"].lower() not in seen_names:
                tier2.append(skill)
                seen_names.add(skill["name"].lower())

    return {
        "tier1": tier1,
        "tier2": tier2,
        "generated_at": datetime.now(UTC).isoformat(),
    }


def main() -> None:
    catalog = generate_catalog()
    catalog_path = _active_catalog_path()

    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: the injection hook reads this file on every prompt and
    # regeneration now runs detached in the background — a reader must never
    # see a half-written catalog.
    tmp_path = catalog_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(catalog, indent=2), encoding="utf-8")
    tmp_path.replace(catalog_path)

    total = len(catalog["tier1"]) + len(catalog["tier2"])
    print(
        f"Skill catalog generated: {len(catalog['tier1'])} Tier 1, "
        f"{len(catalog['tier2'])} Tier 2 ({total} total)"
    )
    print(f"Written to: {catalog_path}")


if __name__ == "__main__":
    main()
