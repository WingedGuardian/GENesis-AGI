"""Resolve raw dashboard YAML edits to the files each runtime reader uses."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

import yaml

from genesis import _config_overlay
from genesis.mcp.health import settings
from genesis.util.atomic import atomic_write_text

_READONLY = frozenset({
    "protected_paths.yaml", "autonomy.yaml", "guardian.yaml",
    "content_sanitization.yaml", "model_profiles.yaml", "model_routing.yaml",
    "recon_watchlist.yaml",
})
_STANDARD = frozenset({
    "career_outreach.yaml", "decisions.yaml", "desktop_takeover.yaml",
    "dream_shield.yaml", "github_steward.yaml", "handoffs.yaml",
    "learned_knobs.yaml", "payments.yaml", "peers.yaml", "reflex.yaml",
    "resume_marker.yaml", "ruling_judge.yaml", "sentinel.yaml",
    "transcript_analytics.yaml",
})
_SPECIAL = frozenset({
    "github_discovery_topics.yaml", "outreach.yaml", "pr_opener_stamp.yaml", "repo_topology.yaml",
})
_WHOLE_FILE = frozenset({"outreach.yaml", "repo_topology.yaml"})
_EDITOR_EXCEPTIONS = {
    "contribution.yaml": "See issue #2436 for the contribution settings reader.",
    "observability.yaml": "See issue #2436 for the observability settings reader.",
    "cc-global-settings.yaml": "Manage installed settings in ~/.claude/settings.json.",
    "procedure_triggers.yaml": "Manage procedure triggers with GENESIS_PROCEDURE_TRIGGERS.",
}
_MISSING = object()
config_write_lock = threading.Lock()


@dataclass(frozen=True)
class YAMLEdit:
    base: Path
    target: Path | None
    domain: str
    reason: str = ""
    warning: str = ""

    @property
    def source(self) -> Path | None:
        if self.target is None:
            return self.base
        if self.target.exists():
            return self.target
        return self.base if self.base.name in _WHOLE_FILE else None


def resolve(config_dir: Path, name: str) -> YAMLEdit | None:
    """Resolve only canonical editor names; an overlay has no separate URL."""
    if name.endswith(".local.yaml"):
        return None
    base = next((candidate for candidate in config_dir.rglob("*.yaml")
                 if candidate.relative_to(config_dir).as_posix() == name), None)
    if base is None:
        return None
    rel = base.relative_to(config_dir)
    if not base.is_file() or base.resolve() != config_dir.resolve() / rel:
        return None
    name = rel.as_posix()
    domain = settings._DOMAIN_REGISTRY.get(rel.stem)
    if domain and domain.config_filename != name:
        domain = None
    if domain and domain.dedicated_tool:
        return YAMLEdit(base, None, rel.stem, f"Use {domain.dedicated_tool} to modify this file.")
    if name in _EDITOR_EXCEPTIONS:
        return YAMLEdit(base, None, rel.stem, f"Read-only. {_EDITOR_EXCEPTIONS[name]}")
    if (name in _READONLY or (domain and domain.readonly)
            or not (domain or name in _STANDARD or name in _SPECIAL)):
        return YAMLEdit(base, None, rel.stem,
                        f"Read-only. See config/{name} for the shipped configuration.")

    user_dir = _config_overlay._user_config_dir()
    if name == "repo_topology.yaml":
        env_path = os.environ.get("REPO_TOPOLOGY_PATH")
        if env_path and Path(env_path).is_file() and Path(env_path).resolve() != (user_dir / name).resolve():
            return YAMLEdit(base, None, rel.stem,
                            "Read-only. Edit the file selected by REPO_TOPOLOGY_PATH.")
    if name in _WHOLE_FILE:
        target = user_dir / name
        warning = ""
        next_overlay = _config_overlay._resolve_overlay_path(target)
        if name == "outreach.yaml" and next_overlay.is_file():
            warning = "The active outreach overlay takes precedence over values in this file."
        elif name == "outreach.yaml" and base.with_suffix(".local.yaml").is_file() and not target.exists():
            warning = "Creating the user file will switch outreach away from the repo-local overlay."
        return YAMLEdit(base, target, rel.stem, warning=warning)

    if name == "ego.yaml" and (user_dir / name).exists():
        base = user_dir / name
    sibling = base.with_suffix(".local.yaml")
    local = user_dir / sibling.name
    if name == "github_discovery_topics.yaml":
        return YAMLEdit(base, sibling, rel.stem)
    if name == "pr_opener_stamp.yaml":
        genesis_home = Path(os.environ.get("GENESIS_HOME") or Path.home() / ".genesis").expanduser()
        return YAMLEdit(base, genesis_home / "config" / sibling.name, rel.stem)
    selected = _config_overlay._resolve_overlay_path(base)
    # Leave a malformed user path visible for repair. Strict readers would
    # reject it, and the editor must never publish a sibling behind it.
    selected = local if _kind(local) is not None or not selected.exists() else selected
    warning = ""
    if selected == local and sibling != local and sibling.is_file() and local.is_file():
        warning = "A repo-local overlay also exists and is ignored by the runtime."
    return YAMLEdit(base, selected, rel.stem, warning=warning)


def _kind(path: Path) -> int | None:
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None


def read(edit: YAMLEdit, source: Path | None) -> tuple[str, str]:
    """Return raw text and the version of the exact base and destination."""
    if edit.target is not None:
        mode = _kind(edit.target)
        if mode is not None and not stat.S_ISREG(mode):
            raise ValueError("The local configuration must be a regular file.")
    content = source.read_bytes().decode("utf-8") if source is not None else ""
    return content, version_for(edit, content)


def version_for(edit: YAMLEdit, content: str) -> str:
    fields = (edit.base.read_bytes(), os.fsencode(edit.target or edit.base), content.encode("utf-8"))
    digest = hashlib.sha256()
    for field in fields:
        digest.update(len(field).to_bytes(8, "big"))
        digest.update(field)
    return digest.hexdigest()


def _mapping(text: str) -> dict:
    try:
        values = yaml.safe_load(text)
    except (AttributeError, KeyError) as exc:
        # Some explicitly typed malformed scalars raise from YAML constructors.
        raise ValueError("Invalid YAML value.") from exc
    if values is None:
        return {}
    if not isinstance(values, dict) or any(not isinstance(key, str) for key in values):
        raise ValueError("YAML must contain a mapping with text keys.")
    return values


def _changes(before: dict, after: dict, fallback: dict) -> dict:
    """Changes to named values and the defaults revealed by a removal."""
    result = {}
    for key in before.keys() | after.keys():
        old, new = before.get(key, _MISSING), after.get(key, _MISSING)
        if isinstance(new, dict) and isinstance(old, dict):
            nested = _changes(old, new, fallback.get(key, {}) if isinstance(fallback.get(key), dict) else {})
            if nested:
                result[key] = nested
        elif type(old) is not type(new) or old != new:
            if new is not _MISSING:
                result[key] = new
            elif key in fallback:
                result[key] = fallback[key]
    return result


def validate(edit: YAMLEdit, previous: str, submitted: str) -> tuple[list[str], dict, dict]:
    """Check the edit delta and return its before/after effective documents."""
    new = _mapping(submitted)
    try:
        old = _mapping(previous)
    except (ValueError, yaml.YAMLError):
        # Repair an already invalid document. Its raw text and identity are
        # still covered by the version, and every new key is validated.
        old = {}
    if edit.domain == "ego":
        from genesis.ego.config import load_ego_settings_base

        base = load_ego_settings_base()
    else:
        base = _mapping(edit.base.read_text(encoding="utf-8"))
    if edit.domain == "decisions":
        from genesis.decisions import registry

        registry.parse_registry_overlay(edit.base.read_text(encoding="utf-8"), submitted)
    if edit.domain == "github_discovery_topics" and "topics" in new and (
        not isinstance(new["topics"], list) or any(not isinstance(topic, str) for topic in new["topics"])
    ):
        return ["topics must be a list of strings."], {}, {}
    if edit.base.name in _WHOLE_FILE:
        if edit.domain == "outreach":
            from genesis.outreach.config import parse_outreach_config, validate_preferences

            before = _config_overlay.merge_local_overlay(old, edit.source or edit.base)
            overlay = _config_overlay.merge_local_overlay({}, edit.target)
            after = _config_overlay._deep_merge(new, overlay)
            try:
                parse_outreach_config(after)
                errors = validate_preferences(after)
            except (TypeError, AttributeError):
                errors = ["Outreach settings contain an invalid mapping or list."]
            return errors, before, after
        return _validate_topology(new), old, new

    before = _config_overlay._deep_merge(base, old)
    after = _config_overlay._deep_merge(base, new)
    domain = settings._DOMAIN_REGISTRY.get(edit.domain)
    if domain and any(old.get(key, _MISSING) != new.get(key, _MISSING) for key in domain.hidden_fields):
        return ["Protected settings must be edited using their documented controls."], before, after

    changes = _changes(old, new, base)
    validator = settings._DOMAIN_VALIDATORS.get(edit.domain)
    if edit.domain == "cc_roster" and old != new:
        return settings._validate_cc_roster(changes, effective_after_write=after), before, after
    if validator and changes:
        if edit.domain == "ego":
            from genesis.ego.config import validate_ego_config

            return validate_ego_config(changes, effective_after_write=after), before, after
        if edit.domain == "graphstore":
            errors = validator(changes, effective_after_write=after, explicit_mode="mode" in new)
            return errors, before, after
        if edit.domain == "memory_recall":
            return settings._validate_memory_recall(changes, raw_editor=True), before, after
        return validator(changes), before, after
    return [], before, after


def _validate_topology(data: dict) -> list[str]:
    repos = data.get("repos")
    if not isinstance(repos, dict) or not repos:
        return ["Repository topology requires a nonempty repos mapping."]
    settings_data = data.get("settings", {})
    if not isinstance(settings_data, dict):
        return ["Topology settings must be a mapping."]
    for key in ("max_files", "max_content_files", "max_content_bytes", "git_timeout_seconds"):
        if key in settings_data and (type(settings_data[key]) is not int or settings_data[key] < 1):
            return [f"Topology {key} must be a positive integer."]
    list_keys = ("remotes", "allow_paths", "strong_path_segments", "strong_path_globs",
                 "strong_content_markers", "weak_path_segments")
    for repo in repos.values():
        if not isinstance(repo, dict) or not repo.get("remotes"):
            return ["Every topology repository must define remotes."]
        for key in list_keys:
            values = repo.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                return [f"Topology {key} must be a list of nonempty strings."]
    excludes = settings_data.get("content_scan_exclude", [])
    if not isinstance(excludes, list) or any(not isinstance(value, str) for value in excludes):
        return ["Topology content_scan_exclude must be a list of strings."]
    return []


def write(config_dir: Path, target: Path, content: str) -> None:
    """Publish to a private file or a verified ignored checkout sibling."""
    mode = _kind(target)
    if mode is not None and not stat.S_ISREG(mode):
        raise ValueError("The local configuration must be a regular file.")
    resolved_dir = target.parent.resolve()
    root = config_dir.parent.resolve()
    if resolved_dir.is_relative_to(root):
        if resolved_dir != config_dir.resolve() or not target.name.endswith(".local.yaml"):
            raise ValueError("This save would write inside the checkout.")
        try:
            ignored = subprocess.run(
                ["git", "-C", str(root), "check-ignore", "-q", "--", str(target)],
                capture_output=True, timeout=3,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Unable to verify the repo-local overlay in Git.") from exc
        if ignored.returncode != 0:
            raise ValueError("The repo-local overlay must be ignored by Git.")
    elif target.parent == config_dir:
        raise ValueError("The config directory resolves outside the checkout.")
    atomic_write_text(target, content, encoding="utf-8", overwrite=mode is not None)
