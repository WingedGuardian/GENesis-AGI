"""Config file viewer and editor routes.

Serves three categories of editable files:
  - Identity markdown (SOUL.md, CONVERSATION.md, etc.) from src/genesis/identity/
  - YAML configs (autonomy.yaml, outreach.yaml, etc.) from config/
  - Auto-memory files (project_*.md, feedback_*.md, etc.) from ~/.claude/projects/
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import yaml
from flask import jsonify, request

from genesis.dashboard._blueprint import blueprint
from genesis.env import cc_project_dir
from genesis.identity import paths as identity_paths
from genesis.util.resolve import resolve_refusing_loops

logger = logging.getLogger(__name__)

_CATEGORY_PREFIXES = {
    "REFLECTION": "reflection",
    "SELF_ASSESSMENT": "reflection",
    "QUALITY_CALIBRATION": "reflection",
    "LIGHT_TEMPLATE": "reflection",
    "MICRO_TEMPLATE": "reflection",
    "INBOX_EVALUATE": "triage",
    "TRIAGE_CALIBRATION": "triage",
    "SOUL": "identity",
    "USER": "identity",
    "CONVERSATION": "identity",
}

_YAML_CATEGORIES = {
    "autonomy": "system",
    "resilience": "system",
    "protected_paths": "system",
    "guardian": "system",
    "model_routing": "routing",
    "model_profiles": "routing",
    "outreach": "outreach",
    "inbox_monitor": "inbox",
    "tts": "channels",
    "content_sanitization": "security",
    "recon_schedules": "recon",
    "recon_sources": "recon",
    "recon_watchlist": "recon",
    "procedure_triggers": "learning",
}

_REPO_ROOT = Path(__file__).resolve().parents[4]
_GENESIS_ROOT = _REPO_ROOT / "src" / "genesis"
_CONFIG_DIR = _REPO_ROOT / "config"
_IDENTITY_DIR = _GENESIS_ROOT / "identity"
_SKILLS_DIR = _GENESIS_ROOT / "skills"
_MEMORY_DIR = Path.home() / ".claude" / "projects" / cc_project_dir() / "memory"


def _categorize_identity(filename: str) -> str:
    name_no_ext = filename.rsplit(".", 1)[0] if "." in filename else filename
    for prefix, category in _CATEGORY_PREFIXES.items():
        if name_no_ext.startswith(prefix):
            return category
    return "identity"


def _categorize_memory(filename: str) -> str:
    stem = filename.rsplit(".", 1)[0] if "." in filename else filename
    if stem.startswith("feedback_"):
        return "memory-feedback"
    if stem.startswith("project_"):
        return "memory-project"
    if stem.startswith("user_"):
        return "memory-user"
    if stem == "MEMORY":
        return "memory-index"
    return "memory-reference"


def _memory_index() -> Path | None:
    """The resolved memory index, or None when it cannot be resolved (a symlink
    loop)."""
    try:
        return resolve_refusing_loops(_MEMORY_DIR / "MEMORY.md")
    except (OSError, RuntimeError):
        return None


@blueprint.route("/api/genesis/config-files")
def config_files():
    """Return list of all editable config, identity, and memory files."""
    results: list[dict] = []

    # Identity markdown files
    if _IDENTITY_DIR.is_dir():
        for p in sorted(_IDENTITY_DIR.glob("*.md")):
            if p.is_file() and p.stem == p.stem.upper():
                results.append({
                    "path": str(p.resolve()),
                    "name": p.name,
                    "category": _categorize_identity(p.name),
                    "editable": True,
                    "syntax": "markdown",
                })

    # Skills files
    if _SKILLS_DIR.is_dir():
        for p in sorted(_SKILLS_DIR.rglob("SKILL.md")):
            if p.is_file():
                results.append({
                    "path": str(p.resolve()),
                    "name": p.parent.name + "/" + p.name,
                    "category": "skills",
                    "editable": False,
                    "syntax": "markdown",
                })
        for p in sorted(_SKILLS_DIR.glob("*.md")):
            if p.is_file() and p.stem == p.stem.upper():
                results.append({
                    "path": str(p.resolve()),
                    "name": p.name,
                    "category": "skills",
                    "editable": False,
                    "syntax": "markdown",
                })

    # CLAUDE.md (read-only)
    claude_md = _REPO_ROOT / "CLAUDE.md"
    if claude_md.is_file():
        results.append({
            "path": str(claude_md.resolve()),
            "name": "CLAUDE.md",
            "category": "identity",
            "editable": False,
            "syntax": "markdown",
        })

    # YAML config files
    if _CONFIG_DIR.is_dir():
        for p in sorted(_CONFIG_DIR.glob("*.yaml")):
            if p.is_file():
                results.append({
                    "path": str(p.resolve()),
                    "name": p.name,
                    "category": _YAML_CATEGORIES.get(p.stem, "config"),
                    "editable": p.stem != "protected_paths",
                    "syntax": "yaml",
                })
        for sub in ("behavioral_rules", "research-profiles"):
            sub_dir = _CONFIG_DIR / sub
            if sub_dir.is_dir():
                for p in sorted(sub_dir.glob("*.yaml")):
                    if p.is_file():
                        results.append({
                            "path": str(p.resolve()),
                            "name": f"{sub}/{p.name}",
                            "category": _YAML_CATEGORIES.get(p.stem, "config"),
                            "editable": True,
                            "syntax": "yaml",
                        })

    # Auto-memory files
    if _MEMORY_DIR.is_dir():
        index = _memory_index()
        for p in sorted(_MEMORY_DIR.glob("*.md")):
            if p.is_file() and not p.name.startswith("."):
                results.append({
                    "path": str(p.resolve()),
                    "name": f"memory/{p.name}",
                    "category": _categorize_memory(p.name),
                    "editable": True,
                    # By path, as the delete route refuses it: a link to
                    # the index is not deletable either.
                    "deletable": index is not None and p.resolve() != index,
                    "syntax": "markdown",
                })

    return jsonify(results)


def _layer_name(name: str) -> str | None:
    """The resolver's own key for *name* when it is a LAYER identity file
    (CONVERSATION.md, STEERING.md); the request string never reaches a path."""
    for key, policy in identity_paths.POLICY.items():
        if key == name and policy == identity_paths.LAYER:
            return key
    return None


def _misspelled_layer(name: str) -> bool:
    """A LAYER or local-layer file asked for under a path prefix.

    The identity resolvers key on the last path segment, so ``x/STEERING.md``
    would otherwise reach the tracked file and skip the layer path entirely.
    """
    if name.startswith("memory/"):
        return False  # auto-memory files resolve in the memory directory first
    base = name.rsplit("/", 1)[-1]
    return name != base and (bool(_layer_name(base)) or base.endswith(".local.md"))


def _version(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


@blueprint.route("/api/genesis/config-files/<path:name>")
def config_file_content(name: str):
    """Return the content of a config, identity, or memory file.

    A LAYER identity file (CONVERSATION.md, STEERING.md) returns the text the
    model reads (the shipped file plus this install's ``<stem>.local.md``),
    with a ``version`` a save must send back.
    """
    if _misspelled_layer(name):
        return jsonify({"error": "name the identity file without a path prefix"}), 403
    layer = _layer_name(name)
    if layer:
        name = layer
        try:
            # The non-blocking regular-file reads first, so a symlink or FIFO at
            # the shipped or local path is refused before the resolver opens it.
            identity_paths.read_regular(_IDENTITY_DIR / name)
            identity_paths.read_regular(identity_paths.local_path(name, _IDENTITY_DIR))
            content = identity_paths.read_identity(name, _IDENTITY_DIR)
        except Exception as exc:
            logger.error("Failed to read identity file %s: %s", name, exc, exc_info=True)
            return jsonify({"name": name, "content": "(failed to read file)"}), 500
        if content is None:
            return jsonify({"error": "not found"}), 404
        return jsonify({
            "name": name,
            "path": str(identity_paths.local_path(name, _IDENTITY_DIR)),
            "content": content,
            "syntax": "markdown",
            "version": _version(content),
        })
    target, syntax = _resolve_file(name)
    if target is None:
        return jsonify({"error": "not found"}), 404
    try:
        content = target.read_text(encoding="utf-8")
        return jsonify({
            "name": name,
            "path": str(target.resolve()),
            "content": content,
            "syntax": syntax,
        })
    except Exception as exc:
        logger.error("Failed to read config file %s: %s", name, exc, exc_info=True)
        return jsonify({"name": name, "content": "(failed to read file)"}), 500


@blueprint.route("/api/genesis/config-files/<path:name>", methods=["PUT"])
def config_file_update(name: str):
    """Update a config, identity, or memory file with validation."""
    if name == "CLAUDE.md":
        return jsonify({"error": "CLAUDE.md cannot be edited via dashboard"}), 403

    data = request.get_json(silent=True)
    if not data or "content" not in data:
        return jsonify({"error": "missing 'content' in request body"}), 400

    content = data["content"]
    if not isinstance(content, str):
        return jsonify({"error": "'content' must be a string"}), 400
    if len(content) > 1_000_000:
        return jsonify({"error": "content too large (max 1MB)"}), 413

    if _misspelled_layer(name):
        return jsonify({"error": "name the identity file without a path prefix"}), 403
    if name.endswith(".local.md") and not name.startswith("memory/"):
        return jsonify({"error": "edit the shipped file's name; its local layer is written for you"}), 403
    layer = _layer_name(name)
    if layer:
        return _save_layer(layer, content, data.get("version"))

    target, allowed_dir = _resolve_file_for_write(name)

    if target is None or allowed_dir is None:
        return jsonify({"error": "file not found"}), 404
    if not target.resolve().is_relative_to(allowed_dir.resolve()):
        return jsonify({"error": "path traversal blocked"}), 403

    # YAML validation
    if name.endswith(".yaml"):
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            if mark:
                detail = f"line {mark.line + 1}, col {mark.column + 1}: {exc.problem}"
            else:
                detail = str(exc)
            return jsonify({"error": f"Invalid YAML: {detail}"}), 422

    try:
        target.write_text(content, encoding="utf-8")
        return jsonify({"status": "ok", "name": name, "path": str(target.resolve())})
    except Exception as exc:
        logger.error("Failed to write config file %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "write failed"}), 500


def _save_layer(name: str, content: str, version: object):
    """Save an edit to a LAYER identity file into its ``<stem>.local.md``.

    The tracked file is never written. The edit is stored as the layer that
    makes the file resolve to *content* (``identity_paths.layer_for``), under
    the identity directory's lock, which the steering writer also takes. A save
    whose ``version`` is not the text's current one is refused, so a rule
    captured while the editor was open is never silently dropped.
    """
    shipped = _IDENTITY_DIR / name
    local = identity_paths.local_path(name, _IDENTITY_DIR)
    try:
        with identity_paths.locked(_IDENTITY_DIR):
            # Regular-file reads first: a symlink or FIFO is refused before the
            # resolver opens it, so the lock is never held across a blocking read.
            existing = identity_paths.read_regular(local)
            default = identity_paths.read_regular(shipped)
            current = identity_paths.read_identity(name, _IDENTITY_DIR)
            if version != _version(current):
                return jsonify({
                    "error": f"{name} changed since you opened it; reload it and edit again",
                }), 409
            if content == current:
                # Nothing changed: write nothing, and the layer keeps its kind.
                layer, saved = existing or "", current
            else:
                pinned = existing is not None and identity_paths.is_replace(existing)
                try:
                    layer = identity_paths.layer_for(name, default, content, pinned=pinned)
                except ValueError:
                    return jsonify({
                        "error": f"an empty {name} would drop every shipped line; remove text selectively",
                    }), 422
                if layer or existing is not None:
                    identity_paths.write_atomic(local, layer)
                saved = identity_paths.read_identity(name, _IDENTITY_DIR)
    except Exception as exc:
        logger.error("Failed to save identity layer %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "write failed"}), 500
    logger.info("Dashboard saved %s into %s (%d chars)", name, local.name, len(layer))
    return jsonify({
        "status": "ok",
        "name": name,
        "path": str(local),
        "version": _version(saved),
        "content": saved,
        "replaced": identity_paths.is_replace(layer),
    })


@blueprint.route("/api/genesis/config-files/<path:name>", methods=["DELETE"])
def config_file_delete(name: str):
    """Move an auto-memory file to the Genesis trash (#2926); never MEMORY.md."""
    if not name.startswith("memory/"):
        return jsonify({"error": "only memory files can be deleted"}), 403

    mem_name = name[len("memory/"):]
    target = _MEMORY_DIR / mem_name
    if not target.is_file():
        return jsonify({"error": "file not found"}), 404
    if not target.resolve().is_relative_to(_MEMORY_DIR.resolve()):
        return jsonify({"error": "path traversal blocked"}), 403
    # Validate and trash ONE spelling: the parent resolved, the leaf kept (a
    # symlink is trashed as the link). Memory files live directly in the
    # memory directory; anything else (a subdirectory, "<link>/..") is refused,
    # because the trash collapses ".." as text while the filesystem follows the
    # link first, so the checked file and the trashed one could differ.
    try:
        target = target.parent.resolve() / target.name
    except (OSError, RuntimeError):
        return jsonify({"error": "path traversal blocked"}), 403
    if target.name in ("", ".", "..") or target.parent != _MEMORY_DIR.resolve():
        return jsonify({"error": "path traversal blocked"}), 403
    # The index is not deletable (the listing marks it so); compare paths, not
    # strings, so "memory/./MEMORY.md" is refused too. An index that cannot be
    # resolved refuses every delete rather than guess.
    index = _memory_index()
    if index is None or target.resolve() == index:
        return jsonify({"error": "MEMORY.md cannot be deleted"}), 403

    from genesis.trash import TrashRefused, trash

    try:
        # The unresolved path: a symlink goes to the trash as the link.
        stone = trash(target, reason="dashboard memory file delete", caller="dashboard.config.memory_delete")
        return jsonify({"status": "ok", "name": name, "trash_entry": stone.entry_id})
    except TrashRefused as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as exc:
        logger.error("Failed to delete memory file %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "delete failed"}), 500


def _resolve_file(name: str) -> tuple[Path | None, str]:
    """Resolve a file name to its path and syntax mode. Returns (path, syntax) or (None, '')."""
    # CLAUDE.md
    if name == "CLAUDE.md":
        p = _REPO_ROOT / "CLAUDE.md"
        return (p, "markdown") if p.is_file() else (None, "")

    # YAML config files
    if name.endswith(".yaml"):
        candidate = _CONFIG_DIR / name
        if candidate.is_file() and candidate.resolve().is_relative_to(_CONFIG_DIR.resolve()):
            return candidate, "yaml"
        return None, ""

    # Auto-memory files
    if name.startswith("memory/"):
        mem_name = name[len("memory/"):]
        candidate = _MEMORY_DIR / mem_name
        if candidate.is_file() and candidate.resolve().is_relative_to(_MEMORY_DIR.resolve()):
            return candidate, "markdown"
        return None, ""

    # Skills files
    if "/" in name:
        candidate = _SKILLS_DIR / name
        if candidate.is_file() and candidate.resolve().is_relative_to(_SKILLS_DIR.resolve()):
            return candidate, "markdown"

    # Identity files (fallback search)
    basename = name.split("/")[-1]
    for search_dir in [_IDENTITY_DIR, _SKILLS_DIR]:
        if not search_dir.is_dir():
            continue
        for p in search_dir.rglob(basename):
            if identity_paths.STAGING_DIR in p.relative_to(search_dir).parts:
                continue  # write_atomic's private scratch, never a file to open
            if p.is_file() and p.name == basename and p.resolve().is_relative_to(search_dir.resolve()):
                return p, "markdown"

    return None, ""


_READONLY_CONFIGS = frozenset({
    "protected_paths.yaml",
    "autonomy.yaml",
    "guardian.yaml",
    "content_sanitization.yaml",
    "model_profiles.yaml",
    "model_routing.yaml",
    "recon_watchlist.yaml",
})


def _resolve_file_for_write(name: str) -> tuple[Path | None, Path | None]:
    """Resolve a file name to (target_path, allowed_directory) for write operations."""
    if name.endswith(".yaml"):
        basename = name.split("/")[-1]
        if basename in _READONLY_CONFIGS:
            return None, None  # blocked — matches MCP settings readonly policy
        candidate = _CONFIG_DIR / name
        if candidate.is_file():
            return candidate, _CONFIG_DIR
        return None, None

    if name.startswith("memory/"):
        mem_name = name[len("memory/"):]
        candidate = _MEMORY_DIR / mem_name
        if candidate.is_file():
            return candidate, _MEMORY_DIR
        return None, None

    # Identity files — allow EDITING an existing file, or CREATING one that ships
    # only as a ``.example`` seed (e.g. USER.md: gitignored + per-install, so a
    # fresh box has no USER.md to edit, only USER.md.example). The ``.example``
    # sibling is the whitelist signal: only a file the repo already seeds can be
    # created from the web — never an arbitrary new identity file. ``basename`` is
    # the last path segment (no slashes), and the caller re-checks
    # ``is_relative_to`` on the resolved target, so this cannot escape the dir.
    basename = name.split("/")[-1]
    candidate = _IDENTITY_DIR / basename
    if candidate.is_file():
        return candidate, _IDENTITY_DIR
    example = _IDENTITY_DIR / f"{basename}.example"
    if example.is_file() and candidate.parent.resolve() == _IDENTITY_DIR.resolve():
        return candidate, _IDENTITY_DIR
    return None, None


@blueprint.route("/api/genesis/subsystems")
def subsystems_list():
    """Return list of subsystem names from the Subsystem enum."""
    from genesis.observability.types import Subsystem

    return jsonify(sorted(s.value for s in Subsystem))
