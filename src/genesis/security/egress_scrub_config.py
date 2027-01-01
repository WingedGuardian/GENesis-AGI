"""The ``egress_scrub`` settings domain: whether model calls to providers that
may keep what they receive are scrubbed first (spec D28).

``mode``: ``enforce`` (the default) sends the scrubbed text; ``report_only``
scrubs to count what it would replace, logs the counts and sends the text
unchanged; ``off`` does nothing. Read on every scrubbed call, so a
``settings_update`` takes effect on the next call with no restart.

Failure posture: every doubt reads as ``enforce``. An invalid value, or a file
that exists but cannot be read, is logged once per process and enforces. The
environment switch ``GENESIS_EGRESS_SCRUB_DISABLED=1`` reads as ``off``.

Dependency rule: stdlib + yaml + genesis.env + genesis._config_overlay only;
``genesis.mcp.health.settings`` imports ``MODES`` from here (never the reverse).
"""

from __future__ import annotations

import logging
import os

import yaml

from genesis._config_overlay import merge_local_overlay
from genesis.env import repo_root

logger = logging.getLogger(__name__)

MODES = ("enforce", "report_only", "off")
DEFAULT_MODE = "enforce"
KILL_SWITCH = "GENESIS_EGRESS_SCRUB_DISABLED"
_CONFIG_NAME = "egress_scrub.yaml"
_WARNED: set[str] = set()


def _warn_once(mark: str, message: str, *args: object) -> None:
    if mark not in _WARNED:
        _WARNED.add(mark)
        logger.warning(message, *args)


def mode() -> str:
    """The scrub mode in force for the next call."""
    if os.environ.get(KILL_SWITCH) == "1":
        return "off"
    base_path = repo_root() / "config" / _CONFIG_NAME
    try:
        try:
            loaded = yaml.safe_load(base_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            loaded = None
        base = loaded if isinstance(loaded, dict) else {}
        if loaded is not None and not isinstance(loaded, dict):
            raise ValueError(f"{_CONFIG_NAME} is not a mapping")
        merged = merge_local_overlay(base, base_path, strict=True)
    except Exception as exc:  # the type only: never a value
        _warn_once(
            f"unreadable:{type(exc).__name__}",
            "egress_scrub settings unreadable (%s); scrubbing enforced",
            type(exc).__name__,
        )
        return DEFAULT_MODE
    value = merged.get("mode", DEFAULT_MODE)
    if value not in MODES:
        _warn_once(
            f"invalid:{type(value).__name__}",
            "egress_scrub mode (a %s) is not one of %s; enforced",
            type(value).__name__,
            MODES,
        )
        return DEFAULT_MODE
    return value
