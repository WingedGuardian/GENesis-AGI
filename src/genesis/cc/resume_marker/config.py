"""Config lever for the /resume done-marker sweep (``config/resume_marker.yaml``).

Modelled on ``cc.foreground_reaper_config``: read fresh on every call, defaults
<- base yaml <- ``~/.genesis/config/resume_marker.local.yaml`` overlay, and an
env kill switch. Damage degrades toward less authority: a missing or unreadable
file is ``off`` (the shipped default), an unknown mode is ``dry`` (it never
writes a transcript), and a bad number falls back to its default.

Modes: ``off`` runs nothing; ``dry`` judges and stores verdicts but never writes
a transcript; ``live`` also appends the ✓ title, and only while
``.claude/settings.json`` wires the SessionEnd strip hook (:func:`strip_hook_wired`).
"""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("off", "dry", "live")
ENV_KILL_SWITCH = "GENESIS_RESUME_MARKER_DISABLED"
STRIP_HOOK = "resume_mark_strip.py"

DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "idle_hours": 24,
    "concurrency": 2,
    "max_judged_per_run": 25,
}
_MAX_CONCURRENCY = 2  # the plan's bound; a larger value is clamped, not trusted


def _base_path() -> Path:
    return repo_root() / "config" / "resume_marker.yaml"


def load_config() -> dict[str, Any]:
    merged = copy.deepcopy(DEFAULTS)
    base: dict[str, Any] = {}
    try:
        loaded = yaml.safe_load(_base_path().read_text()) or {}
        if isinstance(loaded, dict):
            base = loaded
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("resume_marker config unreadable at %s", _base_path())
    try:
        base = merge_local_overlay(base, _base_path())
    except Exception:
        logger.warning("resume_marker overlay merge failed", exc_info=True)
    merged.update(base)
    return merged


def effective_mode(cfg: dict[str, Any] | None = None) -> str:
    if os.environ.get(ENV_KILL_SWITCH) == "1":
        return "off"
    mode = (cfg if cfg is not None else load_config()).get("mode")
    if mode is False or mode is None:  # unquoted `off` parses as YAML boolean False
        return "off"
    if mode not in MODES:
        logger.warning("resume_marker has invalid mode %r: degrading to dry", mode)
        return "dry"
    return mode


def knob_int(cfg: dict[str, Any], key: str) -> int:
    value = cfg.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        value = int(DEFAULTS[key])
    return min(value, _MAX_CONCURRENCY) if key == "concurrency" else value


def strip_hook_wired(settings_path: Path | None = None) -> bool:
    """Whether the project settings wire the strip hook under SessionEnd.

    A mark that nothing can take off must never be written, so ``live`` checks
    this at every run. Unreadable settings count as not wired.
    """
    path = settings_path or repo_root() / ".claude" / "settings.json"
    try:
        groups = json.loads(path.read_text()).get("hooks", {}).get("SessionEnd", [])
        return any(
            STRIP_HOOK in str(hook.get("command", ""))
            for group in groups
            for hook in group.get("hooks", [])
        )
    except Exception:
        logger.warning("resume_marker: settings unreadable at %s", path, exc_info=True)
        return False
