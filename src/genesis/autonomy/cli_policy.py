"""Config-backed policy for autonomous Claude Code fallback handling."""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger(__name__)

_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "autonomous_cli_policy.yaml"
_CONTAINER_SHARED_DIR = Path("~/.genesis/shared").expanduser()
_EXPORT_SUBDIR = "guardian"
_EXPORT_FILENAME = "autonomous_cli_policy.json"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class AutonomousCliPolicy:
    # ══════════════════════════════════════════════════════════════════════
    # MANDATORY SUBSYSTEM — NON-NEGOTIABLE. DO NOT WEAKEN OR PROPOSE REMOVING.
    #
    # The autonomous-CLI approval gate (`manual_approval_required` +
    # `AutonomousCliApprovalGate`) is a hard trust boundary: EVERY autonomous
    # background Claude Code session must be rooted in an explicit user
    # approval. This is the architectural guarantee behind earned autonomy —
    # "user-dispatched and user-approved" is the definition of sanctioned
    # background work.
    #
    # `manual_approval_required` defaults True and must STAY True. Never
    # remove, bypass, auto-approve, default-off, or "temporarily" disable this
    # gate — not as a feature, not to reduce approval churn, not as defence-
    # in-depth cleanup. Approval-friction complaints (churn, re-ask storms,
    # invalidation, key stability) are lifecycle-hygiene bugs to fix AROUND the
    # gate, never an argument against the gate itself. A chain rooted in one
    # explicit user approval is fine (e.g. /task submission covers its executor
    # steps); the root approval must always exist and be the user's.
    #
    # Standing user directive (2026-07-07, reaffirmed 2026-07-15), not a
    # reviewable trade-off. See CLAUDE.md ("## Traps") and CC memory
    # `cli_gate_not_negotiable`.
    # ══════════════════════════════════════════════════════════════════════
    autonomous_cli_fallback_enabled: bool = True
    manual_approval_required: bool = True  # MANDATORY — must stay True (see above)
    reask_interval_hours: int = 24
    # Per-policy re-ask overrides: policy_id -> hours. 0 = NEVER re-send a
    # delivered pending request (the reminder cadence only — delivery-failure
    # recovery in the gate is unaffected and applies to every policy). Policies
    # not listed use the global reask_interval_hours. Shipped default silences
    # inbox_evaluation only: its requests are idempotent commands over current
    # inbox state (approve-once clears everything outstanding), and pending
    # requests stay visible via the dashboard, morning report, and the
    # "Approve all N pending" rows of other approval sends.
    reask_overrides: dict[str, int] = field(default_factory=dict)
    approval_channel: str = "telegram"
    shared_export_enabled: bool = True
    source: str = "defaults"

    def reask_hours_for(self, policy_id: str) -> int:
        """Effective re-ask interval for a policy (0 = never re-ask)."""
        try:
            hours = int(self.reask_overrides.get(policy_id, self.reask_interval_hours))
        except (TypeError, ValueError):
            hours = self.reask_interval_hours
        return max(0, hours)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def policy_defaults() -> AutonomousCliPolicy:
    """Snapshot the environment once for all evaluations of a change."""
    return AutonomousCliPolicy(
        autonomous_cli_fallback_enabled=_env_bool(
            "GENESIS_AUTONOMOUS_CLI_FALLBACK_ENABLED", True,
        ),
        manual_approval_required=_env_bool(
            "GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED", True,
        ),
        # 0 is a legal value (= never re-ask); clamp only negatives.
        reask_interval_hours=max(
            0, _env_int("GENESIS_AUTONOMOUS_CLI_REASK_INTERVAL_HOURS", 24),
        ),
        approval_channel=(
            os.environ.get("GENESIS_AUTONOMOUS_APPROVAL_CHANNEL", "telegram")
            .strip()
            .lower()
            or "telegram"
        ),
        shared_export_enabled=True,
        source="env_defaults",
    )


def load_autonomous_cli_policy(path: Path | None = None) -> AutonomousCliPolicy:
    """Read the live inputs, preserving the overlay loader's warning semantics."""
    from genesis._config_overlay import merge_local_overlay

    cfg_path = path or _CONFIG_PATH
    defaults = policy_defaults()
    if not cfg_path.exists():
        return defaults

    try:
        text = cfg_path.read_text()
    except Exception:
        logger.warning(
            "Failed to load autonomous CLI policy from %s; using env defaults",
            cfg_path,
            exc_info=True,
        )
        return defaults
    return _evaluate(
        text, lambda base: merge_local_overlay(base, cfg_path), defaults, cfg_path, logger.warning,
    )


def evaluate_autonomous_cli_policy(
    base_text: str | None, overlay_text: str | None, defaults: AutonomousCliPolicy, path: Path,
) -> AutonomousCliPolicy:
    """Evaluate a snapshot without reading files, consulting the environment or logging.

    None denotes an absent or undecodable input. Like merge_local_overlay in
    non-strict mode, ignore malformed and non-mapping overlays.
    """
    from genesis._config_overlay import _deep_merge

    def merge(base: dict) -> dict:
        if overlay_text is None:
            return base
        try:
            overlay = yaml.safe_load(overlay_text)
        except Exception:
            return base
        return _deep_merge(base, overlay) if isinstance(overlay, dict) else base

    return _evaluate(base_text, merge, defaults, path, None)


def _evaluate(
    base_text: str | None, merge: Callable[[dict], dict], defaults: AutonomousCliPolicy,
    cfg_path: Path, warn: Callable | None,
) -> AutonomousCliPolicy:
    if base_text is None:
        return defaults
    try:
        raw = merge(yaml.safe_load(base_text) or {})
    except Exception:
        if warn:
            warn("Failed to load autonomous CLI policy from %s; using env defaults",
                 cfg_path, exc_info=True)
        return defaults

    if not isinstance(raw, dict):
        if warn:
            warn("Autonomous CLI policy at %s is not a mapping; using env defaults", cfg_path)
        return defaults

    # Only source loading falls back wholesale. Keep field conversions
    # outside that handler so an unusable policy cannot look like defaults.
    # 0 = never re-ask is a LEGAL value: a plain `or 24` would swallow it and
    # max(1, …) would clamp it away, so parse None-aware and clamp only
    # negatives. (2026-08 storm follow-up: "no reminders" must be expressible.)
    _reask_raw = raw.get("reask_interval_hours", defaults.reask_interval_hours)
    try:
        _reask = max(0, int(_reask_raw)) if _reask_raw is not None else (
            defaults.reask_interval_hours
        )
    except (TypeError, ValueError):
        _reask = defaults.reask_interval_hours

    _overrides_raw = raw.get("reask_overrides")
    _overrides: dict[str, int] = {}
    if isinstance(_overrides_raw, dict):
        for _pid, _hours in _overrides_raw.items():
            try:
                _overrides[str(_pid)] = max(0, int(_hours))
            except (TypeError, ValueError):
                if warn:
                    warn("Ignoring non-integer reask_overrides entry %r: %r", _pid, _hours)

    return AutonomousCliPolicy(
        autonomous_cli_fallback_enabled=bool(
            raw.get(
                "autonomous_cli_fallback_enabled",
                defaults.autonomous_cli_fallback_enabled,
            ),
        ),
        manual_approval_required=bool(
            raw.get("manual_approval_required", defaults.manual_approval_required),
        ),
        reask_interval_hours=_reask,
        reask_overrides=_overrides,
        approval_channel=str(
            raw.get("approval_channel", defaults.approval_channel) or "telegram",
        ).strip().lower() or "telegram",
        shared_export_enabled=bool(
            raw.get("shared_export_enabled", defaults.shared_export_enabled),
        ),
        source=f"config:{cfg_path.name}",
    )


class AutonomousCliPolicyExporter:
    """Export effective Genesis-side policy to the Guardian shared mount."""

    def __init__(self, *, policy_loader=load_autonomous_cli_policy) -> None:
        self._policy_loader = policy_loader
        self._last_export_at: str | None = None
        self._last_export_path: str | None = None
        self._last_error: str | None = None

    def export(
        self,
        shared_dir: Path | None = None,
    ) -> Path | None:
        policy = self._policy_loader()
        if not policy.shared_export_enabled:
            self._last_error = None
            return None

        out_dir = (shared_dir or _CONTAINER_SHARED_DIR) / _EXPORT_SUBDIR
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / _EXPORT_FILENAME
        payload = {
            "autonomous_cli_fallback_enabled": policy.autonomous_cli_fallback_enabled,
            "manual_approval_required": policy.manual_approval_required,
            "reask_interval_hours": policy.reask_interval_hours,
            "reask_overrides": dict(policy.reask_overrides),
            "approval_channel": policy.approval_channel,
            "exported_at": datetime.now(UTC).isoformat(),
            "source": policy.source,
        }
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                dir=str(out_dir),
                prefix=".autonomous_cli_policy.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                json.dump(payload, tmp, sort_keys=True)
                tmp.write("\n")
                tmp_path = Path(tmp.name)
            os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
            os.replace(tmp_path, out_path)
        except Exception as exc:
            self._last_error = str(exc)
            logger.error("Failed to export autonomous CLI policy", exc_info=True)
            return None

        self._last_export_at = payload["exported_at"]
        self._last_export_path = str(out_path)
        self._last_error = None
        return out_path

    def status(self) -> dict[str, Any]:
        policy = self._policy_loader()
        return {
            "effective_policy": policy.as_dict(),
            "last_export_at": self._last_export_at,
            "last_export_path": self._last_export_path,
            "last_export_error": self._last_error,
        }
