"""Config loader for inbox monitor — YAML → InboxConfig."""

from __future__ import annotations

import dataclasses
import logging
import os
from pathlib import Path

import yaml

from genesis.inbox.types import InboxConfig

logger = logging.getLogger(__name__)

# Fallback watch_path for an unparseable base file on the LENIENT path (#2414;
# strict callers re-raise instead — see ``load_inbox_config``): ``InboxConfig``
# has no dataclass default for watch_path, so an empty raw mapping cannot
# parse and inbox startup would never start the monitor. ``~/inbox`` mirrors
# the shipped ``config/inbox_monitor.yaml``; every other field falls through to the
# dataclass defaults in ``_parse``, ``GENESIS_INBOX_PATH`` still overrides in
# ``_parse``, and a local overlay merged afterwards can still replace it.
_FALLBACK_WATCH_PATH = "~/inbox"


def load_inbox_config(path: str | Path, *, strict: bool = False) -> InboxConfig:
    """Load inbox config from a YAML file path.

    Merges ``config/inbox_monitor.local.yaml`` overlay (written by the
    dashboard settings panel) on top of the base file when present.

    ``strict=True`` raises ``ConfigOverlayError`` on an unreadable or malformed
    overlay instead of warning and ignoring it, and re-raises a malformed
    BASE file's ``yaml.YAMLError`` instead of falling back (below). The inbox
    sync needs both: its remote lives only in the overlay, so a lenient read
    of a broken overlay would turn the sync off without a word, and a lenient
    read of a broken base would sync the fallback ``~/inbox`` instead of the
    configured ``watch_path``.

    Lenient (``strict=False``, the monitor-startup path): an unparseable BASE
    file warns and falls back to defaults (#2414) instead of raising: the
    fallback raw mapping carries ``_FALLBACK_WATCH_PATH`` because
    ``watch_path`` has no dataclass default, and ``_parse`` fills the rest
    from ``InboxConfig`` defaults. ``_parse`` validation itself is unchanged
    for ordinary inputs (see ``load_inbox_config_from_string``).
    """
    from genesis._config_overlay import merge_local_overlay

    base_path = Path(path)
    try:
        raw = yaml.safe_load(base_path.read_text()) or {}
    except yaml.YAMLError as exc:
        if strict:
            raise
        logger.warning(
            "Failed to parse inbox config at %s — using defaults: %s",
            base_path,
            exc,
        )
        raw = {"inbox_monitor": {"watch_path": _FALLBACK_WATCH_PATH}}
    raw = merge_local_overlay(raw, base_path, strict=strict)
    return _parse(raw)


def load_inbox_config_from_string(text: str) -> InboxConfig:
    """Load inbox config from a YAML string."""
    raw = yaml.safe_load(text)
    return _parse(raw)


def _parse(raw: dict) -> InboxConfig:
    """Parse raw YAML dict into a validated InboxConfig."""
    if not isinstance(raw, dict):
        msg = "Config must be a YAML mapping"
        raise ValueError(msg)

    section = raw.get("inbox_monitor")
    if section is None:
        msg = "Config must contain 'inbox_monitor' section"
        raise ValueError(msg)

    if "watch_path" not in section:
        msg = "inbox_monitor.watch_path is required"
        raise KeyError(msg)

    # ONE source of defaults: the InboxConfig dataclass (#1953). Every key here
    # used to repeat its default as a separate literal, and a change to one copy
    # took effect only on installs where the YAML key was absent — so the drift
    # was invisible on the machine that made it (timeout_s once read 3600, 600
    # and 900 in three places).
    defaults = {f.name: f.default for f in dataclasses.fields(InboxConfig)}

    def _positive_int(key: str, *, minimum: int = 1) -> int:
        """Read an int that must be >= 1; degrade to the default LOUDLY.

        A bare int() accepted 0 and negatives from a hand-edited YAML or an
        overlay (the MCP validator never sees those paths): items_per_eval=0
        divides a drop into nothing, max_retries=0 parks on the first miss.
        int() was also too forgiving about TYPE: YAML ``true`` became 1, 2.7
        was truncated to 2, and ``.inf`` raised OverflowError out of the loader.
        A bool or a non-integral float is not an integer; an integral float
        (4.0) is.
        """
        raw_val = section.get(key, defaults[key])
        if isinstance(raw_val, bool) or (
            isinstance(raw_val, float) and not raw_val.is_integer()
        ):
            val = minimum - 1
        else:
            try:
                val = int(raw_val)
            except (TypeError, ValueError, OverflowError):
                val = minimum - 1
        if val < minimum:
            logger.warning(
                "inbox_monitor.%s=%r is not an integer >= %d — using default %r",
                key, raw_val, minimum, defaults[key],
            )
            return defaults[key]
        return val

    # The monitor reads this as `!= "enforce"`, so an unrecognised value
    # degrades to shadow — the safe direction, but it must not be SILENT: an
    # operator touching this lever has decided to act, and a typo would leave
    # the gate observing while they believed it was live. The MCP settings
    # validator rejects a bad value on that path; this covers a hand-edited
    # YAML or a local overlay, which the validator never sees.
    coverage_mode = str(section.get("url_coverage_mode", defaults["url_coverage_mode"]))
    if coverage_mode not in {"shadow", "enforce"}:
        logger.warning(
            "inbox_monitor.url_coverage_mode=%r is not 'shadow' or 'enforce' — "
            "running in shadow (the gate will observe and change nothing)",
            coverage_mode,
        )
        coverage_mode = "shadow"

    # A hand-edited "false" is a truthy string: only a real boolean counts,
    # and anything else keeps the default, loudly.
    second_opinion = section.get("second_opinion_enabled", defaults["second_opinion_enabled"])
    if not isinstance(second_opinion, bool):
        logger.warning(
            "inbox_monitor.second_opinion_enabled=%r is not true or false — using %r",
            second_opinion, defaults["second_opinion_enabled"],
        )
        second_opinion = defaults["second_opinion_enabled"]

    return InboxConfig(
        watch_path=Path(
            os.environ.get("GENESIS_INBOX_PATH") or section["watch_path"],
        ).expanduser(),
        response_dir=section.get("response_dir", defaults["response_dir"]),
        check_interval_seconds=_positive_int("check_interval_seconds"),
        batch_size=_positive_int("batch_size"),
        items_per_eval=_positive_int("items_per_eval"),
        enabled=bool(section.get("enabled", defaults["enabled"])),
        model=str(section.get("model", defaults["model"])),
        effort=str(section.get("effort", defaults["effort"])),
        timeout_s=_positive_int("timeout_s"),
        max_retries=_positive_int("max_retries"),
        url_coverage_mode=coverage_mode,
        recursive=bool(section.get("recursive", defaults["recursive"])),
        # 0 is a legitimate "no cooldown", so this one floors at zero.
        evaluation_cooldown_seconds=_positive_int(
            "evaluation_cooldown_seconds", minimum=0,
        ),
        # Kept verbatim (stripped): an invalid value must stay visibly SET so
        # the sync refuses it and the staleness alert fires, rather than
        # degrading to "off", which raises no alert at all.
        sync_remote=str(
            section["sync_remote"]
            if section.get("sync_remote") is not None
            else defaults["sync_remote"]
        ).strip(),
        second_opinion_enabled=second_opinion,
    )
