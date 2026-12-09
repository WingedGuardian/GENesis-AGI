"""Config file viewer and editor routes.

Serves three categories of editable files:
  - Identity markdown (SOUL.md, CONVERSATION.md, etc.) from src/genesis/identity/
  - YAML configs (autonomy.yaml, outreach.yaml, etc.) from config/
  - Auto-memory files (project_*.md, feedback_*.md, etc.) from ~/.claude/projects/
"""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from flask import jsonify, request

from genesis.dashboard import _identity_layer as identity_layer
from genesis.dashboard import _yaml_editor, auth
from genesis.dashboard._blueprint import _async_route, blueprint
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

    # Each YAML file is listed once under its shipped name.
    for pattern in ("*.yaml", "behavioral_rules/*.yaml", "research-profiles/*.yaml"):
        for path in sorted(_CONFIG_DIR.glob(pattern)):
            name = path.relative_to(_CONFIG_DIR).as_posix()
            try:
                edit = _yaml_editor.resolve(_CONFIG_DIR, name)
            except (OSError, ValueError, RuntimeError):
                continue
            if edit is not None:
                results.append({
                    "path": str(edit.target or edit.base),
                    "name": name,
                    "category": _YAML_CATEGORIES.get(path.stem, "config"),
                    "editable": edit.target is not None,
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
    return identity_layer.layer_key(name)


def _misspelled_layer(name: str) -> bool:
    """A LAYER or local-layer file asked for under a path prefix.

    The identity resolvers key on the last path segment, so ``x/STEERING.md``
    would otherwise reach the tracked file and skip the layer path entirely.
    """
    if name.startswith("memory/"):
        return False  # auto-memory files resolve in the memory directory first
    base = name.rsplit("/", 1)[-1]
    return name != base and (bool(_layer_name(base)) or base.endswith(".local.md"))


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
        body, status = identity_layer.read_layer(_IDENTITY_DIR, layer)
        if status == 200:
            body["syntax"] = "markdown"
        return jsonify(body), status
    if name.endswith(".yaml"):
        return _read_yaml_file(name)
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
    if not isinstance(data, dict) or "content" not in data:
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
        body, status = identity_layer.save_layer(_IDENTITY_DIR, layer, content, data.get("version"))
        return jsonify(body), status

    if name.endswith(".yaml"):
        return _save_yaml_file(name, content, data)

    target, allowed_dir = _resolve_file_for_write(name)

    if target is None or allowed_dir is None:
        return jsonify({"error": "file not found"}), 404
    if not target.resolve().is_relative_to(allowed_dir.resolve()):
        return jsonify({"error": "path traversal blocked"}), 403

    try:
        target.write_text(content, encoding="utf-8")
        return jsonify({"status": "ok", "name": name, "path": str(target.resolve())})
    except Exception as exc:
        logger.error("Failed to write config file %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "write failed"}), 500


def _read_yaml_file(name: str):
    try:
        edit = _yaml_editor.resolve(_CONFIG_DIR, name)
        if edit is None:
            return jsonify({"error": "not found"}), 404
        source = edit.source
        uses_private_text = (
            not edit.base.is_relative_to(_CONFIG_DIR)
            or (source is not None and source != edit.base)
        )
        if uses_private_text:
            if not auth.has_verified_credential():
                return jsonify({"error": "Sign in to open this configuration."}), 403
        content, version = _yaml_editor.read(edit, source)
    except (OSError, ValueError, RuntimeError):
        return jsonify({"error": "Unable to read this configuration."}), 422
    return jsonify({
        "name": name, "syntax": "yaml", "path": str(edit.target or edit.base),
        "content": content, "version": version,
        "editable": edit.target is not None and auth.has_verified_credential(),
        "warning": edit.warning, "reason": edit.reason,
    })


def _save_yaml_file(name: str, content: str, data: dict):
    from genesis.autonomy.cli_policy import manual_approval_required
    from genesis.mcp.health.settings import gate_disable_error

    try:
        with _yaml_editor.config_write_lock:
            edit = _yaml_editor.resolve(_CONFIG_DIR, name)
            if edit is None:
                return jsonify({"error": "not found"}), 404
            if edit.target is None:
                return jsonify({"error": edit.reason}), 403
            if not auth.has_verified_credential():
                return jsonify({"error": "Sign in to save this configuration."}), 403
            previous, version = _yaml_editor.read(edit, edit.source)
            if data.get("version") != version:
                return jsonify({"error": "The configuration changed. Reopen it before saving."}), 409
            errors, before, after = _yaml_editor.validate(edit, previous, content)
            if errors:
                return jsonify({"error": "Validation failed", "details": errors}), 422
            is_gate_policy = edit.domain == "autonomous_cli_policy"
            gate_was_off = is_gate_policy and not manual_approval_required(before)
            gate_is_off = is_gate_policy and not manual_approval_required(after)
            gate_error = gate_disable_error(
                edit.domain, {"manual_approval_required": not gate_is_off},
                confirmed=data.get("confirm_disable_approval_gate") is True,
            )
            if gate_error:
                return jsonify({"error": "confirmation required", "details": gate_error}), 409
            if _yaml_editor.resolve(_CONFIG_DIR, name) != edit or _yaml_editor.read(edit, edit.source)[1] != version:
                return jsonify({"error": "The configuration changed. Reopen it before saving."}), 409
            saved_version = _yaml_editor.version_for(edit, content)
            _yaml_editor.write(_CONFIG_DIR, edit.target, content)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        detail = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return jsonify({"error": f"Invalid YAML{detail}"}), 422
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    except (OSError, RuntimeError, TypeError):
        return jsonify({"error": "Unable to validate or save the local configuration."}), 422

    if gate_is_off != gate_was_off:
        _report_yaml_gate_transition(gate_is_off)
    return jsonify({
        "status": "ok", "name": name, "path": str(edit.target),
        "content": content, "version": saved_version, "warning": edit.warning,
    })


@_async_route
async def _report_yaml_gate_transition(disabled: bool):
    from genesis.dashboard.routes.settings import _notify_gate_disabled
    from genesis.mcp.health.settings import resolve_gate_disable_alert

    if disabled:
        logger.warning("Mandatory approval gate disabled via raw dashboard editor (confirmed)")
        await _notify_gate_disabled()
    else:
        await resolve_gate_disable_alert("user via raw dashboard editor")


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


def _resolve_file_for_write(name: str) -> tuple[Path | None, Path | None]:
    """Resolve an identity or memory file to its target and allowed directory."""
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
