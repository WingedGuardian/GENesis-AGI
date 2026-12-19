"""Config file viewer and editor routes.

Serves three categories of editable files:
  - Identity markdown (SOUL.md, CONVERSATION.md, etc.) from src/genesis/identity/
  - YAML configs (autonomy.yaml, outreach.yaml, etc.) from config/
  - Auto-memory files (project_*.md, feedback_*.md, etc.) from ~/.claude/projects/
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import locale
import logging
import os
import stat
import threading
from pathlib import Path

import yaml
from flask import jsonify, request

from genesis.dashboard import _identity_layer as identity_layer
from genesis.dashboard._blueprint import blueprint
from genesis.dashboard._gate_paths import _gate_files, _resolve_or_none, on_gate_chain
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

    target, allowed_dir = _resolve_file_for_write(name)

    if target is None or allowed_dir is None:
        return jsonify({"error": "file not found"}), 404
    if not target.resolve().is_relative_to(allowed_dir.resolve()):
        return jsonify({"error": "path traversal blocked"}), 403

    # The gate check is picked by the file the name resolves to, not by the
    # name: a gate file reached through any other name (a memory file the
    # user overlay links to) is judged and validated as the gate file it is.
    gated = name.endswith(".yaml") or _is_gate_file(target)

    # YAML validation
    if gated:
        try:
            yaml.safe_load(content)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            if mark:
                detail = f"line {mark.line + 1}, col {mark.column + 1}: {exc.problem}"
            else:
                detail = str(exc)
            return jsonify({"error": f"Invalid YAML: {detail}"}), 422

        with _GATE_LOCK:
            try:
                return _save_yaml(name, target, content, data)
            except _GatePolicyUnavailable:
                return jsonify({"error": "could not safely read the approval policy files"}), 403
    return _save_text(name, target, content)


def _save_text(name: str, target: Path, content: str):
    try:
        target.write_text(content, encoding="utf-8")
        return jsonify({"status": "ok", "name": name, "path": str(target.resolve())})
    except Exception as exc:
        logger.error("Failed to write config file %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "write failed"}), 500


def _save_yaml(name: str, target: Path, content: str, data: dict):
    # The approval gate: a raw save may not turn it off silently, as the
    # settings page may not (2026-08-18 ruling, settings.gate_disable_error).
    # Judge and write the same file: the resolved one, which the loader reads
    # through any link. ``_write_whole`` replaces the entry it is given, so
    # handing it the link would leave the judged file unchanged.
    target = target.resolve()
    change = _gate_change(target, content)
    if change is None and _is_gate_file(target):
        # A gate file this judgment does not model (an overlay spot not in
        # force, such as a dangling link a create would fill): refuse rather
        # than write it unjudged.
        return jsonify(_GATE_REFUSAL), 403
    judged, effective = change if change is not None else (None, None)
    if judged == (True, False) and data.get("confirm_disable_approval_gate") is not True:
        return jsonify(
            {
                "error": (
                    "confirmation required: turning the approval gate off is "
                    "done on the Settings page"
                ),
                "details": (
                    "This save turns OFF the mandatory approval gate for ALL "
                    "autonomous Claude Code sessions. Change it on the settings "
                    "page, or repeat the save with confirm_disable_approval_gate="
                    "true; the change is then logged and announced via Telegram."
                ),
            }
        ), 409

    try:
        if change is not None:
            _write_whole(target, content)
        else:
            target.write_text(content, encoding="utf-8")
        # The in-force notice and the alert resolution follow what the loader
        # now reads; a disable in the inactive fallback gets its own latent
        # notice, since it takes effect once the user overlay goes.
        if effective == (True, False):
            logger.warning("Approval gate turned OFF via the dashboard config editor (%s)", name)
            _on_runtime(_notify_gate_disabled())
        elif judged == (True, False):
            # The save does not change what the loader reads now (effective
            # before == after); the notice says whether that is on or off.
            is_base = target == (_CONFIG_DIR / _GATE_POLICY).resolve()
            where = "the policy base file" if is_base else "the fallback overlay"
            logger.warning(
                "Approval gate set OFF in %s via the dashboard config editor (%s); "
                "the gate in force is %s",
                where,
                name,
                "ON" if effective[1] else "OFF",
            )
            _on_runtime(_notify_gate_disabled_latent(effective[1], where))
        elif effective == (False, True):
            _on_runtime(_resolve_gate_disable_alert("user via dashboard config editor"))
        return jsonify({"status": "ok", "name": name, "path": str(target.resolve())})
    except Exception as exc:
        logger.error("Failed to write config file %s: %s", name, exc, exc_info=True)
        return jsonify({"error": "write failed"}), 500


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
})


_GATE_POLICY = "autonomous_cli_policy.yaml"
_GATE_REFUSAL = {
    "error": "the approval gate's policy files are changed on the settings page, not via the config editor"
}
# Held across the gate check and the write: two concurrent saves are each
# judged against the state the other one left.
_GATE_LOCK = threading.Lock()
_MISSING = object()  # a file that is not there, as distinct from an empty one


def _gate_on(base_text: object, overlay_text: object) -> bool:
    """Whether the approval gate is on for these file texts (``_MISSING`` when
    a file is absent), read branch for branch as
    ``cli_policy.load_autonomous_cli_policy`` reads them, non-strict overlay
    merge included. ``tests/test_dashboard/test_config_editor_gate_check.py``
    runs the real loader over the same files to keep the two in step."""
    from genesis._config_overlay import _deep_merge
    from genesis.autonomy.cli_policy import _env_bool

    default = _env_bool("GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", True)
    if base_text is _MISSING:
        return default  # the loader returns its env defaults, overlay unread
    try:
        raw = yaml.safe_load(base_text) or {}
        if overlay_text is not _MISSING:
            try:
                local = yaml.safe_load(overlay_text)
            except Exception:
                local = None  # an unparseable overlay is ignored
            if isinstance(local, dict):
                raw = _deep_merge(raw, local)
    except Exception:
        return default
    if not isinstance(raw, dict):
        return default
    return bool(raw.get("manual_approval_required", default))


class _GatePolicyUnavailable(Exception):
    """A policy path cannot be safely inspected or read as a regular file."""


def _text(path: Path) -> object:
    """A file's text as the loader would read it (``read_text`` with the
    locale's encoding), or ``_MISSING`` where the loader would get nothing:
    absent, unreadable or undecodable (it then uses defaults or ignores the
    overlay, which ``_gate_on`` does for ``_MISSING``). Refuse non-regular
    files and unexpected inspection errors before judging the save.
    """
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return _MISSING
        raise _GatePolicyUnavailable from exc
    if not stat.S_ISREG(mode):
        raise _GatePolicyUnavailable

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            # Check the opened descriptor too: the entry may have changed since stat.
            try:
                mode = os.fstat(fd).st_mode
            except OSError as exc:
                raise _GatePolicyUnavailable from exc
            if not stat.S_ISREG(mode):
                raise _GatePolicyUnavailable
            with open(fd, closefd=False) as handle:
                return handle.read()
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return _MISSING


def _as_loaded(content: str) -> object:
    """*content*, written as UTF-8, as the loader will decode it."""
    try:
        return content.encode("utf-8").decode(locale.getpreferredencoding(False))
    except (LookupError, ValueError):
        return _MISSING


def _is_gate_file(target: Path) -> bool:
    """*target* resolves to one of the approval gate's files: the set
    ``_gate_change`` judges (base, overlay in force, repo sibling) plus the
    browser's ``_gate_paths._gate_files``."""
    from genesis._config_overlay import _resolve_overlay_path

    written = _resolve_or_none(target)
    if written is None:
        return False  # a loop: no file to write, the save fails on its own
    base = _CONFIG_DIR / _GATE_POLICY
    gates = [base, _resolve_overlay_path(base), base.with_suffix(".local.yaml"), *_gate_files()]
    return any(_resolve_or_none(gate) == written for gate in gates)


def _gate_change(
    target: Path, content: str
) -> tuple[tuple[bool, bool], tuple[bool, bool]] | None:
    """For writing *content* to *target*: ``(judged, effective)``, each a
    (gate on before, gate on after) pair, or None when *target* is none of the
    gate's files (the policy base, the overlay the gate merges, or the repo
    sibling it falls back to; ``_resolve_overlay_path``).

    ``effective`` is what the loader reads before and after the save, and is
    the only pair a notice or an alert resolution may follow. ``judged``
    decides whether the save needs confirmation: it is ``(True, False)`` when
    ANY link of the loader's fallback chain the save changes would turn the
    gate off, else ``effective``. The chain is the overlay in force, then the
    repo sibling once the user overlay goes, then the base alone once that
    goes too. A save to the inactive sibling is judged as if it were in force;
    a save to the base is judged under every link, since each overlay above it
    can be removed and leave the base's value in force."""
    from genesis._config_overlay import _resolve_overlay_path

    base = _CONFIG_DIR / _GATE_POLICY
    overlay = _resolve_overlay_path(base)
    sibling = base.with_suffix(".local.yaml")
    # A looping link resolves to None and matches nothing: the loader cannot
    # read it either, and it must not stop a save to an unrelated file.
    base_r, overlay_r, sibling_r = (_resolve_or_none(p) for p in (base, overlay, sibling))
    written = target.resolve()
    if written not in (base_r, overlay_r, sibling_r):
        return None
    new = _as_loaded(content)
    base_now = _text(base)

    def transition(in_force: Path | None) -> tuple[bool, bool]:
        overlay_now = _MISSING if in_force is None else _text(in_force)
        changed = in_force is not None and written == _resolve_or_none(in_force)
        return _gate_on(base_now, overlay_now), _gate_on(
            new if written == base_r else base_now,
            new if changed else overlay_now,
        )

    effective = transition(overlay)
    chain = [effective]
    if written == sibling_r and written != overlay_r:
        # Not read while a user overlay exists, but it is the overlay the gate
        # falls back to: a latent disable there is asked for too.
        chain.append(transition(sibling))
    elif written == base_r:
        if sibling_r != overlay_r:
            chain.append(transition(sibling))
        chain.append(transition(None))
    judged = next((link for link in chain if link == (True, False)), effective)
    return judged, effective


def _write_whole(target: Path, content: str) -> None:
    """Replace *target* in one step, so the gate never reads a half-written policy."""
    # A new file stays 0600 (the temp's mode); an existing one keeps its mode.
    mode = None
    with contextlib.suppress(OSError):
        mode = target.stat().st_mode & 0o7777
    atomic_write_text(target, content, encoding="utf-8", mode=mode)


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
