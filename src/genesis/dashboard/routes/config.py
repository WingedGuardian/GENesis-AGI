"""Config file viewer and editor routes.

Serves three categories of editable files:
  - Identity markdown (SOUL.md, CONVERSATION.md, etc.) from src/genesis/identity/
  - YAML configs (autonomy.yaml, outreach.yaml, etc.) from config/
  - Auto-memory files (project_*.md, feedback_*.md, etc.) from ~/.claude/projects/
"""

from __future__ import annotations

import asyncio
import locale
import logging
import os
import stat
from pathlib import Path

import yaml
from flask import jsonify, request

from genesis._config_overlay import ConfigWriteLockError, config_write_lock
from genesis.autonomy.cli_policy import evaluate_autonomous_cli_policy, policy_defaults
from genesis.dashboard import _identity_layer as identity_layer
from genesis.dashboard._blueprint import blueprint
from genesis.dashboard._gate_paths import (
    LOCK_WAKES_GATE_ERROR,
    _gate_files,
    _resolve_or_none,
    lock_wakes_gate,
    on_gate_chain,
)
from genesis.dashboard.routes.settings import (
    _notify_gate_disabled,
    _notify_gate_disabled_latent,
)
from genesis.env import cc_project_dir
from genesis.identity import paths as identity_paths
from genesis.mcp.health.settings import (
    resolve_gate_disable_alert as _resolve_gate_disable_alert,
)
from genesis.util.atomic import atomic_write_text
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
        # save_layer refuses a local layer on the gate's lookup chain itself.
        body, status = identity_layer.save_layer(_IDENTITY_DIR, layer, content, data.get("version"))
        return jsonify(body), status

    return _save_config_file(name, content, data)


def _save_config_file(name: str, content: str, data: dict):
    try:
        target, allowed_dir = _resolve_file_for_write(name)
        if target is None or allowed_dir is None:
            return jsonify({"error": "file not found"}), 404
        resolved = resolve_refusing_loops(target)
        if not resolved.is_relative_to(allowed_dir.resolve()):
            return jsonify({"error": "path traversal blocked"}), 403
    except (OSError, RuntimeError, _GatePolicyUnavailable):
        return jsonify({"error": "Could not inspect the file"}), 403

    # The gate check is picked by the file the name resolves to, not by the
    # name: a gate file reached through any other name (a memory file the
    # user overlay links to) is judged and validated as the gate file it is.
    gated = _is_gate_file(resolved)

    # YAML validation
    if gated or name.endswith(".yaml"):
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            if mark:
                detail = f"line {mark.line + 1}, col {mark.column + 1}: {exc.problem}"
            else:
                detail = str(exc)
            return jsonify({"error": f"Invalid YAML: {detail}"}), 422
        except (ValueError, OverflowError, RecursionError):
            return jsonify({"error": "Invalid YAML"}), 422

    if not gated:
        return _save_text(name, resolved, content)

    # Taking the lock for the first time creates it; judged before, like any
    # created entry.
    if lock_wakes_gate():
        return jsonify({"error": LOCK_WAKES_GATE_ERROR}), 403
    # Wait for managed writers on the Flask worker. Only post-commit alert
    # actions run on the shared runtime loop.
    try:
        response, action = asyncio.run(_save_policy(name, target, resolved, content, data))
    except ConfigWriteLockError:
        return jsonify({"error": "Could not lock the local configuration directory"}), 503
    except _InvalidPolicy:
        return jsonify({"error": "Invalid approval policy"}), 422
    except _GatePolicyUnavailable:
        return jsonify({"error": "Could not safely read or modify the approval policy"}), 403
    except OSError:
        logger.exception("Failed to publish approval policy")
        return jsonify({"error": "write failed"}), 500
    if action is not None:
        _on_runtime(_report_transition(*action))
    return response


def _save_text(name: str, target: Path, content: str):
    try:
        target.write_text(content, encoding="utf-8")
        return jsonify({"status": "ok", "name": name, "path": str(target.resolve())})
    except Exception as exc:
        logger.error("Failed to write config file %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "write failed"}), 500


async def _save_policy(name: str, target: Path, resolved: Path, content: str, data: dict):
    async with config_write_lock():
        if _resolve_or_none(target) != resolved:
            raise _GatePolicyUnavailable
        before, after, identity = _policy_states(resolved, content)
        disabled = {key for key in before if before[key] and not after[key]}
        if disabled and data.get("confirm_disable_approval_gate") is not True:
            return (jsonify({
                "error": "confirmation required: turn the approval gate off on the Settings page",
                "details": (
                    "This save disables mandatory approval for autonomous Claude Code "
                    "sessions when the changed policy applies. Use Settings or repeat "
                    "with confirm_disable_approval_gate=true."
                ),
            }), 409), None

        _write_whole(resolved, content, identity)
        action = None
        restored = not before["active"] and after["active"]
        if disabled or restored:
            where = None
            if disabled:
                if "active" not in disabled:
                    where = "the fallback overlay"
                    if "base" in disabled:
                        where = "the policy base file"
                    elif "base" in before:
                        where = "the policy base file with the fallback overlay"
                logger.warning("Confirmed approval disable in %s via dashboard editor (%s)",
                               where or "the active policy", name)
            action = (resolved if where else None, where, disabled, restored)
        return jsonify({"status": "ok", "name": name, "path": str(resolved)}), action


async def _report_transition(
    target: Path | None, where: str | None, disabled: set[str], restored: bool,
):
    # Another managed save may have superseded this action while it waited
    # for the runtime loop. Never clear an alert on an uncertain reading.
    async with config_write_lock():
        current, _, _ = await asyncio.to_thread(_policy_states, target)
        if restored and current["active"]:
            await _resolve_gate_disable_alert("user via dashboard config editor")
        # A later edit of the active overlay need not supersede a saved
        # fallback. Check the affected sources and report the fresh state.
        if not any(current.get(key) is False for key in disabled):
            return
    # Outreach can wait on external I/O. Keep it outside the write transaction.
    if where is None:
        await _notify_gate_disabled()
    else:
        await _notify_gate_disabled_latent(current["active"], where)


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
    if on_gate_chain(target):
        return jsonify(_GATE_REFUSAL), 403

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
    # readonly=True in the MCP settings registry too; the editor was missing it.
    "autonomy_rules.yaml",
    # Turning it on exposes every credential in secrets.env; it changes only
    # through the settings routes, which demand a signed-in session and alert.
    "file_viewer_secrets.yaml",
})


#: Overlays the editor refuses, by exact name. Only the secrets lever's: its
#: overlay outranks the base, so leaving it writable would leave the lever
#: writable. Other read-only configs' overlays stay editable here, as before.
_READONLY_OVERLAYS = frozenset({"file_viewer_secrets.local.yaml"})


def _readonly_config_name(basename: str) -> bool:
    """Is *basename* a read-only config, or one of the refused overlays?

    Case-folded: on a case-insensitive filesystem ``FILE_VIEWER_SECRETS.yaml``
    opens the protected file, and ``resolve()`` can keep the caller's casing.
    """
    folded = basename.casefold()
    return folded in _READONLY_CONFIGS or folded in _READONLY_OVERLAYS


_GATE_POLICY = "autonomous_cli_policy.yaml"
_GATE_REFUSAL = {
    "error": "the approval gate's policy files are changed on the settings page, not via the config editor"
}


class _GatePolicyUnavailable(Exception):
    """A required input or the prior policy cannot be established."""


class _InvalidPolicy(Exception):
    """The runtime could not evaluate a proposed policy."""


def _regular(path: Path) -> os.stat_result | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _GatePolicyUnavailable from exc
    if not stat.S_ISREG(info.st_mode):
        raise _GatePolicyUnavailable
    return info


def _text(path: Path) -> str | None:
    """Mirror the loader's decoding defaults, without swallowing I/O failures."""
    if (info := _regular(path)) is None:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not os.path.samestat(info, os.fstat(fd)):
                raise _GatePolicyUnavailable
            with open(fd, closefd=False) as handle:
                try:
                    return handle.read()
                except UnicodeDecodeError:
                    return None
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        raise _GatePolicyUnavailable from exc


def _is_gate_file(target: Path) -> bool:
    """Match aliases even when the requested name is not YAML."""
    base = _CONFIG_DIR / _GATE_POLICY
    return any(_resolve_or_none(p) == target for p in (
        base, base.with_suffix(".local.yaml"), *_gate_files(),
    ))


def _policy_states(target: Path | None, content: str | None = None):
    """Evaluate the active policy first, then the fallbacks affected by target.

    A delayed active notice needs only the effective state (target=None).
    """
    from genesis._config_overlay import _resolve_overlay_path, _user_config_dir

    base = _CONFIG_DIR / _GATE_POLICY
    sibling = base.with_suffix(".local.yaml")
    # is_file() in the normal resolver can mask an inspection failure. Only
    # an absent user overlay is safe to treat as missing during a save.
    user = _user_config_dir() / sibling.name
    user_present = _regular(user) is not None
    overlay = _resolve_overlay_path(base)
    if user_present and overlay != user:
        raise _GatePolicyUnavailable
    base_r, overlay_r, sibling_r = map(_resolve_or_none, (base, overlay, sibling))
    if target is not None and target not in (base_r, overlay_r, sibling_r):
        raise _GatePolicyUnavailable
    identity = _regular(target) if target is not None else None
    base_text = _text(base)
    layers: dict[str, Path | None] = {"active": overlay}
    if target is not None and target in (base_r, sibling_r) and sibling_r != overlay_r:
        layers["sibling"] = sibling
    if target is not None and target == base_r:
        layers["base"] = None
    inputs = {
        key: (p is not None and target == _resolve_or_none(p), _text(p) if p else None)
        for key, p in layers.items()
    }
    defaults = policy_defaults()

    def states(candidate: str | None, replacing: bool) -> dict[str, bool]:
        return {
            key: evaluate_autonomous_cli_policy(
                candidate if replacing and target == base_r else base_text,
                candidate if replacing and changed else text,
                defaults, base,
            ).manual_approval_required
            for key, (changed, text) in inputs.items()
        }

    try:
        before = states(None, False)
    except Exception as exc:
        raise _GatePolicyUnavailable from exc
    if content is None:
        return before, before, identity
    try:
        try:
            candidate = content.encode("utf-8").decode(locale.getpreferredencoding(False))
        except UnicodeDecodeError:
            candidate = None
        return before, states(candidate, True), identity
    except Exception as exc:
        raise _InvalidPolicy from exc


def _write_whole(target: Path, content: str, identity: os.stat_result | None) -> None:
    """Require the same write access as a direct edit without truncating the file."""
    if identity is None:
        atomic_write_text(target, content, encoding="utf-8", overwrite=False)
        return
    try:
        fd = os.open(target, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not os.path.samestat(info, identity):
                raise _GatePolicyUnavailable
        finally:
            os.close(fd)
    except OSError as exc:
        raise _GatePolicyUnavailable from exc
    atomic_write_text(target, content, encoding="utf-8", mode=stat.S_IMODE(info.st_mode))


def _log_notice_failure(future) -> None:
    if not future.cancelled() and future.exception() is not None:
        logger.error("Approval-gate notice failed", exc_info=future.exception())


def _on_runtime(coro) -> None:
    """Send a gate notice on the runtime loop without failing the save. With no
    runtime configured (tests, a bare app) it runs here; with one configured but
    not running (startup, shutdown) it is skipped and logged, since its outreach
    objects belong to that loop."""
    from flask import current_app

    try:
        loop = current_app.config.get("GENESIS_EVENT_LOOP")
        if loop is None:
            asyncio.run(coro)
        elif loop.is_running():
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            future.add_done_callback(_log_notice_failure)
        else:
            coro.close()
            logger.error("Approval-gate notice not sent: the runtime loop is not running")
    except Exception:
        coro.close()
        logger.error("Approval-gate notice not sent", exc_info=True)


def _resolve_file_for_write(name: str) -> tuple[Path | None, Path | None]:
    """Resolve a file name to (target_path, allowed_directory) for write operations."""
    def existing(candidate: Path) -> bool:
        if _is_gate_file(resolve_refusing_loops(candidate)):
            return _regular(candidate) is not None
        return candidate.is_file()

    if name.endswith(".yaml"):
        if _readonly_config_name(name.split("/")[-1]):
            return None, None  # blocked — matches MCP settings readonly policy
        candidate = _CONFIG_DIR / name
        if existing(candidate):
            # Judged by the file a symlink lands on too, so an alias with an
            # ordinary name cannot reach a read-only config.
            if _readonly_config_name(candidate.resolve().name):
                return None, None
            return candidate, _CONFIG_DIR
        return None, None

    if name.startswith("memory/"):
        mem_name = name[len("memory/"):]
        candidate = _MEMORY_DIR / mem_name
        if existing(candidate):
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
    if existing(candidate):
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
